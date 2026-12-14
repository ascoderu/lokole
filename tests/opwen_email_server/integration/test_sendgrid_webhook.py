import base64
import time
import unittest
from pathlib import Path
from unittest.mock import Mock
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.hazmat.primitives.serialization import PublicFormat
from flask import Flask
from flask import request

from opwen_email_server import config
from opwen_email_server.integration.wsgi import _configure_flask


class InMemoryReceiptStorage:

    def __init__(self):
        self.records = {}

    def create_if_absent(self, resource_id, content):
        if resource_id in self.records:
            return False
        self.records[resource_id] = (content, 1)
        return True

    def read_with_etag(self, resource_id):
        record = self.records.get(resource_id)
        if record is None:
            return None
        content, version = record
        return content, str(version)

    def replace_if_match(self, resource_id, content, etag):
        record = self.records.get(resource_id)
        if record is None or str(record[1]) != etag:
            return False
        self.records[resource_id] = (content, record[1] + 1)
        return True


class SendgridWebhookHttpTests(unittest.TestCase):

    def setUp(self):
        self.receipt_storage = InMemoryReceiptStorage()
        self.private_key = ec.generate_private_key(ec.SECP256R1())

        public_key_der = self.private_key.public_key().public_bytes(
            Encoding.DER,
            PublicFormat.SubjectPublicKeyInfo,
        )
        self.public_key = base64.b64encode(public_key_der).decode('ascii')

        self.config_required = patch.object(
            config,
            'SENDGRID_INBOUND_SIGNATURE_REQUIRED',
            True,
        )
        self.config_key = patch.object(
            config,
            'SENDGRID_INBOUND_PUBLIC_KEY',
            self.public_key,
        )
        self.app_insights = patch(
            'opwen_email_server.integration.wsgi.AppInsights',
        )

        self.config_required.start()
        self.config_key.start()
        self.app_insights.start()
        self.receipt_factory = patch(
            'opwen_email_server.integration.azure.get_sendgrid_receipt_storage',
            return_value=self.receipt_storage,
        )
        self.receipt_factory.start()
        self.addCleanup(self.receipt_factory.stop)
        self.addCleanup(self.config_required.stop)
        self.addCleanup(self.config_key.stop)
        self.addCleanup(self.app_insights.stop)

        self.app = Flask(__name__)

        self.service_calls = []
        self.service_status = 200

        @self.app.route('/api/email/sendgrid/service', methods=['POST'])
        def service_email():
            self.service_calls.append(request.form.get('email', ''))
            return request.form.get('email', ''), self.service_status

        @self.app.route('/other', methods=['POST'])
        def other_route():
            return 'unaffected', 200

        _configure_flask(self.app)
        self.client = self.app.test_client()

        self.timestamp = str(int(time.time()))
        self.boundary = 'LokoleWebhookTestBoundary'
        self.body = ('--{boundary}\r\n'
                     'Content-Disposition: form-data; name="email"\r\n'
                     '\r\n'
                     'From: sender@example.org\r\n'
                     'Subject: Lokole webhook test\r\n'
                     '\r\n'
                     'Test message\r\n'
                     '--{boundary}--\r\n').format(boundary=self.boundary).encode('utf-8')

    def signed_headers(self, body=None, timestamp=None):
        body = self.body if body is None else body
        timestamp = self.timestamp if timestamp is None else timestamp
        signature = self.private_key.sign(
            timestamp.encode('utf-8') + body,
            ec.ECDSA(hashes.SHA256()),
        )

        return {
            'Content-Type': ('multipart/form-data; boundary={}'.format(self.boundary)),
            'X-Twilio-Email-Event-Webhook-Signature': base64.b64encode(signature).decode('ascii'),
            'X-Twilio-Email-Event-Webhook-Timestamp': timestamp,
        }

    def post_service(self, headers):
        return self.client.post(
            '/api/email/sendgrid/service',
            data=self.body,
            headers=headers,
        )

    def client_with_security_settings(self, required, public_key):
        with patch.object(
                config,
                'SENDGRID_INBOUND_SIGNATURE_REQUIRED',
                required,
        ), patch.object(
                config,
                'SENDGRID_INBOUND_PUBLIC_KEY',
                public_key,
        ), patch(
                'opwen_email_server.integration.azure.get_sendgrid_receipt_storage',
                return_value=self.receipt_storage,
        ):
            app = Flask(__name__)

            @app.route('/api/email/sendgrid/service', methods=['POST'])
            def service_email():
                return request.form.get('email', ''), 200

            _configure_flask(app)

        return app.test_client()

    def test_signature_not_required_allows_unsigned_request(self):
        client = self.client_with_security_settings(False, '')

        response = client.post(
            '/api/email/sendgrid/service',
            data=self.body,
            headers={
                'Content-Type': ('multipart/form-data; boundary={}'.format(self.boundary)),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Test message', response.data)

    def test_missing_public_key_fails_closed(self):
        client = self.client_with_security_settings(True, '')

        response = client.post(
            '/api/email/sendgrid/service',
            data=self.body,
            headers={
                'Content-Type': ('multipart/form-data; boundary={}'.format(self.boundary)),
            },
        )

        self.assertEqual(response.status_code, 401)

    def test_valid_signature_allows_multipart_parsing(self):
        response = self.post_service(self.signed_headers())

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Test message', response.data)

    def test_missing_signature_is_rejected(self):
        headers = {
            'Content-Type': ('multipart/form-data; boundary={}'.format(self.boundary)),
            'X-Twilio-Email-Event-Webhook-Timestamp': self.timestamp,
        }

        response = self.post_service(headers)

        self.assertEqual(response.status_code, 401)

    def test_invalid_signature_is_rejected(self):
        headers = self.signed_headers()
        headers['X-Twilio-Email-Event-Webhook-Signature'] = (base64.b64encode(b'invalid').decode('ascii'))

        response = self.post_service(headers)

        self.assertEqual(response.status_code, 401)

    def test_modified_body_is_rejected(self):
        headers = self.signed_headers()
        modified_body = self.body + b'\r\n'

        response = self.client.post(
            '/api/email/sendgrid/service',
            data=modified_body,
            headers=headers,
        )

        self.assertEqual(response.status_code, 401)

    def test_exact_signed_request_replay_is_not_processed_twice(self):
        headers = self.signed_headers()

        first = self.post_service(headers)
        second = self.post_service(headers)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(self.service_calls), 1)

    def test_new_timestamp_and_signature_are_a_new_request(self):
        first = self.post_service(self.signed_headers())
        next_timestamp = str(int(self.timestamp) + 1)
        second = self.post_service(self.signed_headers(timestamp=next_timestamp))

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(self.service_calls), 2)

    def test_failed_request_can_be_retried_and_then_replay_is_suppressed(self):
        headers = self.signed_headers()
        self.service_status = 500

        failed = self.post_service(headers)

        self.assertEqual(failed.status_code, 500)
        self.assertEqual(len(self.service_calls), 1)

        self.service_status = 200
        retried = self.post_service(headers)
        replayed = self.post_service(headers)

        self.assertEqual(retried.status_code, 200)
        self.assertEqual(replayed.status_code, 200)
        self.assertEqual(len(self.service_calls), 2)

    def test_receipt_storage_claim_failure_fails_closed_without_logging_sensitive_data(self):
        secret = 'secret-test-value'
        self.receipt_storage.create_if_absent = Mock(
            side_effect=RuntimeError(
                'Sensitive detail: api_key=' + secret,
            ),
        )
        headers = self.signed_headers()

        with self.assertLogs(
            'opwen_email_server.integration.wsgi',
            level='ERROR',
        ) as captured:
            response = self.post_service(headers)

        log_output = '\\n'.join(captured.output)
        self.assertNotIn(secret, log_output)
        self.assertNotIn('Sensitive detail', log_output)
        self.assertNotIn(self.body.decode('utf-8'), log_output)
        self.assertNotIn(headers['X-Twilio-Email-Event-Webhook-Signature'], log_output)
        self.assertIn('exception_type=RuntimeError', log_output)

        self.assertEqual(response.status_code, 503)
        self.assertIn(b'Webhook receipt storage unavailable', response.data)
        self.assertEqual(len(self.service_calls), 0)

    def test_mark_accepted_storage_failure_returns_503_without_logging_sensitive_data(self):
        secret = 'secret-test-value'
        self.receipt_storage.replace_if_match = Mock(
            side_effect=RuntimeError(
                'Sensitive detail: api_key=' + secret,
            ),
        )
        headers = self.signed_headers()

        with self.assertLogs(
            'opwen_email_server.integration.wsgi',
            level='ERROR',
        ) as captured:
            response = self.post_service(headers)

        log_output = '\\n'.join(captured.output)
        self.assertNotIn(secret, log_output)
        self.assertNotIn('Sensitive detail', log_output)
        self.assertNotIn(self.body.decode('utf-8'), log_output)
        self.assertNotIn(headers['X-Twilio-Email-Event-Webhook-Signature'], log_output)
        self.assertIn('exception_type=RuntimeError', log_output)

        self.assertEqual(response.status_code, 503)
        self.assertIn(b'Webhook receipt storage unavailable', response.data)
        self.assertEqual(len(self.service_calls), 1)

    def test_release_storage_failure_returns_503_without_logging_sensitive_data(self):
        self.service_status = 500
        secret = 'secret-test-value'
        self.receipt_storage.replace_if_match = Mock(
            side_effect=RuntimeError(
                'Sensitive detail: api_key=' + secret,
            ),
        )
        headers = self.signed_headers()

        with self.assertLogs(
            'opwen_email_server.integration.wsgi',
            level='ERROR',
        ) as captured:
            response = self.post_service(headers)

        log_output = '\\n'.join(captured.output)
        self.assertNotIn(secret, log_output)
        self.assertNotIn('Sensitive detail', log_output)
        self.assertNotIn(self.body.decode('utf-8'), log_output)
        self.assertNotIn(headers['X-Twilio-Email-Event-Webhook-Signature'], log_output)
        self.assertIn('exception_type=RuntimeError', log_output)

        self.assertEqual(response.status_code, 503)
        self.assertIn(b'Webhook receipt storage unavailable', response.data)
        self.assertEqual(len(self.service_calls), 1)

    def test_other_route_is_unaffected(self):
        response = self.client.post('/other')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b'unaffected')


class SendgridWebhookConnexionTests(unittest.TestCase):

    def setUp(self):
        self.receipt_storage = InMemoryReceiptStorage()
        self.private_key = ec.generate_private_key(ec.SECP256R1())

        public_key_der = self.private_key.public_key().public_bytes(
            Encoding.DER,
            PublicFormat.SubjectPublicKeyInfo,
        )
        self.public_key = base64.b64encode(public_key_der).decode('ascii')

        self.timestamp = str(int(time.time()))
        self.boundary = 'LokoleConnexionTestBoundary'
        self.body = ('--{boundary}\r\n'
                     'Content-Disposition: form-data; name="email"\r\n'
                     '\r\n'
                     'From: sender@example.org\r\n'
                     'Subject: Lokole Connexion test\r\n'
                     '\r\n'
                     'Test message\r\n'
                     '--{boundary}--\r\n').format(boundary=self.boundary).encode('utf-8')

    def signed_headers(self, timestamp=None):
        timestamp = self.timestamp if timestamp is None else timestamp
        signature = self.private_key.sign(
            timestamp.encode('utf-8') + self.body,
            ec.ECDSA(hashes.SHA256()),
        )

        return {
            'Content-Type': ('multipart/form-data; boundary={}'.format(self.boundary)),
            'X-Twilio-Email-Event-Webhook-Signature': base64.b64encode(signature).decode('ascii'),
            'X-Twilio-Email-Event-Webhook-Timestamp': timestamp,
        }

    def build_connexion_client(self, handler):
        from opwen_email_server import integration
        from opwen_email_server.integration import connexion
        from opwen_email_server.integration.wsgi import build_app

        with patch.object(
                config,
                'SENDGRID_INBOUND_SIGNATURE_REQUIRED',
                True,
        ), patch.object(
                config,
                'SENDGRID_INBOUND_PUBLIC_KEY',
                self.public_key,
        ), patch(
                'opwen_email_server.integration.wsgi.AppInsights',
        ), patch(
                'opwen_email_server.integration.azure.get_sendgrid_receipt_storage',
                return_value=self.receipt_storage,
        ), patch.object(
                connexion,
                'receive_service_email',
                handler,
        ):
            app = build_app([
                str(Path(integration.__file__).parent.parent / 'swagger' / 'email-receive.yaml'),
            ])

        return app.app.test_client()

    def test_valid_signature_reaches_real_connexion_route(self):
        handler = Mock(return_value=('received', 200))
        client = self.build_connexion_client(handler)

        response = client.post(
            '/api/email/sendgrid/service',
            data=self.body,
            headers=self.signed_headers(),
        )

        self.assertEqual(response.status_code, 200)
        handler.assert_called_once()
        self.assertIn('Test message', handler.call_args.kwargs['email'])

    def test_exact_signed_request_replay_does_not_call_connexion_handler_twice(self):
        handler = Mock(return_value=('received', 200))
        client = self.build_connexion_client(handler)
        headers = self.signed_headers()

        first = client.post(
            '/api/email/sendgrid/service',
            data=self.body,
            headers=headers,
        )
        second = client.post(
            '/api/email/sendgrid/service',
            data=self.body,
            headers=headers,
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        handler.assert_called_once()

    def test_new_signed_timestamp_reaches_connexion_handler(self):
        handler = Mock(return_value=('received', 200))
        client = self.build_connexion_client(handler)

        first = client.post(
            '/api/email/sendgrid/service',
            data=self.body,
            headers=self.signed_headers(),
        )
        next_timestamp = str(int(self.timestamp) + 1)
        second = client.post(
            '/api/email/sendgrid/service',
            data=self.body,
            headers=self.signed_headers(timestamp=next_timestamp),
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(handler.call_count, 2)

    def test_invalid_signature_is_rejected_before_connexion_handler(self):
        handler = Mock(return_value=('received', 200))
        client = self.build_connexion_client(handler)
        headers = self.signed_headers()
        headers['X-Twilio-Email-Event-Webhook-Signature'] = (base64.b64encode(b'invalid').decode('ascii'))

        response = client.post(
            '/api/email/sendgrid/service',
            data=self.body,
            headers=headers,
        )

        self.assertEqual(response.status_code, 401)
        handler.assert_not_called()


    def test_valid_signed_request_reaches_receive_action_and_replay_is_suppressed(self):
        from hashlib import sha256

        from opwen_email_server.actions import ReceiveInboundEmail
        from opwen_email_server.services.auth import NoAuth

        raw_records = {}
        queued_resource_ids = []

        raw_storage = Mock()
        raw_storage.store_text.side_effect = (
            lambda resource_id, email: raw_records.__setitem__(
                resource_id, email,
            )
        )

        receive_action = ReceiveInboundEmail(
            auth=NoAuth(),
            raw_email_storage=raw_storage,
            next_task=queued_resource_ids.append,
        )
        client = self.build_connexion_client(receive_action)
        headers = self.signed_headers()

        first = client.post(
            '/api/email/sendgrid/service',
            data=self.body,
            headers=headers,
        )
        second = client.post(
            '/api/email/sendgrid/service',
            data=self.body,
            headers=headers,
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(raw_records), 1)
        self.assertEqual(raw_storage.store_text.call_count, 1)
        self.assertEqual(len(queued_resource_ids), 1)

        resource_id, stored_email = next(iter(raw_records.items()))
        expected_resource_id = sha256(
            stored_email.encode('utf-8')
        ).hexdigest()

        self.assertEqual(resource_id, expected_resource_id)
        self.assertEqual(queued_resource_ids, [resource_id])
        self.assertIn('Test message', stored_email)


class SendgridEventWebhookHttpTests(unittest.TestCase):

    def setUp(self):
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        public_key_der = self.private_key.public_key().public_bytes(
            Encoding.DER,
            PublicFormat.SubjectPublicKeyInfo,
        )
        self.public_key = base64.b64encode(public_key_der).decode('ascii')
        self.timestamp = str(int(time.time()))

    def build_client(self, required=True, public_key=None):
        with patch.object(
                config,
                'SENDGRID_EVENT_SIGNATURE_REQUIRED',
                required,
        ), patch.object(
                config,
                'SENDGRID_EVENT_PUBLIC_KEY',
                self.public_key if public_key is None else public_key,
        ), patch(
                'opwen_email_server.integration.wsgi.AppInsights',
        ):
            app = Flask(__name__)
            _configure_flask(app)

        return app.test_client()

    def event_payload(self):
        return [{
            'event': 'delivered',
            'timestamp': 1793940000,
            'sg_message_id': 'sendgrid-message-123',
            'sg_event_id': 'sendgrid-event-456',
            'lokole_ai_result_ref': 'ai-result-123',
            'lokole_ai_attempt_id': 'attempt-456',
        }]

    def signed_headers(self, body):
        signature = self.private_key.sign(
            self.timestamp.encode('utf-8') + body,
            ec.ECDSA(hashes.SHA256()),
        )
        return {
            'Content-Type': 'application/json',
            'X-Twilio-Email-Event-Webhook-Signature': base64.b64encode(signature).decode('ascii'),
            'X-Twilio-Email-Event-Webhook-Timestamp': self.timestamp,
        }

    def post_signed(self, client, body):
        return client.post(
            '/api/email/sendgrid/events',
            data=body,
            headers=self.signed_headers(body),
        )

    @patch('opwen_email_server.integration.azure.get_ai_delivery_storage')
    @patch('opwen_email_server.services.ai_delivery.AIDeliveryLedger')
    def test_valid_signed_event_reconciles_correlated_delivery(
        self,
        ledger_class,
        storage_factory,
    ):
        client = self.build_client()
        body = __import__('json').dumps(self.event_payload()).encode('utf-8')

        response = self.post_signed(client, body)

        self.assertEqual(response.status_code, 204)
        storage_factory.assert_called_once_with()
        ledger_class.assert_called_once_with(storage=storage_factory.return_value)
        ledger_class.return_value.apply_provider_event.assert_called_once_with(
            'ai-result-123',
            'attempt-456',
            'delivered',
            1793940000,
            'sendgrid-message-123',
            'sendgrid-event-456',
            None,
        )

    @patch('opwen_email_server.integration.azure.get_ai_delivery_storage')
    def test_invalid_signature_is_rejected_before_storage(self, storage_factory):
        client = self.build_client()
        body = __import__('json').dumps(self.event_payload()).encode('utf-8')
        headers = self.signed_headers(body)
        headers['X-Twilio-Email-Event-Webhook-Signature'] = (base64.b64encode(b'invalid').decode('ascii'))

        response = client.post(
            '/api/email/sendgrid/events',
            data=body,
            headers=headers,
        )

        self.assertEqual(response.status_code, 401)
        storage_factory.assert_not_called()

    @patch('opwen_email_server.integration.azure.get_ai_delivery_storage')
    def test_missing_public_key_fails_closed(self, storage_factory):
        client = self.build_client(required=True, public_key='')
        body = __import__('json').dumps(self.event_payload()).encode('utf-8')

        response = client.post(
            '/api/email/sendgrid/events',
            data=body,
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 401)
        storage_factory.assert_not_called()

    @patch('opwen_email_server.integration.azure.get_ai_delivery_storage')
    def test_malformed_json_returns_bad_request(self, storage_factory):
        client = self.build_client(required=False)

        response = client.post(
            '/api/email/sendgrid/events',
            data=b'[{"event":',
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        storage_factory.assert_not_called()

    @patch('opwen_email_server.integration.azure.get_ai_delivery_storage')
    def test_non_array_json_returns_bad_request(self, storage_factory):
        client = self.build_client(required=False)

        response = client.post(
            '/api/email/sendgrid/events',
            json={'event': 'delivered'},
        )

        self.assertEqual(response.status_code, 400)
        storage_factory.assert_not_called()

    @patch('opwen_email_server.integration.azure.get_ai_delivery_storage')
    def test_unrelated_events_do_not_initialize_delivery_storage(self, storage_factory):
        client = self.build_client(required=False)
        events = [
            {'event': 'open', 'sg_message_id': 'message-1'},
            {
                'event': 'processed',
                'lokole_ai_result_ref': 'ai-result-123',
                'lokole_ai_attempt_id': 'attempt-456',
            },
            'not-an-event-object',
        ]

        response = client.post(
            '/api/email/sendgrid/events',
            json=events,
        )

        self.assertEqual(response.status_code, 204)
        storage_factory.assert_not_called()

    @patch('opwen_email_server.integration.azure.get_ai_delivery_storage')
    def test_unsigned_event_allowed_when_signature_not_required(self, storage_factory):
        client = self.build_client(required=False)

        response = client.post(
            '/api/email/sendgrid/events',
            json=[{'event': 'open'}],
        )

        self.assertEqual(response.status_code, 204)
        storage_factory.assert_not_called()


if __name__ == '__main__':
    unittest.main()
