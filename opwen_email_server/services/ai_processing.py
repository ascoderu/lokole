import json
from hashlib import sha256
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from typing import Callable
from typing import Optional
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from opwen_email_server.services.storage import AzureConditionalBlobStorage


PENDING = 'PENDING'
PROCESSING = 'PROCESSING'
RETRY_WAIT = 'RETRY_WAIT'
REPLY_STORED = 'REPLY_STORED'
DELIVERY_QUEUED = 'DELIVERY_QUEUED'
FAILED = 'FAILED'

FAILURE_NOTIFICATION_PENDING = 'PENDING'
FAILURE_NOTIFICATION_QUEUED = 'QUEUED'
FAILURE_NOTIFICATION_SKIPPED = 'SKIPPED'


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _failure_notification_ref(job_id: str) -> str:
    return sha256(
        ('lokole-ai-failure-notice:' + job_id).encode('utf-8')
    ).hexdigest()


class AIProcessingLedger:

    def __init__(
        self,
        storage: 'AzureConditionalBlobStorage',
        lease_seconds: int = 300,
        max_attempts: int = 5,
        now: Callable[[], datetime] = _utcnow,
    ):
        if lease_seconds <= 0:
            raise ValueError('lease_seconds must be positive')
        if max_attempts <= 0:
            raise ValueError('max_attempts must be positive')

        self._storage = storage
        self._lease_duration = timedelta(seconds=lease_seconds)
        self._max_attempts = max_attempts
        self._now = now

    @staticmethod
    def _encode(record: dict) -> bytes:
        return json.dumps(
            record,
            separators=(',', ':'),
            sort_keys=True,
        ).encode('utf-8')

    def get(self, job_id: str) -> Optional[dict]:
        result = self._storage.read_with_etag(job_id)
        if result is None:
            return None

        content, _ = result
        return json.loads(content.decode('utf-8'))

    def ensure_job(self, job_id: str) -> dict:
        record, _ = self.ensure_job_with_status(job_id)
        return record

    def ensure_job_with_status(self, job_id: str) -> tuple:
        now = self._now().isoformat()
        record = {
            'schema_version': 1,
            'job_id': job_id,
            'state': PENDING,
            'created_at': now,
            'updated_at': now,
            'attempts': 0,
            'next_attempt_at': None,
            'lease_owner': None,
            'lease_token': None,
            'lease_expires_at': None,
            'input_ref': job_id,
            'input_digest': job_id,
            'result_ref': None,
            'error': None,
        }

        if self._storage.create_if_absent(job_id, self._encode(record)):
            return record, True

        existing = self.get(job_id)
        if existing is None:
            raise RuntimeError(
                'AI processing record disappeared after creation conflict'
            )

        return existing, False

    def reserve_recovery_enqueue(
        self,
        job_id: str,
        cooldown_seconds: int = 300,
        max_conflicts: int = 5,
        allow_fresh_pending: bool = False,
    ) -> bool:
        if cooldown_seconds <= 0:
            raise ValueError('cooldown_seconds must be positive')
        if max_conflicts <= 0:
            raise ValueError('max_conflicts must be positive')

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(job_id)
            if result is None:
                return False

            content, etag = result
            record = json.loads(content.decode('utf-8'))
            now = self._now()
            state = record.get('state')

            if state == PENDING and not allow_fresh_pending:
                updated_at = datetime.fromisoformat(record['updated_at'])
                if updated_at > now - timedelta(seconds=cooldown_seconds):
                    return False
            elif state == PENDING:
                pass
            elif state == PROCESSING:
                lease_expires_at = record.get('lease_expires_at')
                if not lease_expires_at:
                    return False
                if datetime.fromisoformat(lease_expires_at) > now:
                    return False
            elif state == RETRY_WAIT:
                next_attempt_at = record.get('next_attempt_at')
                if not next_attempt_at:
                    return False
                if datetime.fromisoformat(next_attempt_at) > now:
                    return False
            elif state == REPLY_STORED:
                next_attempt_at = record.get('next_attempt_at')
                if next_attempt_at and datetime.fromisoformat(next_attempt_at) > now:
                    return False
            else:
                return False

            last_enqueued_at = record.get('last_recovery_enqueued_at')
            if last_enqueued_at:
                last_enqueued = datetime.fromisoformat(last_enqueued_at)
                if last_enqueued > now - timedelta(seconds=cooldown_seconds):
                    return False

            record['last_recovery_enqueued_at'] = now.isoformat()

            if self._storage.replace_if_match(
                job_id,
                self._encode(record),
                etag,
            ):
                return True

        return False

    def acquire_lease(
        self,
        job_id: str,
        owner: str,
        max_conflicts: int = 5,
    ) -> Optional[dict]:
        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(job_id)
            if result is None:
                raise KeyError('AI processing job does not exist')

            content, etag = result
            record = json.loads(content.decode('utf-8'))
            now = self._now()

            if record['state'] in (
                DELIVERY_QUEUED,
                FAILED,
            ):
                return None

            if record['state'] == PROCESSING:
                expires = datetime.fromisoformat(
                    record['lease_expires_at']
                )
                if expires > now:
                    return None

            if record['state'] in (RETRY_WAIT, REPLY_STORED):
                retry_at = record.get('next_attempt_at')
                if retry_at and datetime.fromisoformat(retry_at) > now:
                    return None

            if (
                record['state'] != REPLY_STORED
                and record['attempts'] >= self._max_attempts
            ):
                record.update({
                    'state': FAILED,
                    'updated_at': now.isoformat(),
                    'next_attempt_at': None,
                    'lease_owner': None,
                    'lease_token': None,
                    'lease_expires_at': None,
                    'error': (
                        record.get('error')
                        or 'Maximum processing attempts exceeded'
                    ),
                    'failure_notification_ref': _failure_notification_ref(
                        job_id
                    ),
                    'failure_notification_state': 'PENDING',
                })
                if self._storage.replace_if_match(
                    job_id,
                    self._encode(record),
                    etag,
                ):
                    return None
                continue

            token = str(uuid4())
            record.update({
                'state': PROCESSING,
                'updated_at': now.isoformat(),
                'attempts': (
                    record['attempts']
                    if record['state'] == REPLY_STORED
                    else record['attempts'] + 1
                ),
                'next_attempt_at': None,
                'lease_owner': owner,
                'lease_token': token,
                'lease_expires_at': (
                    now + self._lease_duration
                ).isoformat(),
                'error': None,
            })

            if self._storage.replace_if_match(
                job_id,
                self._encode(record),
                etag,
            ):
                return record

        return None

    def update_with_lease(
        self,
        job_id: str,
        lease_token: str,
        updates: dict,
        max_conflicts: int = 5,
    ) -> Optional[dict]:
        protected_fields = {
            'schema_version',
            'job_id',
            'created_at',
        }
        if protected_fields.intersection(updates):
            raise ValueError('Cannot update protected AI job fields')

        if updates.get('lease_token') is not None:
            raise ValueError('Cannot replace an AI job lease token')

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(job_id)
            if result is None:
                raise KeyError('AI processing job does not exist')

            content, etag = result
            record = json.loads(content.decode('utf-8'))

            lease_expires_at = record.get('lease_expires_at')
            if (
                record['state'] != PROCESSING
                or record['lease_token'] != lease_token
                or not lease_expires_at
                or datetime.fromisoformat(lease_expires_at) <= self._now()
            ):
                return None

            record.update(updates)
            record['updated_at'] = self._now().isoformat()

            if self._storage.replace_if_match(
                job_id,
                self._encode(record),
                etag,
            ):
                return record

        return None

    def mark_reply_stored(
        self,
        job_id: str,
        lease_token: str,
        result_ref: str,
    ) -> Optional[dict]:
        if not result_ref:
            raise ValueError('result_ref must not be empty')

        return self.update_with_lease(
            job_id,
            lease_token,
            {
                'state': REPLY_STORED,
                'result_ref': result_ref,
                'lease_owner': None,
                'lease_token': None,
                'lease_expires_at': None,
                'next_attempt_at': None,
                'error': None,
            },
        )

    def mark_delivery_queued(
        self,
        job_id: str,
        lease_token: str,
    ) -> Optional[dict]:
        record = self.get(job_id)
        if record is None:
            raise KeyError('AI processing job does not exist')

        if (
            record['state'] != PROCESSING
            or record['lease_token'] != lease_token
        ):
            return None

        if not record.get('result_ref'):
            raise ValueError('Cannot queue delivery without a stored reply')

        return self.update_with_lease(
            job_id,
            lease_token,
            {
                'state': DELIVERY_QUEUED,
                'lease_owner': None,
                'lease_token': None,
                'lease_expires_at': None,
                'next_attempt_at': None,
                'error': None,
            },
        )

    def reserve_failure_notification_enqueue(
        self,
        job_id: str,
        cooldown_seconds: int = 300,
        max_conflicts: int = 5,
    ) -> bool:
        if cooldown_seconds <= 0:
            raise ValueError('cooldown_seconds must be positive')
        if max_conflicts <= 0:
            raise ValueError('max_conflicts must be positive')

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(job_id)
            if result is None:
                return False

            content, etag = result
            record = json.loads(content.decode('utf-8'))

            if (
                record.get('state') != FAILED
                or record.get('failure_notification_state') != 'PENDING'
                or not record.get('failure_notification_ref')
            ):
                return False

            now = self._now()
            last_enqueued_at = record.get(
                'last_failure_notification_enqueued_at'
            )
            if last_enqueued_at:
                last_enqueued = datetime.fromisoformat(last_enqueued_at)
                if last_enqueued > now - timedelta(seconds=cooldown_seconds):
                    return False

            record['last_failure_notification_enqueued_at'] = now.isoformat()
            record['updated_at'] = now.isoformat()

            if self._storage.replace_if_match(
                job_id,
                self._encode(record),
                etag,
            ):
                return True

        return False

    def mark_failure_notification(
        self,
        job_id: str,
        state: str,
        max_conflicts: int = 5,
    ) -> Optional[dict]:
        if state not in (
            FAILURE_NOTIFICATION_QUEUED,
            FAILURE_NOTIFICATION_SKIPPED,
        ):
            raise ValueError('Invalid failure notification state')
        if max_conflicts <= 0:
            raise ValueError('max_conflicts must be positive')

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(job_id)
            if result is None:
                return None

            content, etag = result
            record = json.loads(content.decode('utf-8'))

            if record.get('state') != FAILED:
                return None

            current_state = record.get('failure_notification_state')
            if current_state == state:
                return record
            if current_state != FAILURE_NOTIFICATION_PENDING:
                return None

            record['failure_notification_state'] = state
            record['updated_at'] = self._now().isoformat()

            if self._storage.replace_if_match(
                job_id,
                self._encode(record),
                etag,
            ):
                return record

        return None

    def mark_retry(
        self,
        job_id: str,
        lease_token: str,
        error: str,
        max_delay_seconds: int = 3600,
    ) -> Optional[dict]:
        if max_delay_seconds <= 0:
            raise ValueError('max_delay_seconds must be positive')

        record = self.get(job_id)
        if record is None:
            raise KeyError('AI processing job does not exist')

        if (
            record['state'] != PROCESSING
            or record['lease_token'] != lease_token
        ):
            return None

        has_stored_reply = bool(record.get('result_ref'))

        if (
            not has_stored_reply
            and record['attempts'] >= self._max_attempts
        ):
            updates = {
                'state': FAILED,
                'next_attempt_at': None,
                'lease_owner': None,
                'lease_token': None,
                'lease_expires_at': None,
                'error': error[:2000],
                'failure_notification_ref': _failure_notification_ref(
                    job_id
                ),
                'failure_notification_state': 'PENDING',
            }
        else:
            delay = min(
                30 * (2 ** max(record['attempts'] - 1, 0)),
                max_delay_seconds,
            )
            retry_at = self._now() + timedelta(seconds=delay)
            updates = {
                'state': (
                    REPLY_STORED if has_stored_reply else RETRY_WAIT
                ),
                'next_attempt_at': retry_at.isoformat(),
                'lease_owner': None,
                'lease_token': None,
                'lease_expires_at': None,
                'error': error[:2000],
            }

        return self.update_with_lease(
            job_id,
            lease_token,
            updates,
        )
