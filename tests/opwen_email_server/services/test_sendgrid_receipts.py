from datetime import datetime
from datetime import timedelta
from datetime import timezone
import json
from unittest import TestCase

from opwen_email_server.services.sendgrid_receipts import ACCEPTED
from opwen_email_server.services.sendgrid_receipts import ACQUIRED
from opwen_email_server.services.sendgrid_receipts import BUSY
from opwen_email_server.services.sendgrid_receipts import RETRYABLE
from opwen_email_server.services.sendgrid_receipts import SendgridWebhookReceiptLedger
from opwen_email_server.services.sendgrid_receipts import webhook_request_fingerprint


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

    def iter(self):
        return iter(list(self._records))

    def delete_if_match(self, resource_id, etag):
        result = self._records.get(resource_id)
        if result is None:
            return False

        _, version = result
        if str(version) != etag:
            return False

        del self._records[resource_id]
        return True


class WebhookRequestFingerprintTests(TestCase):

    def setUp(self):
        self.headers = {
            'X-Twilio-Email-Event-Webhook-Timestamp': '1790000000',
            'X-Twilio-Email-Event-Webhook-Signature': 'signature-one',
        }
        self.body = b'raw multipart request'

    def test_same_signed_request_has_same_fingerprint(self):
        first = webhook_request_fingerprint(self.headers, self.body)
        second = webhook_request_fingerprint(dict(self.headers), self.body)

        self.assertEqual(first, second)

    def test_different_timestamp_has_different_fingerprint(self):
        first = webhook_request_fingerprint(self.headers, self.body)
        headers = dict(self.headers)
        headers['X-Twilio-Email-Event-Webhook-Timestamp'] = '1790000001'

        self.assertNotEqual(
            first,
            webhook_request_fingerprint(headers, self.body),
        )

    def test_different_signature_has_different_fingerprint(self):
        first = webhook_request_fingerprint(self.headers, self.body)
        headers = dict(self.headers)
        headers['X-Twilio-Email-Event-Webhook-Signature'] = 'signature-two'

        self.assertNotEqual(
            first,
            webhook_request_fingerprint(headers, self.body),
        )

    def test_different_body_has_different_fingerprint(self):
        first = webhook_request_fingerprint(self.headers, self.body)

        self.assertNotEqual(
            first,
            webhook_request_fingerprint(self.headers, self.body + b'!'),
        )


class SendgridWebhookReceiptLedgerTests(TestCase):

    def setUp(self):
        self.now = datetime(2026, 11, 12, 5, 0, tzinfo=timezone.utc)
        self.storage = InMemoryConditionalStorage()
        self.ledger = SendgridWebhookReceiptLedger(
            storage=self.storage,
            lease_seconds=300,
            now=lambda: self.now,
        )

    def add_receipt(self, receipt_id, state, timestamp=None):
        record = {
            'schema_version': 1,
            'receipt_id': receipt_id,
            'state': state,
            'created_at': self.now.isoformat(),
            'updated_at': (timestamp or self.now).isoformat(),
            'accepted_at': (
                timestamp.isoformat()
                if state == ACCEPTED and timestamp is not None
                else None
            ),
            'lease_owner': None,
            'lease_token': None,
            'lease_expires_at': None,
        }
        self.storage.create_if_absent(
            receipt_id,
            self.ledger._encode(record),
        )

    def test_first_request_acquires_lease(self):
        status, token = self.ledger.claim('receipt-1', 'request-1')

        self.assertEqual(status, ACQUIRED)
        self.assertTrue(token)
        self.assertEqual(
            self.ledger.get('receipt-1')['state'],
            'PROCESSING',
        )

    def test_active_duplicate_is_busy(self):
        status, token = self.ledger.claim('receipt-1', 'request-1')
        duplicate_status, duplicate_token = self.ledger.claim(
            'receipt-1',
            'request-2',
        )

        self.assertEqual(status, ACQUIRED)
        self.assertEqual(duplicate_status, BUSY)
        self.assertIsNone(duplicate_token)
        self.assertEqual(
            self.ledger.get('receipt-1')['lease_token'],
            token,
        )

    def test_accepted_duplicate_is_acknowledged(self):
        status, token = self.ledger.claim('receipt-1', 'request-1')
        self.assertEqual(status, ACQUIRED)
        self.assertTrue(self.ledger.mark_accepted('receipt-1', token))

        duplicate_status, duplicate_token = self.ledger.claim(
            'receipt-1',
            'request-2',
        )

        self.assertEqual(duplicate_status, ACCEPTED)
        self.assertIsNone(duplicate_token)

    def test_expired_lease_can_be_reclaimed(self):
        first_status, first_token = self.ledger.claim(
            'receipt-1',
            'request-1',
        )
        self.now += timedelta(seconds=301)

        second_status, second_token = self.ledger.claim(
            'receipt-1',
            'request-2',
        )

        self.assertEqual(first_status, ACQUIRED)
        self.assertEqual(second_status, ACQUIRED)
        self.assertNotEqual(first_token, second_token)
        self.assertEqual(
            self.ledger.get('receipt-1')['lease_owner'],
            'request-2',
        )

    def test_only_one_worker_can_reclaim_an_expired_lease(self):
        _, old_token = self.ledger.claim('receipt-1', 'request-1')
        self.now += timedelta(seconds=301)

        original_replace = self.storage.replace_if_match

        def competing_replace(resource_id, content, etag):
            current_content, current_etag = self.storage.read_with_etag(resource_id)
            competing_record = json.loads(current_content.decode('utf-8'))
            competing_record.update({
                'lease_owner': 'request-competitor',
                'lease_token': 'competitor-token',
                'lease_expires_at': (
                    self.now + timedelta(seconds=300)
                ).isoformat(),
                'updated_at': self.now.isoformat(),
            })

            self.assertTrue(
                original_replace(
                    resource_id,
                    self.ledger._encode(competing_record),
                    current_etag,
                )
            )

            return original_replace(resource_id, content, etag)

        self.storage.replace_if_match = competing_replace

        status, token = self.ledger.claim('receipt-1', 'request-2')

        self.assertEqual(status, BUSY)
        self.assertIsNone(token)
        self.assertNotEqual(old_token, 'competitor-token')
        self.assertEqual(
            self.ledger.get('receipt-1')['lease_owner'],
            'request-competitor',
        )
        self.assertEqual(
            self.ledger.get('receipt-1')['lease_token'],
            'competitor-token',
        )

    def test_released_receipt_can_be_reclaimed(self):
        status, token = self.ledger.claim('receipt-1', 'request-1')
        self.assertEqual(status, ACQUIRED)
        self.assertTrue(self.ledger.release('receipt-1', token))
        self.assertEqual(
            self.ledger.get('receipt-1')['state'],
            RETRYABLE,
        )

        retry_status, retry_token = self.ledger.claim(
            'receipt-1',
            'request-2',
        )

        self.assertEqual(retry_status, ACQUIRED)
        self.assertTrue(retry_token)

    def test_old_lease_cannot_accept_after_reclaim(self):
        _, old_token = self.ledger.claim('receipt-1', 'request-1')
        self.now += timedelta(seconds=301)
        _, new_token = self.ledger.claim('receipt-1', 'request-2')

        self.assertFalse(
            self.ledger.mark_accepted('receipt-1', old_token),
        )
        self.assertTrue(
            self.ledger.mark_accepted('receipt-1', new_token),
        )

    def test_release_does_not_change_accepted_receipt(self):
        _, token = self.ledger.claim('receipt-1', 'request-1')
        self.assertTrue(self.ledger.mark_accepted('receipt-1', token))

        self.assertFalse(self.ledger.release('receipt-1', token))
        self.assertEqual(
            self.ledger.get('receipt-1')['state'],
            'ACCEPTED',
        )

    def test_cleanup_deletes_old_accepted_and_retryable_receipts(self):
        old = self.now - timedelta(days=7, seconds=1)
        self.add_receipt('old-accepted', ACCEPTED, old)
        self.add_receipt('old-retryable', RETRYABLE, old)

        result = self.ledger.cleanup()

        self.assertEqual(result, {
            'scanned': 2,
            'deleted': 2,
            'skipped': 0,
            'failed': 0,
        })
        self.assertIsNone(self.ledger.get('old-accepted'))
        self.assertIsNone(self.ledger.get('old-retryable'))

    def test_cleanup_preserves_recent_receipts_and_deletes_boundary_receipt(self):
        boundary = self.now - timedelta(days=7)
        recent = self.now - timedelta(days=7) + timedelta(seconds=1)
        self.add_receipt('boundary', ACCEPTED, boundary)
        self.add_receipt('recent', RETRYABLE, recent)

        result = self.ledger.cleanup()

        self.assertEqual(result, {
            'scanned': 2,
            'deleted': 1,
            'skipped': 1,
            'failed': 0,
        })
        self.assertIsNone(self.ledger.get('boundary'))
        self.assertIsNotNone(self.ledger.get('recent'))

    def test_cleanup_preserves_processing_receipts_even_when_old(self):
        old = self.now - timedelta(days=30)
        self.add_receipt('processing', 'PROCESSING', old)

        result = self.ledger.cleanup()

        self.assertEqual(result, {
            'scanned': 1,
            'deleted': 0,
            'skipped': 1,
            'failed': 0,
        })
        self.assertEqual(self.ledger.get('processing')['state'], 'PROCESSING')

    def test_cleanup_preserves_receipt_when_etag_changes_before_delete(self):
        old = self.now - timedelta(days=8)
        self.add_receipt('changed', ACCEPTED, old)
        original_delete = self.storage.delete_if_match

        def change_before_delete(receipt_id, etag):
            content, version = self.storage._records[receipt_id]
            self.storage._records[receipt_id] = (content, version + 1)
            return original_delete(receipt_id, etag)

        self.storage.delete_if_match = change_before_delete

        result = self.ledger.cleanup()

        self.assertEqual(result, {
            'scanned': 1,
            'deleted': 0,
            'skipped': 1,
            'failed': 0,
        })
        self.assertIsNotNone(self.ledger.get('changed'))

    def test_cleanup_preserves_unknown_or_invalid_records(self):
        old = (self.now - timedelta(days=30)).isoformat()

        records = {
            'unknown-state': {
                'schema_version': 1,
                'receipt_id': 'unknown-state',
                'state': 'UNRECOGNIZED',
                'updated_at': old,
            },
            'unsupported-schema': {
                'schema_version': 2,
                'receipt_id': 'unsupported-schema',
                'state': ACCEPTED,
                'accepted_at': old,
            },
            'mismatched-id': {
                'schema_version': 1,
                'receipt_id': 'some-other-id',
                'state': ACCEPTED,
                'accepted_at': old,
            },
            'missing-timestamp': {
                'schema_version': 1,
                'receipt_id': 'missing-timestamp',
                'state': ACCEPTED,
            },
            'invalid-timestamp': {
                'schema_version': 1,
                'receipt_id': 'invalid-timestamp',
                'state': ACCEPTED,
                'accepted_at': 'not-a-date',
            },
        }

        for receipt_id, record in records.items():
            self.storage.create_if_absent(
                receipt_id,
                json.dumps(record).encode('utf-8'),
            )

        result = self.ledger.cleanup()

        self.assertEqual(result['scanned'], len(records))
        self.assertEqual(result['deleted'], 0)
        self.assertEqual(result['skipped'], len(records))
        self.assertEqual(result['failed'], 0)

        for receipt_id in records:
            self.assertIsNotNone(self.storage.read_with_etag(receipt_id))

    def test_cleanup_preserves_malformed_json(self):
        self.storage.create_if_absent('malformed', b'{not-json')

        result = self.ledger.cleanup()

        self.assertEqual(result['scanned'], 1)
        self.assertEqual(result['deleted'], 0)
        self.assertEqual(result['failed'], 1)
        self.assertIsNotNone(self.storage.read_with_etag('malformed'))

    def test_cleanup_continues_after_individual_storage_failure(self):
        old = self.now - timedelta(days=8)
        self.add_receipt('broken-read', ACCEPTED, old)
        self.add_receipt('eligible', ACCEPTED, old)
        original_read = self.storage.read_with_etag

        def fail_one_read(receipt_id):
            if receipt_id == 'broken-read':
                raise RuntimeError(
                    'Sensitive detail: api_key=secret-test-value',
                )
            return original_read(receipt_id)

        self.storage.read_with_etag = fail_one_read

        with self.assertLogs(
            'opwen_email_server.services.sendgrid_receipts',
            level='ERROR',
        ) as captured:
            result = self.ledger.cleanup()

        log_output = '\\n'.join(captured.output)
        self.assertNotIn('secret-test-value', log_output)
        self.assertNotIn('Sensitive detail', log_output)
        self.assertNotIn('broken-read', log_output)
        self.assertIn('exception_type=RuntimeError', log_output)

        self.assertEqual(result, {
            'scanned': 2,
            'deleted': 1,
            'skipped': 0,
            'failed': 1,
        })
        self.assertIsNotNone(self.storage._records.get('broken-read'))
        self.assertIsNone(self.storage._records.get('eligible'))

    def test_cleanup_reports_scan_failure(self):
        def fail_scan():
            raise RuntimeError('simulated listing failure')

        self.storage.iter = fail_scan

        result = self.ledger.cleanup()

        self.assertEqual(result, {
            'scanned': 0,
            'deleted': 0,
            'skipped': 0,
            'failed': 1,
        })

    def test_cleanup_rejects_non_positive_retention(self):
        with self.assertRaises(ValueError):
            self.ledger.cleanup(retention_seconds=0)

    def test_rejects_non_positive_lease_duration(self):
        with self.assertRaises(ValueError):
            SendgridWebhookReceiptLedger(
                storage=self.storage,
                lease_seconds=0,
            )
