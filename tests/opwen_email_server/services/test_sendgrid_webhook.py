import base64
from unittest import TestCase
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.hazmat.primitives.serialization import PublicFormat

from opwen_email_server.services.sendgrid_webhook import MAX_TIMESTAMP_AGE_SECONDS
from opwen_email_server.services.sendgrid_webhook import SIGNATURE_HEADER
from opwen_email_server.services.sendgrid_webhook import TIMESTAMP_HEADER
from opwen_email_server.services.sendgrid_webhook import SendgridWebhookVerifier


class SendgridWebhookVerifierTests(TestCase):

    def setUp(self):
        self.now = 1730000000
        self.clock = patch(
            'opwen_email_server.services.sendgrid_webhook.time.time',
            return_value=self.now,
        )
        self.clock.start()
        self.addCleanup(self.clock.stop)

        self.private_key = ec.generate_private_key(ec.SECP256R1())
        public_key_der = self.private_key.public_key().public_bytes(
            Encoding.DER,
            PublicFormat.SubjectPublicKeyInfo,
        )
        self.public_key = base64.b64encode(public_key_der).decode('ascii')
        self.verifier = SendgridWebhookVerifier(self.public_key)
        self.timestamp = '1730000000'
        self.raw_body = b'--boundary\r\nContent-Disposition: form-data\r\n\r\nemail'
        self.headers = self.signed_headers(self.timestamp)

    def signed_headers(self, timestamp):
        signed_payload = timestamp.encode('utf-8') + self.raw_body
        signature = self.private_key.sign(
            signed_payload,
            ec.ECDSA(hashes.SHA256()),
        )
        return {
            SIGNATURE_HEADER: base64.b64encode(signature).decode('ascii'),
            TIMESTAMP_HEADER: timestamp,
        }

    def test_accepts_valid_signature(self):
        self.assertTrue(self.verifier.verify(self.headers, self.raw_body))

    def test_accepts_timestamp_at_both_freshness_boundaries(self):
        for timestamp in (
            str(self.now - MAX_TIMESTAMP_AGE_SECONDS),
            str(self.now + MAX_TIMESTAMP_AGE_SECONDS),
        ):
            with self.subTest(timestamp=timestamp):
                self.assertTrue(
                    self.verifier.verify(
                        self.signed_headers(timestamp),
                        self.raw_body,
                    )
                )

    def test_rejects_stale_timestamp(self):
        timestamp = str(self.now - MAX_TIMESTAMP_AGE_SECONDS - 1)
        self.assertFalse(
            self.verifier.verify(
                self.signed_headers(timestamp),
                self.raw_body,
            )
        )

    def test_rejects_future_timestamp(self):
        timestamp = str(self.now + MAX_TIMESTAMP_AGE_SECONDS + 1)
        self.assertFalse(
            self.verifier.verify(
                self.signed_headers(timestamp),
                self.raw_body,
            )
        )

    def test_rejects_malformed_timestamps(self):
        timestamps = (
            '',
            '-1730000000',
            '1730000000.0',
            ' 1730000000',
            '1730000000 ',
            '١٧٣٠٠٠٠٠٠٠',
            '9' * 13,
        )
        for timestamp in timestamps:
            with self.subTest(timestamp=timestamp):
                headers = self.signed_headers(timestamp)
                self.assertFalse(self.verifier.verify(headers, self.raw_body))

    def test_rejects_modified_body(self):
        self.assertFalse(
            self.verifier.verify(self.headers, self.raw_body + b'changed')
        )

    def test_rejects_modified_timestamp(self):
        headers = dict(self.headers)
        headers[TIMESTAMP_HEADER] = '1730000001'

        self.assertFalse(self.verifier.verify(headers, self.raw_body))

    def test_rejects_missing_signature(self):
        headers = dict(self.headers)
        del headers[SIGNATURE_HEADER]

        self.assertFalse(self.verifier.verify(headers, self.raw_body))

    def test_rejects_missing_timestamp(self):
        headers = dict(self.headers)
        del headers[TIMESTAMP_HEADER]

        self.assertFalse(self.verifier.verify(headers, self.raw_body))

    def test_rejects_invalid_signature_encoding(self):
        headers = dict(self.headers)
        headers[SIGNATURE_HEADER] = 'not-base64!'

        self.assertFalse(self.verifier.verify(headers, self.raw_body))

    def test_rejects_invalid_public_key(self):
        verifier = SendgridWebhookVerifier('not-base64!')

        self.assertFalse(verifier.verify(self.headers, self.raw_body))

    def test_rejects_empty_public_key(self):
        verifier = SendgridWebhookVerifier('')

        self.assertFalse(verifier.verify(self.headers, self.raw_body))

    def test_rejects_non_bytes_body(self):
        self.assertFalse(self.verifier.verify(self.headers, 'email'))

    def test_rejects_signature_from_another_key(self):
        another_key = ec.generate_private_key(ec.SECP256R1())
        another_signature = another_key.sign(
            self.timestamp.encode('utf-8') + self.raw_body,
            ec.ECDSA(hashes.SHA256()),
        )
        headers = dict(self.headers)
        headers[SIGNATURE_HEADER] = base64.b64encode(
            another_signature
        ).decode('ascii')

        self.assertFalse(self.verifier.verify(headers, self.raw_body))
