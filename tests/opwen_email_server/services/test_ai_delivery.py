import json

from datetime import datetime
from datetime import timedelta
from datetime import timezone
from unittest import TestCase

from opwen_email_server.services.ai_delivery import ACCEPTED
from opwen_email_server.services.ai_delivery import DELIVERED
from opwen_email_server.services.ai_delivery import BOUNCED
from opwen_email_server.services.ai_delivery import AIDeliveryLedger
from opwen_email_server.services.ai_delivery import FAILED
from opwen_email_server.services.ai_delivery import PENDING
from opwen_email_server.services.ai_delivery import REJECTED
from opwen_email_server.services.ai_delivery import RETRYABLE
from opwen_email_server.services.ai_delivery import RETRY_WAIT
from opwen_email_server.services.ai_delivery import SENDING
from opwen_email_server.services.ai_delivery import UNKNOWN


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


class AIDeliveryLedgerTests(TestCase):

    def setUp(self):
        self.now = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)
        self.storage = InMemoryConditionalStorage()
        self.ledger = AIDeliveryLedger(
            storage=self.storage,
            lease_seconds=300,
            max_attempts=3,
            now=lambda: self.now,
        )

    def _start_delivery(self, result_ref='reply-1'):
        self.ledger.ensure_delivery(result_ref)
        return self.ledger.acquire_lease(result_ref, 'worker-1')

    def test_ensure_delivery_creates_pending_record(self):
        record = self.ledger.ensure_delivery('reply-1')

        self.assertEqual(record['result_ref'], 'reply-1')
        self.assertEqual(record['state'], PENDING)
        self.assertEqual(record['attempts'], 0)
        self.assertEqual(record['attempt_history'], [])

    def test_ensure_delivery_returns_existing_record(self):
        original = self.ledger.ensure_delivery('reply-1')

        existing = self.ledger.ensure_delivery('reply-1')

        self.assertEqual(existing, original)

    def test_ensure_delivery_rejects_empty_reference(self):
        with self.assertRaises(ValueError):
            self.ledger.ensure_delivery('')

    def test_acquires_lease_and_records_attempt(self):
        record = self._start_delivery()

        self.assertEqual(record['state'], SENDING)
        self.assertEqual(record['lease_owner'], 'worker-1')
        self.assertTrue(record['lease_token'])
        self.assertEqual(record['attempts'], 1)
        self.assertEqual(len(record['attempt_history']), 1)
        self.assertEqual(record['attempt_history'][0]['outcome'], SENDING)
        self.assertEqual(
            record['attempt_history'][0]['attempt_id'],
            record['lease_token'],
        )

    def test_active_lease_cannot_be_acquired_twice(self):
        first = self._start_delivery()

        second = self.ledger.acquire_lease('reply-1', 'worker-2')

        self.assertIsNone(second)
        self.assertEqual(
            self.ledger.get('reply-1')['lease_token'],
            first['lease_token'],
        )

    def test_expired_sending_lease_becomes_unknown(self):
        first = self._start_delivery()

        self.now += timedelta(seconds=301)
        second = self.ledger.acquire_lease('reply-1', 'worker-2')

        record = self.ledger.get('reply-1')
        self.assertIsNone(second)
        self.assertEqual(record['state'], UNKNOWN)
        self.assertEqual(record['attempts'], 1)
        self.assertIsNone(record['lease_token'])
        self.assertEqual(record['attempt_history'][0]['outcome'], UNKNOWN)
        self.assertIsNotNone(first['lease_token'])

    def test_expire_stale_lease_marks_expired_attempt_unknown(self):
        first = self._start_delivery()

        self.now += timedelta(seconds=301)
        expired = self.ledger.expire_stale_lease('reply-1')

        record = self.ledger.get('reply-1')
        self.assertTrue(expired)
        self.assertEqual(record['state'], UNKNOWN)
        self.assertEqual(record['attempts'], 1)
        self.assertIsNone(record['lease_owner'])
        self.assertIsNone(record['lease_token'])
        self.assertIsNone(record['lease_expires_at'])
        self.assertEqual(record['attempt_history'][0]['attempt_id'],
                         first['lease_token'])
        self.assertEqual(record['attempt_history'][0]['outcome'], UNKNOWN)
        self.assertIsNotNone(record['attempt_history'][0]['finished_at'])
        self.assertIn('lease expired', record['error'].lower())

    def test_expire_stale_lease_leaves_active_lease_untouched(self):
        first = self._start_delivery()

        expired = self.ledger.expire_stale_lease('reply-1')

        record = self.ledger.get('reply-1')
        self.assertFalse(expired)
        self.assertEqual(record['state'], SENDING)
        self.assertEqual(record['lease_token'], first['lease_token'])
        self.assertEqual(record['attempt_history'][0]['outcome'], SENDING)

    def test_expire_stale_lease_does_not_change_non_sending_record(self):
        self.ledger.ensure_delivery('reply-1')

        expired = self.ledger.expire_stale_lease('reply-1')

        self.assertFalse(expired)
        self.assertEqual(self.ledger.get('reply-1')['state'], PENDING)

    def test_expired_worker_cannot_complete_before_recovery(self):
        first = self._start_delivery()

        self.now += timedelta(seconds=301)

        result = self.ledger.complete_attempt(
            'reply-1',
            first['lease_token'],
            ACCEPTED,
            status_code=202,
        )

        self.assertIsNone(result)
        record = self.ledger.get('reply-1')
        self.assertEqual(record['state'], SENDING)
        self.assertEqual(record['attempt_history'][0]['outcome'], SENDING)

    def test_stale_worker_cannot_complete_expired_attempt(self):
        first = self._start_delivery()

        self.now += timedelta(seconds=301)
        self.ledger.acquire_lease('reply-1', 'worker-2')

        result = self.ledger.complete_attempt(
            'reply-1',
            first['lease_token'],
            ACCEPTED,
            status_code=202,
        )

        self.assertIsNone(result)
        self.assertEqual(self.ledger.get('reply-1')['state'], UNKNOWN)

    def test_accepted_delivery_is_not_acquired_again(self):
        sending = self._start_delivery()

        accepted = self.ledger.complete_attempt(
            'reply-1',
            sending['lease_token'],
            ACCEPTED,
            status_code=202,
        )

        second = self.ledger.acquire_lease('reply-1', 'worker-2')

        self.assertEqual(accepted['state'], ACCEPTED)
        self.assertIsNone(second)
        self.assertEqual(self.ledger.get('reply-1')['attempts'], 1)

    def test_429_retry_uses_retry_after_exactly(self):
        sending = self._start_delivery()

        record = self.ledger.complete_attempt(
            'reply-1',
            sending['lease_token'],
            RETRYABLE,
            status_code=429,
            retry_after_seconds=7200,
        )

        self.assertEqual(record['state'], RETRY_WAIT)
        self.assertEqual(
            datetime.fromisoformat(record['next_attempt_at']),
            self.now + timedelta(seconds=7200),
        )

    def test_retry_without_retry_after_uses_default_backoff(self):
        sending = self._start_delivery()

        record = self.ledger.complete_attempt(
            'reply-1',
            sending['lease_token'],
            RETRYABLE,
            status_code=429,
        )

        self.assertEqual(
            datetime.fromisoformat(record['next_attempt_at']),
            self.now + timedelta(seconds=30),
        )

    def test_retry_wait_cannot_be_acquired_early(self):
        sending = self._start_delivery()

        self.ledger.complete_attempt(
            'reply-1',
            sending['lease_token'],
            RETRYABLE,
            status_code=429,
            retry_after_seconds=60,
        )

        self.assertIsNone(
            self.ledger.acquire_lease('reply-1', 'worker-2')
        )

        self.now += timedelta(seconds=61)
        second = self.ledger.acquire_lease('reply-1', 'worker-2')

        self.assertEqual(second['state'], SENDING)
        self.assertEqual(second['attempts'], 2)

    def test_retry_limit_moves_delivery_to_failed(self):
        for attempt in range(3):
            sending = (
                self._start_delivery()
                if attempt == 0
                else self.ledger.acquire_lease('reply-1', 'worker-1')
            )
            record = self.ledger.complete_attempt(
                'reply-1',
                sending['lease_token'],
                RETRYABLE,
                status_code=429,
            )
            if attempt < 2:
                self.now = datetime.fromisoformat(
                    record['next_attempt_at']
                )

        self.assertEqual(record['state'], FAILED)
        self.assertEqual(record['attempts'], 3)

    def test_rejected_delivery_is_not_retried(self):
        sending = self._start_delivery()

        record = self.ledger.complete_attempt(
            'reply-1',
            sending['lease_token'],
            REJECTED,
            status_code=400,
            error='Invalid recipient',
        )

        self.assertEqual(record['state'], REJECTED)
        self.assertIsNone(
            self.ledger.acquire_lease('reply-1', 'worker-2')
        )

    def test_unknown_outcome_is_not_retried(self):
        sending = self._start_delivery()

        record = self.ledger.complete_attempt(
            'reply-1',
            sending['lease_token'],
            UNKNOWN,
            error='Send outcome could not be confirmed',
        )

        self.assertEqual(record['state'], UNKNOWN)
        self.assertIsNone(
            self.ledger.acquire_lease('reply-1', 'worker-2')
        )

    def test_unsupported_outcome_is_rejected(self):
        sending = self._start_delivery()

        with self.assertRaises(ValueError):
            self.ledger.complete_attempt(
                'reply-1',
                sending['lease_token'],
                'SOMETHING_ELSE',
            )

    def test_stale_lease_token_cannot_complete_attempt(self):
        self._start_delivery()

        result = self.ledger.complete_attempt(
            'reply-1',
            'not-the-lease-token',
            ACCEPTED,
            status_code=202,
        )

        self.assertIsNone(result)
        self.assertEqual(self.ledger.get('reply-1')['state'], SENDING)

    def test_pending_delivery_becomes_recoverable_after_cooldown(self):
        self.ledger.ensure_delivery('reply-1')

        self.assertFalse(
            self.ledger.reserve_recovery_enqueue(
                'reply-1',
                cooldown_seconds=300,
            )
        )

        self.now += timedelta(seconds=300)

        self.assertTrue(
            self.ledger.reserve_recovery_enqueue(
                'reply-1',
                cooldown_seconds=300,
            )
        )

        record = self.ledger.get('reply-1')
        self.assertEqual(record['state'], PENDING)
        self.assertEqual(
            record['updated_at'],
            datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc).isoformat(),
        )

    def test_recovery_reservation_retries_after_concurrent_reservation(self):
        self.ledger.ensure_delivery('reply-1')
        self.now += timedelta(seconds=300)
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
                'reply-1',
                cooldown_seconds=300,
            )
        )
        self.assertEqual(
            self.ledger.get('reply-1')['last_recovery_enqueued_at'],
            self.now.isoformat(),
        )

    def test_recovery_reservation_obeys_cooldown(self):
        self.ledger.ensure_delivery('reply-1')
        self.now += timedelta(seconds=300)

        first = self.ledger.reserve_recovery_enqueue(
            'reply-1',
            cooldown_seconds=300,
        )
        second = self.ledger.reserve_recovery_enqueue(
            'reply-1',
            cooldown_seconds=300,
        )

        self.assertTrue(first)
        self.assertFalse(second)

        self.now += timedelta(seconds=300)

        self.assertTrue(
            self.ledger.reserve_recovery_enqueue(
                'reply-1',
                cooldown_seconds=300,
            )
        )

    def test_due_retry_wait_can_be_reserved_without_state_change(self):
        sending = self._start_delivery()
        retry = self.ledger.complete_attempt(
            'reply-1',
            sending['lease_token'],
            RETRYABLE,
            retry_after_seconds=60,
        )
        self.now += timedelta(seconds=61)

        reserved = self.ledger.reserve_recovery_enqueue(
            'reply-1',
            cooldown_seconds=300,
        )

        record = self.ledger.get('reply-1')
        self.assertTrue(reserved)
        self.assertEqual(record['state'], RETRY_WAIT)
        self.assertEqual(record['updated_at'], retry['updated_at'])
        self.assertEqual(record['next_attempt_at'], retry['next_attempt_at'])

    def test_recovery_does_not_reserve_sending_or_terminal_deliveries(self):
        self.ledger.ensure_delivery('sending')
        self.ledger.acquire_lease('sending', 'worker-1')

        self.ledger.ensure_delivery('unknown')
        unknown = self.ledger.acquire_lease('unknown', 'worker-1')
        self.ledger.complete_attempt(
            'unknown',
            unknown['lease_token'],
            UNKNOWN,
        )

        self.ledger.ensure_delivery('accepted')
        accepted = self.ledger.acquire_lease('accepted', 'worker-1')
        self.ledger.complete_attempt(
            'accepted',
            accepted['lease_token'],
            ACCEPTED,
            status_code=202,
        )

        self.now += timedelta(seconds=600)

        for result_ref in ('sending', 'unknown', 'accepted'):
            with self.subTest(result_ref=result_ref):
                self.assertFalse(
                    self.ledger.reserve_recovery_enqueue(
                        result_ref,
                        cooldown_seconds=300,
                    )
                )

    def test_delivered_event_resolves_active_attempt_and_clears_lease(self):
        sending = self._start_delivery()

        applied = self.ledger.apply_provider_event(
            'reply-1',
            sending['lease_token'],
            'delivered',
            1794220000,
            'sg-message-1',
            event_id='event-1',
        )

        record = self.ledger.get('reply-1')
        self.assertTrue(applied)
        self.assertEqual(record['state'], DELIVERED)
        self.assertIsNone(record['lease_token'])
        self.assertEqual(record['attempt_history'][0]['outcome'], DELIVERED)

        stale_completion = self.ledger.complete_attempt(
            'reply-1',
            sending['lease_token'],
            ACCEPTED,
            status_code=202,
        )
        self.assertIsNone(stale_completion)
        self.assertEqual(self.ledger.get('reply-1')['state'], DELIVERED)

    def test_duplicate_provider_event_is_ignored(self):
        sending = self._start_delivery()
        arguments = (
            'reply-1',
            sending['lease_token'],
            'delivered',
            1794220000,
            'sg-message-1',
        )

        first = self.ledger.apply_provider_event(
            *arguments,
            event_id='event-1',
        )
        duplicate = self.ledger.apply_provider_event(
            *arguments,
            event_id='event-1',
        )

        record = self.ledger.get('reply-1')
        self.assertTrue(first)
        self.assertFalse(duplicate)
        self.assertEqual(
            len(record['attempt_history'][0]['provider_events']),
            1,
        )

    def test_delivered_event_does_not_overwrite_bounce(self):
        sending = self._start_delivery()

        bounced = self.ledger.apply_provider_event(
            'reply-1',
            sending['lease_token'],
            'bounce',
            1794220000,
            'sg-message-1',
            event_id='event-bounce',
            reason='Mailbox does not exist',
        )
        delivered = self.ledger.apply_provider_event(
            'reply-1',
            sending['lease_token'],
            'delivered',
            1794220001,
            'sg-message-1',
            event_id='event-delivered',
        )

        record = self.ledger.get('reply-1')
        self.assertTrue(bounced)
        self.assertFalse(delivered)
        self.assertEqual(record['state'], BOUNCED)
        self.assertEqual(record['attempt_history'][0]['outcome'], BOUNCED)
        self.assertEqual(
            len(record['attempt_history'][0]['provider_events']),
            2,
        )

    def test_bounce_can_correct_an_earlier_delivered_event(self):
        sending = self._start_delivery()

        self.assertTrue(self.ledger.apply_provider_event(
            'reply-1',
            sending['lease_token'],
            'delivered',
            1794220000,
            'sg-message-1',
            event_id='event-delivered',
        ))
        self.assertTrue(self.ledger.apply_provider_event(
            'reply-1',
            sending['lease_token'],
            'bounce',
            1794220001,
            'sg-message-1',
            event_id='event-bounce',
        ))

        record = self.ledger.get('reply-1')
        self.assertEqual(record['state'], BOUNCED)
        self.assertEqual(record['attempt_history'][0]['outcome'], BOUNCED)

    def test_event_for_older_attempt_does_not_change_current_attempt(self):
        first = self._start_delivery()
        retry = self.ledger.complete_attempt(
            'reply-1',
            first['lease_token'],
            RETRYABLE,
            status_code=429,
            retry_after_seconds=1,
        )

        self.now = datetime.fromisoformat(retry['next_attempt_at'])
        second = self.ledger.acquire_lease('reply-1', 'worker-2')

        applied = self.ledger.apply_provider_event(
            'reply-1',
            first['lease_token'],
            'delivered',
            1794220000,
            'sg-message-1',
            event_id='event-old-attempt',
        )

        record = self.ledger.get('reply-1')
        self.assertTrue(applied)
        self.assertEqual(record['state'], SENDING)
        self.assertEqual(record['lease_token'], second['lease_token'])
        self.assertEqual(record['attempt_history'][0]['outcome'], DELIVERED)
        self.assertEqual(record['attempt_history'][1]['outcome'], SENDING)

    def test_unsupported_provider_event_does_not_change_record(self):
        sending = self._start_delivery()

        applied = self.ledger.apply_provider_event(
            'reply-1',
            sending['lease_token'],
            'open',
            1794220000,
            'sg-message-1',
            event_id='event-open',
        )

        record = self.ledger.get('reply-1')
        self.assertFalse(applied)
        self.assertEqual(record['state'], SENDING)
        self.assertEqual(record['attempt_history'][0]['outcome'], SENDING)

    def test_ensure_mailbox_indexing_initializes_both_folders(self):
        self.ledger.ensure_delivery('reply-1')

        record = self.ledger.ensure_mailbox_indexing('reply-1')

        for folder in ('sent', 'received'):
            self.assertEqual(
                record['mailbox_indexing'][folder]['state'],
                'PENDING',
            )
            self.assertEqual(
                record['mailbox_indexing'][folder]['attempts'],
                0,
            )
            self.assertIsNone(
                record['mailbox_indexing'][folder]['last_enqueued_at'],
            )
            self.assertIsNone(
                record['mailbox_indexing'][folder]['indexed_at'],
            )

    def test_ensure_mailbox_indexing_preserves_existing_progress(self):
        self.ledger.ensure_delivery('reply-1')
        self.ledger.ensure_mailbox_indexing('reply-1')
        self.assertTrue(self.ledger.mark_indexed('reply-1', 'sent'))

        result = self.storage.read_with_etag('reply-1')
        content, etag = result
        record = json.loads(content.decode('utf-8'))
        del record['mailbox_indexing']['received']
        self.assertTrue(self.storage.replace_if_match(
            'reply-1',
            self.ledger._encode(record),
            etag,
        ))

        updated = self.ledger.ensure_mailbox_indexing('reply-1')

        self.assertEqual(
            updated['mailbox_indexing']['sent']['state'],
            'INDEXED',
        )
        self.assertEqual(
            updated['mailbox_indexing']['received']['state'],
            'PENDING',
        )

    def test_indexing_enqueue_has_independent_folder_cooldowns(self):
        sending = self._start_delivery()
        self.ledger.complete_attempt(
            'reply-1',
            sending['lease_token'],
            ACCEPTED,
            status_code=202,
        )
        self.ledger.ensure_mailbox_indexing('reply-1')

        self.assertTrue(
            self.ledger.reserve_indexing_enqueue('reply-1', 'sent')
        )
        self.assertFalse(
            self.ledger.reserve_indexing_enqueue('reply-1', 'sent')
        )

        self.assertTrue(
            self.ledger.reserve_indexing_enqueue('reply-1', 'received')
        )

        self.now += timedelta(seconds=301)

        self.assertTrue(
            self.ledger.reserve_indexing_enqueue('reply-1', 'sent')
        )

        record = self.ledger.get('reply-1')
        self.assertEqual(
            record['mailbox_indexing']['sent']['attempts'],
            2,
        )
        self.assertEqual(
            record['mailbox_indexing']['received']['attempts'],
            1,
        )

    def test_indexing_enqueue_rejects_unaccepted_delivery(self):
        self.ledger.ensure_delivery('reply-1')
        self.ledger.ensure_mailbox_indexing('reply-1')

        self.assertFalse(
            self.ledger.reserve_indexing_enqueue('reply-1', 'sent')
        )
        self.assertFalse(
            self.ledger.reserve_indexing_enqueue('reply-1', 'received')
        )

        record = self.ledger.get('reply-1')
        self.assertEqual(record['state'], PENDING)
        self.assertEqual(record['mailbox_indexing']['sent']['attempts'], 0)
        self.assertEqual(record['mailbox_indexing']['received']['attempts'], 0)

    def test_mark_indexed_preserves_delivery_state_and_timestamp(self):
        original = self.ledger.ensure_delivery('reply-1')
        self.ledger.ensure_mailbox_indexing('reply-1')

        marked = self.ledger.mark_indexed('reply-1', 'sent')
        record = self.ledger.get('reply-1')

        self.assertTrue(marked)
        self.assertEqual(record['state'], original['state'])
        self.assertEqual(record['updated_at'], original['updated_at'])
        self.assertEqual(
            record['mailbox_indexing']['sent']['state'],
            'INDEXED',
        )
        self.assertEqual(
            record['mailbox_indexing']['received']['state'],
            'PENDING',
        )
        self.assertEqual(
            record['mailbox_indexing']['sent']['indexed_at'],
            self.now.isoformat(),
        )

    def test_mark_indexed_is_idempotent(self):
        self.ledger.ensure_delivery('reply-1')
        self.ledger.ensure_mailbox_indexing('reply-1')

        self.assertTrue(self.ledger.mark_indexed('reply-1', 'received'))
        first = self.ledger.get('reply-1')
        indexed_at = first['mailbox_indexing']['received']['indexed_at']

        self.now += timedelta(seconds=60)

        self.assertTrue(self.ledger.mark_indexed('reply-1', 'received'))
        second = self.ledger.get('reply-1')

        self.assertEqual(
            second['mailbox_indexing']['received']['indexed_at'],
            indexed_at,
        )

    def test_indexing_methods_validate_folder_and_missing_record(self):
        self.ledger.ensure_delivery('reply-1')
        self.ledger.ensure_mailbox_indexing('reply-1')

        with self.assertRaises(ValueError):
            self.ledger.reserve_indexing_enqueue('reply-1', 'inbox')

        with self.assertRaises(ValueError):
            self.ledger.mark_indexed('reply-1', 'inbox')

        self.assertFalse(
            self.ledger.reserve_indexing_enqueue('missing', 'sent')
        )
        self.assertFalse(self.ledger.mark_indexed('missing', 'sent'))

        with self.assertRaises(KeyError):
            self.ledger.ensure_mailbox_indexing('missing')
