import hashlib
import json
import logging
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from typing import Callable
from typing import Optional
from typing import Tuple
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from opwen_email_server.services.storage import AzureConditionalBlobStorage

ACQUIRED = 'ACQUIRED'
ACCEPTED = 'ACCEPTED'
BUSY = 'BUSY'
RETRYABLE = 'RETRYABLE'


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def webhook_request_fingerprint(headers, raw_body: bytes) -> str:
    """Return a stable digest for one exact signed webhook request."""
    timestamp = headers.get('X-Twilio-Email-Event-Webhook-Timestamp', '')
    signature = headers.get('X-Twilio-Email-Event-Webhook-Signature', '')

    if not isinstance(timestamp, str) or not isinstance(signature, str):
        raise ValueError('Webhook signature headers must be strings')
    if not isinstance(raw_body, bytes):
        raise TypeError('raw_body must be bytes')

    digest = hashlib.sha256()
    digest.update(timestamp.encode('ascii'))
    digest.update(b'\n')
    digest.update(signature.encode('ascii'))
    digest.update(b'\n')
    digest.update(raw_body)
    return digest.hexdigest()


class SendgridWebhookReceiptLedger:
    """Atomically claim and record accepted SendGrid webhook requests."""

    def __init__(
        self,
        storage: 'AzureConditionalBlobStorage',
        lease_seconds: int = 300,
        now: Callable[[], datetime] = _utcnow,
    ):
        if lease_seconds <= 0:
            raise ValueError('lease_seconds must be positive')

        self._storage = storage
        self._lease_duration = timedelta(seconds=lease_seconds)
        self._now = now

    def cleanup(self, retention_seconds: int = 7 * 24 * 60 * 60) -> dict:
        """Delete old terminal receipts without racing concurrent updates."""
        if retention_seconds <= 0:
            raise ValueError('retention_seconds must be positive')

        logger = logging.getLogger(__name__)
        cutoff = self._now() - timedelta(seconds=retention_seconds)
        counts = {
            'scanned': 0,
            'deleted': 0,
            'skipped': 0,
            'failed': 0,
        }

        try:
            for receipt_id in self._storage.iter():
                counts['scanned'] += 1

                try:
                    result = self._storage.read_with_etag(receipt_id)
                    if result is None:
                        counts['skipped'] += 1
                        continue

                    content, etag = result
                    record = json.loads(content.decode('utf-8'))

                    if (not isinstance(record, dict) or record.get('schema_version') != 1
                            or record.get('receipt_id') != receipt_id):
                        counts['skipped'] += 1
                        logger.warning(
                            'Preserving malformed or unsupported webhook receipt',
                        )
                        continue

                    state = record.get('state')
                    if state == 'ACCEPTED':
                        timestamp = record.get('accepted_at')
                    elif state == RETRYABLE:
                        timestamp = record.get('updated_at')
                    else:
                        counts['skipped'] += 1
                        if state != 'PROCESSING':
                            logger.warning(
                                'Preserving webhook receipt with unknown state',
                            )
                        continue

                    if not isinstance(timestamp, str):
                        counts['skipped'] += 1
                        logger.warning(
                            'Preserving webhook receipt without a valid retention timestamp',
                        )
                        continue

                    try:
                        recorded_at = datetime.fromisoformat(timestamp)
                    except ValueError:
                        counts['skipped'] += 1
                        logger.warning(
                            'Preserving webhook receipt with an invalid retention timestamp',
                        )
                        continue

                    if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
                        counts['skipped'] += 1
                        logger.warning(
                            'Preserving webhook receipt with a timezone-naive timestamp',
                        )
                        continue

                    recorded_at = recorded_at.astimezone(timezone.utc)
                    if recorded_at > cutoff:
                        counts['skipped'] += 1
                        continue

                    if self._storage.delete_if_match(receipt_id, etag):
                        counts['deleted'] += 1
                    else:
                        counts['skipped'] += 1

                except Exception as ex:
                    counts['failed'] += 1
                    logger.error(
                        'Unable to clean up webhook receipt (exception_type=%s)',
                        type(ex).__name__,
                    )

        except Exception as ex:
            counts['failed'] += 1
            logger.error(
                'Unable to scan SendGrid webhook receipts (exception_type=%s)',
                type(ex).__name__,
            )
        return counts

    @staticmethod
    def _encode(record: dict) -> bytes:
        return json.dumps(
            record,
            separators=(',', ':'),
            sort_keys=True,
        ).encode('utf-8')

    def get(self, receipt_id: str) -> Optional[dict]:
        result = self._storage.read_with_etag(receipt_id)
        if result is None:
            return None

        content, _ = result
        return json.loads(content.decode('utf-8'))

    def claim(
        self,
        receipt_id: str,
        owner: str,
        max_conflicts: int = 5,
    ) -> Tuple[str, Optional[str]]:
        if not receipt_id or not owner:
            raise ValueError('receipt_id and owner must not be empty')

        for _ in range(max_conflicts):
            now = self._now()
            token = str(uuid4())
            record = {
                'schema_version': 1,
                'receipt_id': receipt_id,
                'state': 'PROCESSING',
                'created_at': now.isoformat(),
                'updated_at': now.isoformat(),
                'accepted_at': None,
                'lease_owner': owner,
                'lease_token': token,
                'lease_expires_at': (now + self._lease_duration).isoformat(),
            }

            if self._storage.create_if_absent(
                    receipt_id,
                    self._encode(record),
            ):
                return ACQUIRED, token

            result = self._storage.read_with_etag(receipt_id)
            if result is None:
                continue

            content, etag = result
            existing = json.loads(content.decode('utf-8'))
            state = existing.get('state')

            if state == 'ACCEPTED':
                return ACCEPTED, None

            if state == 'PROCESSING':
                expires_at = existing.get('lease_expires_at')
                if not expires_at:
                    return BUSY, None

                if datetime.fromisoformat(expires_at) > now:
                    return BUSY, None

            elif state != RETRYABLE:
                raise ValueError('Unknown webhook receipt state')

            if self._storage.replace_if_match(
                    receipt_id,
                    self._encode(record),
                    etag,
            ):
                return ACQUIRED, token

        return BUSY, None

    def mark_accepted(
        self,
        receipt_id: str,
        lease_token: str,
        max_conflicts: int = 5,
    ) -> bool:
        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(receipt_id)
            if result is None:
                return False

            content, etag = result
            record = json.loads(content.decode('utf-8'))

            if (record.get('state') != 'PROCESSING' or record.get('lease_token') != lease_token):
                return False

            now = self._now()
            record.update({
                'state': 'ACCEPTED',
                'updated_at': now.isoformat(),
                'accepted_at': now.isoformat(),
                'lease_owner': None,
                'lease_token': None,
                'lease_expires_at': None,
            })

            if self._storage.replace_if_match(
                    receipt_id,
                    self._encode(record),
                    etag,
            ):
                return True

        return False

    def release(
        self,
        receipt_id: str,
        lease_token: str,
        max_conflicts: int = 5,
    ) -> bool:
        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(receipt_id)
            if result is None:
                return False

            content, etag = result
            record = json.loads(content.decode('utf-8'))

            if (record.get('state') != 'PROCESSING' or record.get('lease_token') != lease_token):
                return False

            now = self._now()
            record.update({
                'state': RETRYABLE,
                'updated_at': now.isoformat(),
                'lease_owner': None,
                'lease_token': None,
                'lease_expires_at': None,
            })

            if self._storage.replace_if_match(
                    receipt_id,
                    self._encode(record),
                    etag,
            ):
                return True

        return False
