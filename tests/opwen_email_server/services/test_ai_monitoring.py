from datetime import datetime
from datetime import timedelta
from datetime import timezone
from itertools import count
from unittest import TestCase

from opwen_email_server.services.ai_monitoring import AIOperationalMonitor
from opwen_email_server.services.ai_monitoring import AIWorkerMonitor


class InMemoryConditionalStorage:

    def __init__(self):
        self._records = {}

    def create_if_absent(self, resource_id, content):
        if resource_id in self._records:
            return False

        self._records[resource_id] = (content, 1)
        return True

    def read_with_etag(self, resource_id):
        result = self._records.get(resource_id)
        if result is None:
            return None

        content, version = result
        return content, str(version)

    def replace_if_match(self, resource_id, content, etag):
        result = self._records.get(resource_id)
        if result is None:
            return False

        _, version = result
        if str(version) != etag:
            return False

        self._records[resource_id] = (content, version + 1)
        return True

    def iter(self, prefix=None):
        for resource_id in sorted(self._records):
            if prefix is None or resource_id.startswith(prefix):
                if prefix is None:
                    yield resource_id
                else:
                    yield resource_id[len(prefix):]


class AIOperationalMonitorTests(TestCase):

    def setUp(self):
        self.now = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
        self.storage = InMemoryConditionalStorage()
        self.tokens = ('run-{}'.format(number) for number in count(1))
        self.monitor = AIOperationalMonitor(
            storage=self.storage,
            now=lambda: self.now,
            token_factory=lambda: next(self.tokens),
        )

    def test_mailbox_indexing_recovery_is_a_supported_task(self):
        token = self.monitor.begin('recover_ai_mailbox_indexing')

        record = self.monitor.get('recover_ai_mailbox_indexing')

        self.assertEqual(token, 'run-1')
        self.assertEqual(record['outcome'], 'RUNNING')

    def test_begin_creates_running_record(self):
        token = self.monitor.begin('recover_ai_processing')

        record = self.monitor.get('recover_ai_processing')

        self.assertEqual(token, 'run-1')
        self.assertEqual(record['outcome'], 'RUNNING')
        self.assertEqual(record['run_token'], token)
        self.assertEqual(record['started_at'], self.now.isoformat())
        self.assertIsNone(record['completed_at'])
        self.assertEqual(record['consecutive_failures'], 0)

    def test_stale_worker_task_is_monitored_with_safe_counts(self):
        token = self.monitor.begin('mark_stale_ai_workers')

        completed = self.monitor.complete(
            'mark_stale_ai_workers',
            token,
            'SUCCESS',
            counts={'marked_stale': 2, 'failed': 0},
        )

        record = self.monitor.get('mark_stale_ai_workers')

        self.assertTrue(completed)
        self.assertEqual(record['outcome'], 'SUCCESS')
        self.assertEqual(record['counts'], {'marked_stale': 2, 'failed': 0})


    def test_complete_records_success_and_safe_counts(self):
        token = self.monitor.begin('recover_ai_processing')
        self.now += timedelta(seconds=12)

        completed = self.monitor.complete(
            'recover_ai_processing',
            token,
            'SUCCESS',
            counts={
                'scanned': 10,
                'recovered': 2,
                'failed': 0,
                'domain': 'private.example',
                'email': 'private@example.com',
                'unknown': 99,
                'skipped': -1,
            },
        )

        record = self.monitor.get('recover_ai_processing')

        self.assertTrue(completed)
        self.assertEqual(record['outcome'], 'SUCCESS')
        self.assertEqual(record['duration_seconds'], 12.0)
        self.assertEqual(
            record['counts'],
            {'scanned': 10, 'recovered': 2, 'failed': 0},
        )
        self.assertEqual(record['last_success_at'], self.now.isoformat())

    def test_complete_failure_increments_consecutive_failures(self):
        first = self.monitor.begin('recover_ai_deliveries')
        self.monitor.complete('recover_ai_deliveries', first, 'FAILED')

        second = self.monitor.begin('recover_ai_deliveries')
        self.monitor.complete('recover_ai_deliveries', second, 'FAILED')

        record = self.monitor.get('recover_ai_deliveries')

        self.assertEqual(record['outcome'], 'FAILED')
        self.assertEqual(record['consecutive_failures'], 2)
        self.assertIsNone(record['last_success_at'])

    def test_success_resets_consecutive_failures(self):
        first = self.monitor.begin('recover_ai_deliveries')
        self.monitor.complete('recover_ai_deliveries', first, 'FAILED')

        second = self.monitor.begin('recover_ai_deliveries')
        self.monitor.complete('recover_ai_deliveries', second, 'SUCCESS')

        record = self.monitor.get('recover_ai_deliveries')

        self.assertEqual(record['consecutive_failures'], 0)
        self.assertEqual(record['outcome'], 'SUCCESS')

    def test_older_overlapping_run_cannot_overwrite_newer_run(self):
        older_token = self.monitor.begin('recover_ai_processing')
        newer_token = self.monitor.begin('recover_ai_processing')

        older_completed = self.monitor.complete(
            'recover_ai_processing',
            older_token,
            'SUCCESS',
        )

        newer_completed = self.monitor.complete(
            'recover_ai_processing',
            newer_token,
            'SUCCESS',
        )

        record = self.monitor.get('recover_ai_processing')

        self.assertFalse(older_completed)
        self.assertTrue(newer_completed)
        self.assertEqual(record['run_token'], newer_token)
        self.assertEqual(record['outcome'], 'SUCCESS')

    def test_unknown_task_is_rejected(self):
        with self.assertRaises(ValueError):
            self.monitor.begin('unknown_task')

    def test_unknown_outcome_is_rejected(self):
        token = self.monitor.begin('recover_ai_processing')

        with self.assertRaises(ValueError):
            self.monitor.complete(
                'recover_ai_processing',
                token,
                'UNKNOWN',
            )

    def test_invalid_counts_type_is_rejected(self):
        token = self.monitor.begin('recover_ai_processing')

        with self.assertRaises(TypeError):
            self.monitor.complete(
                'recover_ai_processing',
                token,
                'SUCCESS',
                counts=['not', 'a', 'dictionary'],
            )

    def test_invalid_retry_counts_are_rejected(self):
        invalid_counts = [0, -1, True, False, 1.5, '5', None]

        for max_conflicts in invalid_counts:
            with self.subTest(method='begin', max_conflicts=max_conflicts):
                with self.assertRaises(ValueError):
                    self.monitor.begin(
                        'recover_ai_processing',
                        max_conflicts=max_conflicts,
                    )

            with self.subTest(method='complete', max_conflicts=max_conflicts):
                token = self.monitor.begin('recover_ai_processing')
                with self.assertRaises(ValueError):
                    self.monitor.complete(
                        'recover_ai_processing',
                        token,
                        'SUCCESS',
                        max_conflicts=max_conflicts,
                    )

    def test_boolean_values_are_not_accepted_as_counts(self):
        token = self.monitor.begin('recover_ai_processing')

        self.monitor.complete(
            'recover_ai_processing',
            token,
            'SUCCESS',
            counts={'scanned': True, 'recovered': 3},
        )

        record = self.monitor.get('recover_ai_processing')

        self.assertEqual(record['counts'], {'recovered': 3})


class AIWorkerMonitorTests(TestCase):

    def setUp(self):
        self.now = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
        self.storage = InMemoryConditionalStorage()
        self.worker_ids = ('worker-{}'.format(number) for number in count(1))
        self.monitor = AIWorkerMonitor(
            storage=self.storage,
            now=lambda: self.now,
            worker_id_factory=lambda: next(self.worker_ids),
        )

    def test_start_creates_online_worker_record(self):
        worker_id = self.monitor.start()

        record = self.monitor.get(worker_id)

        self.assertEqual(worker_id, 'worker-1')
        self.assertEqual(record['worker_id'], worker_id)
        self.assertEqual(record['status'], 'ONLINE')
        self.assertEqual(record['started_at'], self.now.isoformat())
        self.assertEqual(record['last_seen_at'], self.now.isoformat())
        self.assertIsNone(record['stopped_at'])

    def test_invalid_worker_ids_are_rejected(self):
        invalid_ids = ['', 'worker/invalid', 'x' * 129, 123]

        for worker_id in invalid_ids:
            with self.subTest(worker_id=worker_id):
                with self.assertRaises(ValueError):
                    self.monitor.start(worker_id)

                with self.assertRaises(ValueError):
                    self.monitor.get(worker_id)

    def test_invalid_stale_thresholds_are_rejected(self):
        invalid_thresholds = [0, -1, True, False, 1.5, '120', None]

        for threshold in invalid_thresholds:
            with self.subTest(threshold=threshold):
                with self.assertRaises(ValueError):
                    AIWorkerMonitor(
                        storage=self.storage,
                        stale_after_seconds=threshold,
                    )

    def test_invalid_retry_counts_are_rejected(self):
        invalid_counts = [0, -1, True, False, 1.5, '5', None]

        for max_conflicts in invalid_counts:
            with self.subTest(method='heartbeat', max_conflicts=max_conflicts):
                worker_id = self.monitor.start()
                with self.assertRaises(ValueError):
                    self.monitor.heartbeat(
                        worker_id,
                        max_conflicts=max_conflicts,
                    )

            with self.subTest(method='stop', max_conflicts=max_conflicts):
                worker_id = self.monitor.start()
                with self.assertRaises(ValueError):
                    self.monitor.stop(
                        worker_id,
                        max_conflicts=max_conflicts,
                    )

            with self.subTest(method='mark_stale_workers', max_conflicts=max_conflicts):
                with self.assertRaises(ValueError):
                    self.monitor.mark_stale_workers(max_conflicts=max_conflicts)

    def test_duplicate_worker_record_is_rejected(self):
        self.monitor.start('worker-fixed')

        with self.assertRaises(RuntimeError):
            self.monitor.start('worker-fixed')

    def test_heartbeat_updates_last_seen_time(self):
        worker_id = self.monitor.start()
        self.now += timedelta(seconds=30)

        updated = self.monitor.heartbeat(worker_id)

        record = self.monitor.get(worker_id)

        self.assertTrue(updated)
        self.assertEqual(record['status'], 'ONLINE')
        self.assertEqual(record['last_seen_at'], self.now.isoformat())

    def test_stale_worker_can_recover_with_heartbeat(self):
        worker_id = self.monitor.start()
        self.now += timedelta(seconds=121)
        self.monitor.mark_stale_workers()

        self.now += timedelta(seconds=5)
        updated = self.monitor.heartbeat(worker_id)

        record = self.monitor.get(worker_id)

        self.assertTrue(updated)
        self.assertEqual(record['status'], 'ONLINE')
        self.assertEqual(record['last_seen_at'], self.now.isoformat())
        self.assertNotIn('stale_at', record)

    def test_mark_stale_workers_marks_only_expired_online_workers(self):
        stale_worker = self.monitor.start('worker-stale')
        active_worker = self.monitor.start('worker-active')
        self.now += timedelta(seconds=121)
        self.monitor.heartbeat(active_worker)

        marked = self.monitor.mark_stale_workers()

        self.assertEqual(marked, [stale_worker])
        self.assertEqual(self.monitor.get(stale_worker)['status'], 'STALE')
        self.assertEqual(self.monitor.get(active_worker)['status'], 'ONLINE')

    def test_stale_scan_does_not_override_concurrent_heartbeat(self):
        worker_id = self.monitor.start('worker-race')
        self.now += timedelta(seconds=121)

        original_replace = self.storage.replace_if_match
        heartbeat_race = {'triggered': False}

        def replace_after_heartbeat(resource_id, content, etag):
            if (
                resource_id == 'workers/' + worker_id
                and not heartbeat_race['triggered']
            ):
                heartbeat_race['triggered'] = True
                self.now += timedelta(seconds=1)
                self.assertTrue(self.monitor.heartbeat(worker_id))

            return original_replace(resource_id, content, etag)

        self.storage.replace_if_match = replace_after_heartbeat

        marked = self.monitor.mark_stale_workers()
        record = self.monitor.get(worker_id)

        self.assertTrue(heartbeat_race['triggered'])
        self.assertEqual(marked, [])
        self.assertEqual(record['status'], 'ONLINE')
        self.assertEqual(record['last_seen_at'], self.now.isoformat())

    def test_stop_marks_worker_offline(self):
        worker_id = self.monitor.start()
        self.now += timedelta(seconds=10)

        stopped = self.monitor.stop(worker_id)

        record = self.monitor.get(worker_id)

        self.assertTrue(stopped)
        self.assertEqual(record['status'], 'OFFLINE')
        self.assertEqual(record['stopped_at'], self.now.isoformat())
        self.assertFalse(self.monitor.heartbeat(worker_id))

    def test_stale_scan_does_not_mark_offline_worker(self):
        worker_id = self.monitor.start()
        self.monitor.stop(worker_id)
        self.now += timedelta(seconds=300)

        marked = self.monitor.mark_stale_workers()

        self.assertEqual(marked, [])
        self.assertEqual(self.monitor.get(worker_id)['status'], 'OFFLINE')
