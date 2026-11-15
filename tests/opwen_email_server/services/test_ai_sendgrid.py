from unittest import TestCase
from unittest.mock import patch
from urllib.error import URLError

from python_http_client.exceptions import HTTPError
from python_http_client.exceptions import TooManyRequestsError

from opwen_email_server.services.ai_delivery import ACCEPTED
from opwen_email_server.services.ai_delivery import REJECTED
from opwen_email_server.services.ai_delivery import RETRYABLE
from opwen_email_server.services.ai_delivery import UNKNOWN
from opwen_email_server.services.ai_sendgrid import SendAIDeliveryEmail


class SendAIDeliveryEmailTests(TestCase):

    def setUp(self):
        self.sender = SendAIDeliveryEmail(key='test-key')
        self.email = {
            '_uid': 'ai-reply-test',
            'to': ['recipient@example.com'],
            'from': 'ai@bot.lokole.ca',
            'subject': 'AI reply',
            'body': 'Test response',
        }

    def send_with(self, result=None, exception=None):
        with patch.object(self.sender, '_client') as client:
            if exception is not None:
                client.side_effect = exception
            else:
                client.return_value = result
            return self.sender(self.email)

    def test_requires_api_key(self):
        with self.assertRaises(ValueError):
            SendAIDeliveryEmail(key='')

    def test_sendgrid_client_has_finite_request_timeout(self):
        self.assertEqual(
            self.sender._sendgrid_client.client.timeout,
            SendAIDeliveryEmail.REQUEST_TIMEOUT_SECONDS,
        )

    def test_correlation_values_are_added_as_sendgrid_custom_args(self):
        with patch.object(self.sender, '_client') as client:
            client.return_value = 202

            result = self.sender(
                self.email,
                result_ref='stored-ai-reply-123',
                attempt_id='attempt-456',
            )

        self.assertEqual(result['outcome'], ACCEPTED)
        client.assert_called_once()
        personalization = client.call_args.args[0].get()['personalizations'][0]
        self.assertEqual(
            personalization['custom_args'],
            {
                'lokole_ai_result_ref': 'stored-ai-reply-123',
                'lokole_ai_attempt_id': 'attempt-456',
            },
        )

    def test_correlation_values_must_be_supplied_together(self):
        with patch.object(self.sender, '_client') as client:
            with self.assertRaises(ValueError):
                self.sender(self.email, result_ref='stored-ai-reply-123')

        client.assert_not_called()

    def test_202_is_accepted(self):
        result = self.send_with(result=202)

        self.assertEqual(result['outcome'], ACCEPTED)
        self.assertEqual(result['status_code'], 202)
        self.assertIsNone(result['error'])

    def test_400_is_rejected(self):
        error = HTTPError(400, 'Bad Request', b'', {})
        result = self.send_with(exception=error)

        self.assertEqual(result['outcome'], REJECTED)
        self.assertEqual(result['status_code'], 400)

    def test_429_is_retryable_and_honors_retry_after(self):
        error = TooManyRequestsError(
            429,
            'Too Many Requests',
            b'',
            {'Retry-After': '47'},
        )
        result = self.send_with(exception=error)

        self.assertEqual(result['outcome'], RETRYABLE)
        self.assertEqual(result['status_code'], 429)
        self.assertEqual(result['retry_after_seconds'], 47)

    def test_429_without_retry_after_uses_ledger_default(self):
        error = TooManyRequestsError(
            429,
            'Too Many Requests',
            b'',
            {},
        )
        result = self.send_with(exception=error)

        self.assertEqual(result['outcome'], RETRYABLE)
        self.assertIsNone(result['retry_after_seconds'])

    def test_500_is_unknown(self):
        error = HTTPError(500, 'Server Error', b'', {})
        result = self.send_with(exception=error)

        self.assertEqual(result['outcome'], UNKNOWN)
        self.assertEqual(result['status_code'], 500)

    def test_network_error_is_unknown(self):
        result = self.send_with(exception=URLError('connection lost'))

        self.assertEqual(result['outcome'], UNKNOWN)
        self.assertIsNone(result['status_code'])
        self.assertIn('URLError', result['error'])

    def test_unexpected_non_success_status_is_unknown(self):
        result = self.send_with(result=302)

        self.assertEqual(result['outcome'], UNKNOWN)
        self.assertEqual(result['status_code'], 302)


if __name__ == '__main__':
    import unittest
    unittest.main()
