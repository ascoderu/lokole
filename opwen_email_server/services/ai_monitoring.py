import json
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from uuid import uuid4


MONITORED_TASKS = frozenset({
    'recover_ai_processing',
    'recover_ai_deliveries',
    'recover_ai_mailbox_indexing',
    'cleanup_sendgrid_webhook_receipts',
    'mark_stale_ai_workers',
})

OUTCOMES = frozenset({'SUCCESS', 'FAILED'})

SAFE_COUNTERS = frozenset({
    'scanned',
    'recovered',
    'deleted',
    'skipped',
    'failed',
    'stale',
    'marked_stale',
})


def _utcnow():
    return datetime.now(timezone.utc)


def _validate_max_conflicts(max_conflicts):
    if type(max_conflicts) is not int or max_conflicts <= 0:
        raise ValueError('max_conflicts must be a positive integer')


class AIOperationalMonitor:
    """Stores privacy-safe operational status for scheduled AI tasks."""

    def __init__(self, storage, now=_utcnow, token_factory=None):
        self._storage = storage
        self._now = now
        self._token_factory = token_factory or (lambda: str(uuid4()))

    @staticmethod
    def _encode(record):
        return json.dumps(
            record,
            separators=(',', ':'),
            sort_keys=True,
        ).encode('utf-8')

    @staticmethod
    def _validate_task(task_name):
        if task_name not in MONITORED_TASKS:
            raise ValueError('Unsupported monitoring task')

    @staticmethod
    def _safe_counts(counts):
        if counts is None:
            return {}

        if not isinstance(counts, dict):
            raise TypeError('counts must be a dictionary')

        return {
            key: value
            for key, value in counts.items()
            if (
                key in SAFE_COUNTERS
                and type(value) is int
                and value >= 0
            )
        }

    def begin(self, task_name, max_conflicts=5):
        self._validate_task(task_name)

        _validate_max_conflicts(max_conflicts)

        token = self._token_factory()
        now = self._now().astimezone(timezone.utc).isoformat()

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(task_name)

            if result is None:
                record = {
                    'schema_version': 1,
                    'task_name': task_name,
                    'run_token': token,
                    'started_at': now,
                    'completed_at': None,
                    'outcome': 'RUNNING',
                    'duration_seconds': None,
                    'consecutive_failures': 0,
                    'last_success_at': None,
                    'counts': {},
                }

                if self._storage.create_if_absent(
                    task_name,
                    self._encode(record),
                ):
                    return token

                continue

            content, etag = result
            record = json.loads(content.decode('utf-8'))

            record.update({
                'run_token': token,
                'started_at': now,
                'completed_at': None,
                'outcome': 'RUNNING',
                'duration_seconds': None,
                'counts': {},
            })

            if self._storage.replace_if_match(
                task_name,
                self._encode(record),
                etag,
            ):
                return token

        return None

    def complete(
        self,
        task_name,
        run_token,
        outcome,
        counts=None,
        max_conflicts=5,
    ):
        self._validate_task(task_name)

        if outcome not in OUTCOMES:
            raise ValueError('Unsupported monitoring outcome')

        _validate_max_conflicts(max_conflicts)

        safe_counts = self._safe_counts(counts)

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(task_name)
            if result is None:
                return False

            content, etag = result
            record = json.loads(content.decode('utf-8'))

            if record.get('run_token') != run_token:
                return False

            started_at = datetime.fromisoformat(record['started_at'])
            completed_at = self._now().astimezone(timezone.utc)

            duration = max(
                0.0,
                (completed_at - started_at).total_seconds(),
            )

            failures = record.get('consecutive_failures', 0)

            if outcome == 'FAILED':
                failures += 1
            else:
                failures = 0
                record['last_success_at'] = completed_at.isoformat()

            record.update({
                'completed_at': completed_at.isoformat(),
                'outcome': outcome,
                'duration_seconds': round(duration, 3),
                'consecutive_failures': failures,
                'counts': safe_counts,
            })

            if self._storage.replace_if_match(
                task_name,
                self._encode(record),
                etag,
            ):
                return True

        return False

    def get(self, task_name):
        self._validate_task(task_name)

        result = self._storage.read_with_etag(task_name)
        if result is None:
            return None

        content, _ = result
        return json.loads(content.decode('utf-8'))


WORKER_RECORD_PREFIX = 'workers/'
WORKER_STATUSES = frozenset({'ONLINE', 'STALE', 'OFFLINE'})
DEFAULT_WORKER_STALE_AFTER_SECONDS = 120


class AIWorkerMonitor:
    """Stores privacy-safe worker liveness records."""

    def __init__(
            self,
            storage,
            now=_utcnow,
            worker_id_factory=None,
            stale_after_seconds=DEFAULT_WORKER_STALE_AFTER_SECONDS):
        if type(stale_after_seconds) is not int or stale_after_seconds <= 0:
            raise ValueError('stale_after_seconds must be a positive integer')

        self._storage = storage
        self._now = now
        self._worker_id_factory = worker_id_factory or (lambda: str(uuid4()))
        self._stale_after = timedelta(seconds=stale_after_seconds)

    @staticmethod
    def _encode(record):
        return json.dumps(
            record,
            separators=(',', ':'),
            sort_keys=True,
        ).encode('utf-8')

    @staticmethod
    def _validate_worker_id(worker_id):
        if (
            not isinstance(worker_id, str)
            or not worker_id
            or len(worker_id) > 128
            or '/' in worker_id
        ):
            raise ValueError('Invalid worker ID')

    @staticmethod
    def _key(worker_id):
        AIWorkerMonitor._validate_worker_id(worker_id)
        return WORKER_RECORD_PREFIX + worker_id

    def start(self, worker_id=None):
        if worker_id is None:
            worker_id = self._worker_id_factory()
        key = self._key(worker_id)
        now = self._now().astimezone(timezone.utc).isoformat()

        record = {
            'schema_version': 1,
            'worker_id': worker_id,
            'status': 'ONLINE',
            'started_at': now,
            'last_seen_at': now,
            'stopped_at': None,
        }

        if not self._storage.create_if_absent(key, self._encode(record)):
            raise RuntimeError('Worker monitoring record already exists')

        return worker_id

    def heartbeat(self, worker_id, max_conflicts=5):
        key = self._key(worker_id)

        _validate_max_conflicts(max_conflicts)

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(key)
            if result is None:
                return False

            content, etag = result
            record = json.loads(content.decode('utf-8'))

            if record.get('worker_id') != worker_id:
                return False

            if record.get('status') == 'OFFLINE':
                return False

            now = self._now().astimezone(timezone.utc).isoformat()
            record.update({
                'status': 'ONLINE',
                'last_seen_at': now,
            })
            record.pop('stale_at', None)

            if self._storage.replace_if_match(key, self._encode(record), etag):
                return True

        return False

    def stop(self, worker_id, max_conflicts=5):
        key = self._key(worker_id)

        _validate_max_conflicts(max_conflicts)

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(key)
            if result is None:
                return False

            content, etag = result
            record = json.loads(content.decode('utf-8'))

            if record.get('worker_id') != worker_id:
                return False

            if record.get('status') == 'OFFLINE':
                return True

            now = self._now().astimezone(timezone.utc).isoformat()
            record.update({
                'status': 'OFFLINE',
                'stopped_at': now,
            })

            if self._storage.replace_if_match(key, self._encode(record), etag):
                return True

        return False

    def mark_stale_workers(self, max_conflicts=5):
        _validate_max_conflicts(max_conflicts)

        now = self._now().astimezone(timezone.utc)
        stale_workers = []

        for worker_id in self._storage.iter(prefix=WORKER_RECORD_PREFIX):
            key = self._key(worker_id)

            for _ in range(max_conflicts):
                result = self._storage.read_with_etag(key)
                if result is None:
                    break

                content, etag = result
                record = json.loads(content.decode('utf-8'))

                if record.get('worker_id') != worker_id:
                    break

                if record.get('status') != 'ONLINE':
                    break

                last_seen = datetime.fromisoformat(record['last_seen_at'])
                if now - last_seen.astimezone(timezone.utc) < self._stale_after:
                    break

                record.update({
                    'status': 'STALE',
                    'stale_at': now.isoformat(),
                })

                if self._storage.replace_if_match(key, self._encode(record), etag):
                    stale_workers.append(worker_id)
                    break

        return stale_workers

    def get(self, worker_id):
        key = self._key(worker_id)
        result = self._storage.read_with_etag(key)

        if result is None:
            return None

        content, _ = result
        return json.loads(content.decode('utf-8'))
