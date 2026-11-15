import json

from datetime import datetime
from datetime import timedelta
from datetime import timezone
from unittest import TestCase

from opwen_email_server.services.ai_processing import AIProcessingLedger
from opwen_email_server.services.ai_processing import DELIVERY_QUEUED
from opwen_email_server.services.ai_processing import FAILED
from opwen_email_server.services.ai_processing import FAILURE_NOTIFICATION_QUEUED
from opwen_email_server.services.ai_processing import FAILURE_NOTIFICATION_SKIPPED
from opwen_email_server.services.ai_processing import PENDING
from opwen_email_server.services.ai_processing import PROCESSING
from opwen_email_server.services.ai_processing import REPLY_STORED
from opwen_email_server.services.ai_processing import RETRY_WAIT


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


class AIProcessingLedgerTests(TestCase):

    def setUp(self):
        self.now = datetime(2026, 11, 8, 6, 0, tzinfo=timezone.utc)
        self.storage = InMemoryConditionalStorage()
        self.ledger = AIProcessingLedger(
            storage=self.storage,
            lease_seconds=300,
            max_attempts=5,
            now=lambda: self.now,
        )

    def test_ensure_job_creates_pending_record(self):
        record = self.ledger.ensure_job('message-1')

        self.assertEqual(record['job_id'], 'message-1')
        self.assertEqual(record['state'], PENDING)
        self.assertEqual(record['attempts'], 0)
        self.assertIsNone(record['result_ref'])

    def test_ensure_job_returns_existing_record(self):
        original = self.ledger.ensure_job('message-1')
        existing = self.ledger.ensure_job('message-1')

        self.assertEqual(existing, original)

    def test_acquires_lease_and_increments_attempts(self):
        self.ledger.ensure_job('message-1')

        record = self.ledger.acquire_lease('message-1', 'worker-1')

        self.assertEqual(record['state'], PROCESSING)
        self.assertEqual(record['lease_owner'], 'worker-1')
        self.assertTrue(record['lease_token'])
        self.assertEqual(record['attempts'], 1)

    def test_active_lease_cannot_be_acquired_by_another_worker(self):
        self.ledger.ensure_job('message-1')
        first = self.ledger.acquire_lease('message-1', 'worker-1')

        second = self.ledger.acquire_lease('message-1', 'worker-2')

        self.assertIsNone(second)
        self.assertEqual(
            self.ledger.get('message-1')['lease_token'],
            first['lease_token'],
        )

    def test_expired_lease_can_be_reacquired(self):
        self.ledger.ensure_job('message-1')
        first = self.ledger.acquire_lease('message-1', 'worker-1')

        self.now += timedelta(seconds=301)
        second = self.ledger.acquire_lease('message-1', 'worker-2')

        self.assertIsNotNone(second)
        self.assertNotEqual(
            second['lease_token'],
            first['lease_token'],
        )
        self.assertEqual(second['attempts'], 2)

    def test_expired_worker_cannot_update_before_reacquisition(self):
        self.ledger.ensure_job('message-1')
        lease = self.ledger.acquire_lease('message-1', 'worker-1')

        self.now += timedelta(seconds=301)

        result = self.ledger.mark_reply_stored(
            'message-1',
            lease['lease_token'],
            'reply-1',
        )

        self.assertIsNone(result)
        record = self.ledger.get('message-1')
        self.assertEqual(record['state'], PROCESSING)
        self.assertIsNone(record['result_ref'])

    def test_stale_worker_cannot_update_job(self):
        self.ledger.ensure_job('message-1')
        first = self.ledger.acquire_lease('message-1', 'worker-1')

        self.now += timedelta(seconds=301)
        self.ledger.acquire_lease('message-1', 'worker-2')

        result = self.ledger.mark_reply_stored(
            'message-1',
            first['lease_token'],
            'reply-1',
        )

        self.assertIsNone(result)

    def test_reply_stored_releases_lease(self):
        self.ledger.ensure_job('message-1')
        lease = self.ledger.acquire_lease('message-1', 'worker-1')

        record = self.ledger.mark_reply_stored(
            'message-1',
            lease['lease_token'],
            'reply-1',
        )

        self.assertEqual(record['state'], REPLY_STORED)
        self.assertEqual(record['result_ref'], 'reply-1')
        self.assertIsNone(record['lease_token'])
        self.assertIsNone(record['lease_expires_at'])

    def test_reply_stored_job_can_be_reacquired_for_delivery(self):
        self.ledger.ensure_job('message-1')
        lease = self.ledger.acquire_lease('message-1', 'worker-1')
        self.ledger.mark_reply_stored(
            'message-1',
            lease['lease_token'],
            'reply-1',
        )

        resumed = self.ledger.acquire_lease('message-1', 'worker-2')

        self.assertEqual(resumed['state'], PROCESSING)
        self.assertEqual(resumed['result_ref'], 'reply-1')
        self.assertEqual(resumed['attempts'], 1)

    def test_delivery_requires_stored_reply(self):
        self.ledger.ensure_job('message-1')
        lease = self.ledger.acquire_lease('message-1', 'worker-1')

        with self.assertRaises(ValueError):
            self.ledger.mark_delivery_queued(
                'message-1',
                lease['lease_token'],
            )

    def test_delivery_queued_releases_lease(self):
        self.ledger.ensure_job('message-1')
        lease = self.ledger.acquire_lease('message-1', 'worker-1')
        self.ledger.mark_reply_stored(
            'message-1',
            lease['lease_token'],
            'reply-1',
        )
        resumed = self.ledger.acquire_lease('message-1', 'worker-2')

        record = self.ledger.mark_delivery_queued(
            'message-1',
            resumed['lease_token'],
        )

        self.assertEqual(record['state'], DELIVERY_QUEUED)
        self.assertIsNone(record['lease_token'])

    def test_retry_sets_backoff_and_releases_lease(self):
        self.ledger.ensure_job('message-1')
        lease = self.ledger.acquire_lease('message-1', 'worker-1')

        record = self.ledger.mark_retry(
            'message-1',
            lease['lease_token'],
            'temporary provider error',
        )

        self.assertEqual(record['state'], RETRY_WAIT)
        self.assertEqual(record['error'], 'temporary provider error')
        self.assertEqual(
            datetime.fromisoformat(record['next_attempt_at']),
            self.now + timedelta(seconds=30),
        )
        self.assertIsNone(record['lease_token'])

    def test_retry_cannot_be_acquired_before_retry_time(self):
        self.ledger.ensure_job('message-1')
        lease = self.ledger.acquire_lease('message-1', 'worker-1')
        self.ledger.mark_retry(
            'message-1',
            lease['lease_token'],
            'temporary provider error',
        )

        self.assertIsNone(
            self.ledger.acquire_lease('message-1', 'worker-2')
        )

    def test_retry_can_be_acquired_after_retry_time(self):
        self.ledger.ensure_job('message-1')
        lease = self.ledger.acquire_lease('message-1', 'worker-1')
        self.ledger.mark_retry(
            'message-1',
            lease['lease_token'],
            'temporary provider error',
        )

        self.now += timedelta(seconds=31)
        record = self.ledger.acquire_lease('message-1', 'worker-2')

        self.assertEqual(record['state'], PROCESSING)
        self.assertEqual(record['attempts'], 2)

    def test_delivery_queued_job_cannot_be_reacquired(self):
        self.ledger.ensure_job('message-1')
        lease = self.ledger.acquire_lease('message-1', 'worker-1')
        self.ledger.mark_reply_stored(
            'message-1',
            lease['lease_token'],
            'reply-1',
        )
        resumed = self.ledger.acquire_lease('message-1', 'worker-2')
        self.ledger.mark_delivery_queued(
            'message-1',
            resumed['lease_token'],
        )

        self.assertIsNone(
            self.ledger.acquire_lease('message-1', 'worker-3')
        )

    def test_fifth_failed_attempt_marks_job_failed(self):
        self.ledger.ensure_job('message-1')

        for attempt in range(1, 5):
            lease = self.ledger.acquire_lease('message-1', 'worker')
            self.assertEqual(lease['attempts'], attempt)

            self.ledger.mark_retry(
                'message-1',
                lease['lease_token'],
                'temporary provider error',
            )
            self.now += timedelta(seconds=1000)

        fifth_lease = self.ledger.acquire_lease('message-1', 'worker')
        self.assertEqual(fifth_lease['attempts'], 5)

        record = self.ledger.mark_retry(
            'message-1',
            fifth_lease['lease_token'],
            'final provider error',
        )

        self.assertEqual(record['state'], FAILED)
        self.assertEqual(record['attempts'], 5)
        self.assertEqual(record['error'], 'final provider error')
        self.assertIsNone(record['next_attempt_at'])
        self.assertIsNone(record['lease_token'])
        self.assertIsNone(
            self.ledger.acquire_lease('message-1', 'another-worker')
        )

    def test_expired_fifth_lease_marks_job_failed(self):
        self.ledger.ensure_job('message-1')

        for attempt in range(1, 5):
            lease = self.ledger.acquire_lease('message-1', 'worker')
            self.assertEqual(lease['attempts'], attempt)

            self.ledger.mark_retry(
                'message-1',
                lease['lease_token'],
                'temporary provider error',
            )
            self.now += timedelta(seconds=1000)

        fifth_lease = self.ledger.acquire_lease('message-1', 'worker')
        self.assertEqual(fifth_lease['attempts'], 5)

        self.now += timedelta(seconds=301)
        next_lease = self.ledger.acquire_lease(
            'message-1',
            'replacement-worker',
        )

        self.assertIsNone(next_lease)

        record = self.ledger.get('message-1')
        self.assertEqual(record['state'], FAILED)
        self.assertEqual(record['attempts'], 5)
        self.assertIsNone(record['lease_token'])
        self.assertIsNone(record['lease_expires_at'])

    def test_pending_job_recovery_waits_for_cooldown(self):
        self.ledger.ensure_job('message-1')

        self.assertFalse(
            self.ledger.reserve_recovery_enqueue('message-1')
        )

        self.now += timedelta(seconds=300)

        self.assertTrue(
            self.ledger.reserve_recovery_enqueue('message-1')
        )
        self.assertFalse(
            self.ledger.reserve_recovery_enqueue('message-1')
        )

    def test_recovery_reservation_retries_after_concurrent_reservation(self):
        self.ledger.ensure_job('message-1')
        original_replace = self.storage.replace_if_match

        def competing_replace(resource_id, content, etag):
            current_content, current_etag = self.storage.read_with_etag(resource_id)
            competing_record = json.loads(current_content.decode('utf-8'))
            competing_record['last_recovery_enqueued_at'] = self.now.isoformat()

            self.assertTrue(
                original_replace(
                    resource_id,
                    self.ledger._encode(competing_record),
                    current_etag,
                )
            )
            self.storage.replace_if_match = original_replace
            return original_replace(resource_id, content, etag)

        self.storage.replace_if_match = competing_replace

        self.assertFalse(
            self.ledger.reserve_recovery_enqueue(
                'message-1',
                allow_fresh_pending=True,
            )
        )
        self.assertEqual(
            self.ledger.get('message-1')['last_recovery_enqueued_at'],
            self.now.isoformat(),
        )

    def test_fresh_pending_job_can_be_reserved_immediately(self):
        self.ledger.ensure_job('message-1')

        self.assertTrue(
            self.ledger.reserve_recovery_enqueue(
                'message-1',
                allow_fresh_pending=True,
            )
        )
        self.assertFalse(
            self.ledger.reserve_recovery_enqueue(
                'message-1',
                allow_fresh_pending=True,
            )
        )

    def test_fresh_pending_job_still_waits_by_default(self):
        self.ledger.ensure_job('message-1')

        self.assertFalse(
            self.ledger.reserve_recovery_enqueue('message-1')
        )

    def test_processing_job_recovery_waits_for_lease_expiry(self):
        self.ledger.ensure_job('message-1')
        self.ledger.acquire_lease('message-1', 'worker-1')

        self.assertFalse(
            self.ledger.reserve_recovery_enqueue('message-1')
        )

        self.now += timedelta(seconds=301)

        self.assertTrue(
            self.ledger.reserve_recovery_enqueue('message-1')
        )

    def test_retry_wait_recovery_requires_due_deadline(self):
        self.ledger.ensure_job('message-1')
        lease = self.ledger.acquire_lease('message-1', 'worker-1')
        self.ledger.mark_retry(
            'message-1',
            lease['lease_token'],
            'temporary failure',
        )

        self.assertFalse(
            self.ledger.reserve_recovery_enqueue('message-1')
        )

        self.now += timedelta(seconds=30)

        self.assertTrue(
            self.ledger.reserve_recovery_enqueue('message-1')
        )

    def test_retry_wait_without_deadline_is_not_recovered(self):
        self.ledger.ensure_job('message-1')
        content, etag = self.storage.read_with_etag('message-1')
        record = json.loads(content.decode('utf-8'))
        record['state'] = RETRY_WAIT
        record['next_attempt_at'] = None
        self.assertTrue(
            self.storage.replace_if_match(
                'message-1',
                self.ledger._encode(record),
                etag,
            )
        )

        self.assertFalse(
            self.ledger.reserve_recovery_enqueue('message-1')
        )

    def test_reply_stored_without_retry_deadline_can_be_recovered(self):
        self.ledger.ensure_job('message-1')
        lease = self.ledger.acquire_lease('message-1', 'worker-1')
        self.ledger.mark_reply_stored(
            'message-1',
            lease['lease_token'],
            'reply-1',
        )

        self.assertTrue(
            self.ledger.reserve_recovery_enqueue('message-1')
        )

    def test_reply_stored_with_future_retry_deadline_is_not_recovered(self):
        self.ledger.ensure_job('message-1')
        lease = self.ledger.acquire_lease('message-1', 'worker-1')
        self.ledger.mark_reply_stored(
            'message-1',
            lease['lease_token'],
            'reply-1',
        )
        content, etag = self.storage.read_with_etag('message-1')
        record = json.loads(content.decode('utf-8'))
        record['next_attempt_at'] = (
            self.now + timedelta(seconds=60)
        ).isoformat()
        self.assertTrue(
            self.storage.replace_if_match(
                'message-1',
                self.ledger._encode(record),
                etag,
            )
        )

        self.assertFalse(
            self.ledger.reserve_recovery_enqueue('message-1')
        )

    def test_retry_exhaustion_creates_failure_notification_reference(self):
        self.ledger.ensure_job('message-1')

        for attempt in range(5):
            lease = self.ledger.acquire_lease('message-1', 'worker')
            result = self.ledger.mark_retry(
                'message-1',
                lease['lease_token'],
                'provider error',
            )
            if attempt < 4:
                self.now += timedelta(seconds=1000)

        self.assertEqual(result['state'], FAILED)
        self.assertEqual(
            result['failure_notification_state'],
            'PENDING',
        )
        self.assertTrue(result['failure_notification_ref'])
        self.assertEqual(
            result['failure_notification_ref'],
            self.ledger.get('message-1')['failure_notification_ref'],
        )

    def test_expired_lease_exhaustion_creates_failure_notification(self):
        self.ledger.ensure_job('message-1')

        for attempt in range(5):
            lease = self.ledger.acquire_lease('message-1', 'worker')
            if attempt < 4:
                self.ledger.mark_retry(
                    'message-1',
                    lease['lease_token'],
                    'provider error',
                )
                self.now += timedelta(seconds=1000)

        self.now += timedelta(seconds=301)
        self.assertIsNone(
            self.ledger.acquire_lease('message-1', 'recovery-worker')
        )

        record = self.ledger.get('message-1')
        self.assertEqual(record['state'], FAILED)
        self.assertEqual(
            record['failure_notification_state'],
            'PENDING',
        )
        self.assertTrue(record['failure_notification_ref'])

    def test_failure_notification_reservation_obeys_cooldown(self):
        self.ledger.ensure_job('message-1')

        for attempt in range(5):
            lease = self.ledger.acquire_lease('message-1', 'worker')
            result = self.ledger.mark_retry(
                'message-1',
                lease['lease_token'],
                'provider error',
            )
            if attempt < 4:
                self.now += timedelta(seconds=1000)

        self.assertEqual(result['state'], FAILED)
        self.assertTrue(
            self.ledger.reserve_failure_notification_enqueue('message-1')
        )
        self.assertFalse(
            self.ledger.reserve_failure_notification_enqueue('message-1')
        )

        self.now += timedelta(seconds=301)
        self.assertTrue(
            self.ledger.reserve_failure_notification_enqueue('message-1')
        )

    def _create_failed_job(self, job_id='message-failed'):
        self.ledger.ensure_job(job_id)

        for attempt in range(5):
            lease = self.ledger.acquire_lease(job_id, 'worker')
            result = self.ledger.mark_retry(
                job_id,
                lease['lease_token'],
                'provider error',
            )
            if attempt < 4:
                self.now += timedelta(seconds=1000)

        self.assertEqual(result['state'], FAILED)
        return job_id

    def test_failure_notification_can_be_marked_queued(self):
        job_id = self._create_failed_job()

        record = self.ledger.mark_failure_notification(
            job_id,
            FAILURE_NOTIFICATION_QUEUED,
        )

        self.assertEqual(
            record['failure_notification_state'],
            FAILURE_NOTIFICATION_QUEUED,
        )
        self.assertEqual(
            self.ledger.get(job_id)['failure_notification_state'],
            FAILURE_NOTIFICATION_QUEUED,
        )

    def test_failure_notification_can_be_marked_skipped(self):
        job_id = self._create_failed_job()

        record = self.ledger.mark_failure_notification(
            job_id,
            FAILURE_NOTIFICATION_SKIPPED,
        )

        self.assertEqual(
            record['failure_notification_state'],
            FAILURE_NOTIFICATION_SKIPPED,
        )

    def test_failure_notification_transition_is_idempotent(self):
        job_id = self._create_failed_job()

        first = self.ledger.mark_failure_notification(
            job_id,
            FAILURE_NOTIFICATION_QUEUED,
        )
        second = self.ledger.mark_failure_notification(
            job_id,
            FAILURE_NOTIFICATION_QUEUED,
        )

        self.assertEqual(second, first)

    def test_failure_notification_cannot_overwrite_terminal_notice_state(self):
        job_id = self._create_failed_job()
        self.ledger.mark_failure_notification(
            job_id,
            FAILURE_NOTIFICATION_SKIPPED,
        )

        result = self.ledger.mark_failure_notification(
            job_id,
            FAILURE_NOTIFICATION_QUEUED,
        )

        self.assertIsNone(result)
        self.assertEqual(
            self.ledger.get(job_id)['failure_notification_state'],
            FAILURE_NOTIFICATION_SKIPPED,
        )

    def test_failure_notification_transition_requires_failed_job(self):
        self.ledger.ensure_job('message-pending')

        result = self.ledger.mark_failure_notification(
            'message-pending',
            FAILURE_NOTIFICATION_QUEUED,
        )

        self.assertIsNone(result)

    def test_failure_notification_transition_rejects_invalid_state(self):
        job_id = self._create_failed_job()

        with self.assertRaises(ValueError):
            self.ledger.mark_failure_notification(job_id, 'UNKNOWN')

    def test_failure_notification_transition_rejects_non_positive_conflicts(self):
        job_id = self._create_failed_job()

        with self.assertRaises(ValueError):
            self.ledger.mark_failure_notification(
                job_id,
                FAILURE_NOTIFICATION_QUEUED,
                max_conflicts=0,
            )

    def test_terminal_jobs_are_not_recovered(self):
        for state in (DELIVERY_QUEUED, FAILED):
            job_id = 'message-' + state.lower()
            self.ledger.ensure_job(job_id)
            content, etag = self.storage.read_with_etag(job_id)
            record = json.loads(content.decode('utf-8'))
            record['state'] = state
            self.assertTrue(
                self.storage.replace_if_match(
                    job_id,
                    self.ledger._encode(record),
                    etag,
                )
            )

            self.assertFalse(
                self.ledger.reserve_recovery_enqueue(job_id)
            )

    def test_missing_job_cannot_be_reserved_for_recovery(self):
        self.assertFalse(
            self.ledger.reserve_recovery_enqueue('missing')
        )

    def test_recovery_reservation_rejects_non_positive_limits(self):
        with self.assertRaises(ValueError):
            self.ledger.reserve_recovery_enqueue(
                'message-1',
                cooldown_seconds=0,
            )

        with self.assertRaises(ValueError):
            self.ledger.reserve_recovery_enqueue(
                'message-1',
                max_conflicts=0,
            )

    def test_missing_job_raises_key_error(self):
        with self.assertRaises(KeyError):
            self.ledger.acquire_lease('missing', 'worker-1')

    def test_rejects_non_positive_max_attempts(self):
        with self.assertRaises(ValueError):
            AIProcessingLedger(
                storage=self.storage,
                max_attempts=0,
                now=lambda: self.now,
            )

    def test_rejects_non_positive_lease_duration(self):
        with self.assertRaises(ValueError):
            AIProcessingLedger(
                storage=self.storage,
                lease_seconds=0,
                now=lambda: self.now,
            )

    def test_stored_reply_delivery_failure_does_not_exhaust_attempts(self):
        self.ledger.ensure_job('message-1')

        for attempt in range(1, 5):
            lease = self.ledger.acquire_lease('message-1', 'worker')
            self.assertEqual(lease['attempts'], attempt)
            self.ledger.mark_retry(
                'message-1',
                lease['lease_token'],
                'temporary provider error',
            )
            self.now += timedelta(seconds=1000)

        fifth_lease = self.ledger.acquire_lease('message-1', 'worker')
        self.assertEqual(fifth_lease['attempts'], 5)

        stored = self.ledger.mark_reply_stored(
            'message-1',
            fifth_lease['lease_token'],
            'reply-1',
        )
        self.assertEqual(stored['state'], REPLY_STORED)

        delivery_lease = self.ledger.acquire_lease(
            'message-1',
            'delivery-worker',
        )
        self.assertEqual(delivery_lease['attempts'], 5)

        retried = self.ledger.mark_retry(
            'message-1',
            delivery_lease['lease_token'],
            'temporary delivery scheduling error',
        )

        self.assertEqual(retried['state'], REPLY_STORED)
        self.assertEqual(retried['attempts'], 5)
        self.assertEqual(retried['result_ref'], 'reply-1')
        self.assertEqual(
            retried['error'],
            'temporary delivery scheduling error',
        )
        self.assertEqual(
            datetime.fromisoformat(retried['next_attempt_at']),
            self.now + timedelta(seconds=480),
        )
        self.assertIsNone(retried['lease_token'])
