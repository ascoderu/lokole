import base64
import binascii
import time

from cryptography.exceptions import InvalidSignature
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_der_public_key


SIGNATURE_HEADER = 'X-Twilio-Email-Event-Webhook-Signature'
TIMESTAMP_HEADER = 'X-Twilio-Email-Event-Webhook-Timestamp'
MAX_TIMESTAMP_AGE_SECONDS = 300


class SendgridWebhookVerifier:
    """Verify SendGrid Inbound Parse webhook signatures."""

    def __init__(self, public_key: str) -> None:
        self._public_key = public_key

    def verify(self, headers, raw_body: bytes) -> bool:
        if not self._public_key or not isinstance(raw_body, bytes):
            return False

        try:
            signature = headers.get(SIGNATURE_HEADER)
            timestamp = headers.get(TIMESTAMP_HEADER)

            if not signature or not isinstance(timestamp, str):
                return False

            if (
                not timestamp.isascii()
                or not timestamp.isdigit()
                or len(timestamp) > 12
            ):
                return False

            timestamp_seconds = int(timestamp)
            if abs(int(time.time()) - timestamp_seconds) > MAX_TIMESTAMP_AGE_SECONDS:
                return False

            public_key_der = base64.b64decode(
                self._public_key,
                validate=True,
            )
            signature_der = base64.b64decode(
                signature,
                validate=True,
            )
            public_key = load_der_public_key(public_key_der)

            if (
                not isinstance(public_key, ec.EllipticCurvePublicKey)
                or not isinstance(public_key.curve, ec.SECP256R1)
            ):
                return False

            signed_payload = timestamp.encode('utf-8') + raw_body

            public_key.verify(
                signature_der,
                signed_payload,
                ec.ECDSA(hashes.SHA256()),
            )
        except (
            AttributeError,
            InvalidSignature,
            UnsupportedAlgorithm,
            ValueError,
            TypeError,
            binascii.Error,
        ):
            return False

        return True
