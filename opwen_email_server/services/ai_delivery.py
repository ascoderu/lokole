import json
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
SENDING = 'SENDING'
RETRY_WAIT = 'RETRY_WAIT'
ACCEPTED = 'ACCEPTED'
DELIVERED = 'DELIVERED'
BOUNCED = 'BOUNCED'
DROPPED = 'DROPPED'
REJECTED = 'REJECTED'
UNKNOWN = 'UNKNOWN'
FAILED = 'FAILED'

RETRYABLE = 'RETRYABLE'

_TERMINAL_STATES = {
    ACCEPTED,
    DELIVERED,
    BOUNCED,
    DROPPED,
    REJECTED,
    UNKNOWN,
    FAILED,
}

_OUTCOMES = {
    ACCEPTED,
    RETRYABLE,
    REJECTED,
    UNKNOWN,
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class AIDeliveryLedger:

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

    def get(self, result_ref: str) -> Optional[dict]:
        result = self._storage.read_with_etag(result_ref)
        if result is None:
            return None

        content, _ = result
        return json.loads(content.decode('utf-8'))

    def ensure_delivery(self, result_ref: str) -> dict:
        if not result_ref:
            raise ValueError('result_ref must not be empty')

        now = self._now().isoformat()
        record = {
            'schema_version': 1,
            'result_ref': result_ref,
            'state': PENDING,
            'created_at': now,
            'updated_at': now,
            'attempts': 0,
            'next_attempt_at': None,
            'lease_owner': None,
            'lease_token': None,
            'lease_expires_at': None,
            'attempt_history': [],
            'provider_status_code': None,
            'error': None,
            'last_recovery_enqueued_at': None,
        }

        if self._storage.create_if_absent(
            result_ref,
            self._encode(record),
        ):
            return record

        existing = self.get(result_ref)
        if existing is None:
            raise RuntimeError(
                'AI delivery record disappeared after creation conflict'
            )

        return existing

    def ensure_mailbox_indexing(
        self,
        result_ref: str,
        max_conflicts: int = 5,
    ) -> Optional[dict]:
        """Initialize independent Sent and Received indexing progress."""
        if not result_ref:
            raise ValueError('result_ref must not be empty')
        if max_conflicts <= 0:
            raise ValueError('max_conflicts must be positive')

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(result_ref)
            if result is None:
                raise KeyError('AI delivery record does not exist')

            content, etag = result
            record = json.loads(content.decode('utf-8'))
            indexing = record.setdefault('mailbox_indexing', {})
            changed = False

            for folder in ('sent', 'received'):
                if folder not in indexing:
                    indexing[folder] = {
                        'state': 'PENDING',
                        'attempts': 0,
                        'last_enqueued_at': None,
                        'indexed_at': None,
                    }
                    changed = True

            if not changed:
                return record

            if self._storage.replace_if_match(
                result_ref,
                self._encode(record),
                etag,
            ):
                return record

        return None

    def reserve_indexing_enqueue(
        self,
        result_ref: str,
        folder: str,
        cooldown_seconds: int = 300,
        max_conflicts: int = 5,
    ) -> bool:
        """Reserve one folder's indexing task without changing delivery state."""
        if folder not in ('sent', 'received'):
            raise ValueError('folder must be sent or received')
        if cooldown_seconds <= 0:
            raise ValueError('cooldown_seconds must be positive')
        if max_conflicts <= 0:
            raise ValueError('max_conflicts must be positive')

        cooldown = timedelta(seconds=cooldown_seconds)

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(result_ref)
            if result is None:
                return False

            content, etag = result
            record = json.loads(content.decode('utf-8'))

            if record.get('state') not in (ACCEPTED, DELIVERED):
                return False

            indexing = record.get('mailbox_indexing', {}).get(folder)

            if not indexing or indexing.get('state') != 'PENDING':
                return False

            now = self._now()
            last_enqueued = indexing.get('last_enqueued_at')
            if last_enqueued:
                last_enqueued_at = datetime.fromisoformat(last_enqueued)
                if now - last_enqueued_at < cooldown:
                    return False

            indexing['last_enqueued_at'] = now.isoformat()
            indexing['attempts'] = indexing.get('attempts', 0) + 1

            if self._storage.replace_if_match(
                result_ref,
                self._encode(record),
                etag,
            ):
                return True

        return False

    def mark_indexed(
        self,
        result_ref: str,
        folder: str,
        max_conflicts: int = 5,
    ) -> bool:
        """Mark a folder indexed only after its mailbox action succeeds."""
        if folder not in ('sent', 'received'):
            raise ValueError('folder must be sent or received')
        if max_conflicts <= 0:
            raise ValueError('max_conflicts must be positive')

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(result_ref)
            if result is None:
                return False

            content, etag = result
            record = json.loads(content.decode('utf-8'))
            indexing = record.get('mailbox_indexing', {}).get(folder)

            if not indexing:
                return False

            if indexing.get('state') == 'INDEXED':
                return True

            indexing['state'] = 'INDEXED'
            indexing['indexed_at'] = self._now().isoformat()

            if self._storage.replace_if_match(
                result_ref,
                self._encode(record),
                etag,
            ):
                return True

        return False

    def reserve_recovery_enqueue(
        self,
        result_ref: str,
        cooldown_seconds: int = 300,
        max_conflicts: int = 5,
    ) -> bool:
        if cooldown_seconds <= 0:
            raise ValueError('cooldown_seconds must be positive')
        if max_conflicts <= 0:
            raise ValueError('max_conflicts must be positive')

        cooldown = timedelta(seconds=cooldown_seconds)

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(result_ref)
            if result is None:
                return False

            content, etag = result
            record = json.loads(content.decode('utf-8'))
            now = self._now()
            state = record.get('state')

            if state == PENDING:
                updated_at = datetime.fromisoformat(record['updated_at'])
                if now - updated_at < cooldown:
                    return False

            elif state == RETRY_WAIT:
                retry_at = record.get('next_attempt_at')
                if not retry_at:
                    return False
                if datetime.fromisoformat(retry_at) > now:
                    return False

            else:
                return False

            last_enqueued = record.get('last_recovery_enqueued_at')
            if last_enqueued:
                last_enqueued_at = datetime.fromisoformat(last_enqueued)
                if now - last_enqueued_at < cooldown:
                    return False

            record['last_recovery_enqueued_at'] = now.isoformat()

            if self._storage.replace_if_match(
                result_ref,
                self._encode(record),
                etag,
            ):
                return True

        return False

    def expire_stale_lease(
        self,
        result_ref: str,
        max_conflicts: int = 5,
    ) -> bool:
        if max_conflicts <= 0:
            raise ValueError('max_conflicts must be positive')

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(result_ref)
            if result is None:
                return False

            content, etag = result
            record = json.loads(content.decode('utf-8'))

            if record.get('state') != SENDING:
                return False

            expires_at = record.get('lease_expires_at')
            if not expires_at:
                return False

            now = self._now()
            if datetime.fromisoformat(expires_at) > now:
                return False

            # A provider may have accepted the request before the worker
            # disappeared. Preserve the attempt and never resend it.
            error = 'Delivery lease expired; provider outcome is unknown'
            record.update({
                'state': UNKNOWN,
                'updated_at': now.isoformat(),
                'lease_owner': None,
                'lease_token': None,
                'lease_expires_at': None,
                'error': error,
            })

            history = record.get('attempt_history', [])
            if history and history[-1]['outcome'] == SENDING:
                history[-1].update({
                    'outcome': UNKNOWN,
                    'finished_at': now.isoformat(),
                    'error': error,
                })

            if self._storage.replace_if_match(
                result_ref,
                self._encode(record),
                etag,
            ):
                return True

        return False

    def acquire_lease(
        self,
        result_ref: str,
        owner: str,
        max_conflicts: int = 5,
    ) -> Optional[dict]:
        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(result_ref)
            if result is None:
                raise KeyError('AI delivery record does not exist')

            content, etag = result
            record = json.loads(content.decode('utf-8'))
            now = self._now()
            state = record['state']

            if state in _TERMINAL_STATES:
                return None

            if state == SENDING:
                expires = datetime.fromisoformat(
                    record['lease_expires_at']
                )
                if expires > now:
                    return None

                # The provider may have accepted the request before the
                # worker disappeared. Never resend automatically.
                self.expire_stale_lease(
                    result_ref,
                    max_conflicts=max_conflicts,
                )
                return None

            if state == RETRY_WAIT:
                retry_at = record.get('next_attempt_at')
                if retry_at and datetime.fromisoformat(retry_at) > now:
                    return None

            if record['attempts'] >= self._max_attempts:
                record.update({
                    'state': FAILED,
                    'updated_at': now.isoformat(),
                    'next_attempt_at': None,
                    'error': (
                        record.get('error')
                        or 'Maximum delivery attempts exceeded'
                    ),
                })
                if self._storage.replace_if_match(
                    result_ref,
                    self._encode(record),
                    etag,
                ):
                    return None
                continue

            token = str(uuid4())
            attempt_number = record['attempts'] + 1
            record['attempts'] = attempt_number
            record['attempt_history'].append({
                'attempt': attempt_number,
                'attempt_id': token,
                'started_at': now.isoformat(),
                'finished_at': None,
                'outcome': SENDING,
                'status_code': None,
                'retry_after_seconds': None,
                'error': None,
            })
            record.update({
                'state': SENDING,
                'updated_at': now.isoformat(),
                'next_attempt_at': None,
                'lease_owner': owner,
                'lease_token': token,
                'lease_expires_at': (
                    now + self._lease_duration
                ).isoformat(),
                'provider_status_code': None,
                'error': None,
            })

            if self._storage.replace_if_match(
                result_ref,
                self._encode(record),
                etag,
            ):
                return record

        return None

    def apply_provider_event(
        self,
        result_ref: str,
        attempt_id: str,
        event: str,
        event_timestamp,
        sg_message_id: str,
        event_id: Optional[str] = None,
        reason: Optional[str] = None,
        max_conflicts: int = 5,
    ) -> bool:
        """Reconcile a verified SendGrid event with its exact delivery attempt."""
        event_states = {
            'delivered': DELIVERED,
            'bounce': BOUNCED,
            'dropped': DROPPED,
        }

        if not result_ref or not isinstance(result_ref, str):
            raise ValueError('result_ref must be a non-empty string')
        if not attempt_id or not isinstance(attempt_id, str) or len(attempt_id) > 128:
            raise ValueError('attempt_id must be a non-empty string of at most 128 characters')
        if event not in event_states:
            return False
        if event_timestamp is None:
            raise ValueError('event_timestamp is required')
        if not isinstance(sg_message_id, str) or len(sg_message_id) > 512:
            raise ValueError('sg_message_id must be a string of at most 512 characters')
        if event_id is not None and (
            not isinstance(event_id, str) or not event_id or len(event_id) > 256
        ):
            raise ValueError('event_id must be a non-empty string of at most 256 characters')
        if reason is not None and not isinstance(reason, str):
            raise ValueError('reason must be a string')
        if max_conflicts <= 0:
            raise ValueError('max_conflicts must be positive')

        provider_state = event_states[event]
        event_key = event_id or '{}:{}:{}'.format(
            event,
            event_timestamp,
            sg_message_id,
        )

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(result_ref)
            if result is None:
                return False

            content, etag = result
            record = json.loads(content.decode('utf-8'))
            history = record.get('attempt_history', [])

            attempt = next(
                (
                    item for item in history
                    if item.get('attempt_id') == attempt_id
                ),
                None,
            )
            if attempt is None:
                return False

            provider_events = attempt.setdefault('provider_events', [])
            if any(item.get('event_key') == event_key for item in provider_events):
                return False

            current_attempt = bool(history) and history[-1] is attempt
            previous_outcome = attempt.get('outcome')

            # A verified provider event can resolve an accepted, uncertain,
            # or still-running attempt. It must not revive a rejected or
            # retryable attempt.
            eligible_outcomes = {
                SENDING,
                ACCEPTED,
                UNKNOWN,
                DELIVERED,
                BOUNCED,
                DROPPED,
                RETRYABLE,
            }
            if previous_outcome not in eligible_outcomes:
                return False
            if previous_outcome == RETRYABLE and current_attempt:
                return False

            now = self._now()
            provider_events.append({
                'event_key': event_key,
                'event_id': event_id,
                'event': event,
                'timestamp': event_timestamp,
                'sg_message_id': sg_message_id,
            })
            # Keep the record bounded while retaining recent deduplication keys.
            del provider_events[:-100]

            # A bounce/drop is stronger evidence than a delayed delivered
            # notification. Between bounce and drop, retain the first failure.
            existing_failure = previous_outcome in {BOUNCED, DROPPED}
            if existing_failure and provider_state == DELIVERED:
                if self._storage.replace_if_match(
                    result_ref,
                    self._encode(record),
                    etag,
                ):
                    return False
                continue

            if existing_failure and provider_state in {BOUNCED, DROPPED}:
                if self._storage.replace_if_match(
                    result_ref,
                    self._encode(record),
                    etag,
                ):
                    return False
                continue

            attempt.update({
                'outcome': provider_state,
                'provider_status': provider_state,
                'provider_event_at': event_timestamp,
                'sg_message_id': sg_message_id,
                'provider_reason': reason[:2000] if reason else None,
            })

            if current_attempt:
                record.update({
                    'state': provider_state,
                    'updated_at': now.isoformat(),
                    'next_attempt_at': None,
                    'lease_owner': None,
                    'lease_token': None,
                    'lease_expires_at': None,
                    'error': reason[:2000] if reason else None,
                })

            if self._storage.replace_if_match(
                result_ref,
                self._encode(record),
                etag,
            ):
                return True

        return False

    def complete_attempt(
        self,
        result_ref: str,
        lease_token: str,
        outcome: str,
        status_code: Optional[int] = None,
        retry_after_seconds: Optional[int] = None,
        error: Optional[str] = None,
        max_delay_seconds: int = 3600,
        max_conflicts: int = 5,
    ) -> Optional[dict]:
        if outcome not in _OUTCOMES:
            raise ValueError('Unsupported AI delivery outcome')

        if max_delay_seconds <= 0:
            raise ValueError('max_delay_seconds must be positive')

        if retry_after_seconds is not None and retry_after_seconds < 0:
            raise ValueError('retry_after_seconds must not be negative')

        for _ in range(max_conflicts):
            result = self._storage.read_with_etag(result_ref)
            if result is None:
                raise KeyError('AI delivery record does not exist')

            content, etag = result
            record = json.loads(content.decode('utf-8'))

            now = self._now()
            lease_expires_at = record.get('lease_expires_at')
            if (
                record['state'] != SENDING
                or record['lease_token'] != lease_token
                or not lease_expires_at
                or datetime.fromisoformat(lease_expires_at) <= now
            ):
                return None

            history = record['attempt_history']
            if not history or history[-1]['outcome'] != SENDING:
                raise RuntimeError(
                    'AI delivery attempt history is inconsistent'
                )

            attempt = history[-1]
            attempt.update({
                'outcome': outcome,
                'finished_at': now.isoformat(),
                'status_code': status_code,
                'retry_after_seconds': retry_after_seconds,
                'error': error[:2000] if error else None,
            })

            state = outcome
            next_attempt_at = None

            if outcome == RETRYABLE:
                if record['attempts'] >= self._max_attempts:
                    state = FAILED
                else:
                    if retry_after_seconds is None:
                        delay = min(30, max_delay_seconds)
                    else:
                        delay = max(retry_after_seconds, 1)
                    next_attempt_at = (
                        now + timedelta(seconds=delay)
                    ).isoformat()
                    state = RETRY_WAIT

            record.update({
                'state': state,
                'updated_at': now.isoformat(),
                'next_attempt_at': next_attempt_at,
                'lease_owner': None,
                'lease_token': None,
                'lease_expires_at': None,
                'provider_status_code': status_code,
                'error': error[:2000] if error else None,
            })

            if self._storage.replace_if_match(
                result_ref,
                self._encode(record),
                etag,
            ):
                return record

        return None
