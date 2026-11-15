from cached_property import cached_property
from datetime import datetime
from sendgrid import SendGridAPIClient
from sendgrid.helpers.mail import CustomArg
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Optional

from python_http_client.exceptions import HTTPError
from python_http_client.exceptions import TooManyRequestsError

from opwen_email_server.services.ai_delivery import ACCEPTED
from opwen_email_server.services.ai_delivery import REJECTED
from opwen_email_server.services.ai_delivery import RETRYABLE
from opwen_email_server.services.ai_delivery import UNKNOWN
from opwen_email_server.services.sendgrid import SendSendgridEmail


class SendAIDeliveryEmail(SendSendgridEmail):
    """Send an AI reply and return an explicit delivery-attempt outcome."""

    REQUEST_TIMEOUT_SECONDS = 60

    def __init__(self, key: str):
        if not key:
            raise ValueError('SendGrid API key is required for AI delivery')
        super().__init__(key=key)
        self._sendgrid_client = SendGridAPIClient(api_key=key)
        self._sendgrid_client.client.timeout = self.REQUEST_TIMEOUT_SECONDS

    @cached_property
    def _client(self):
        def send_email(email):
            response = self._sendgrid_client.send(email.get())
            return response.status_code

        return send_email

    @staticmethod
    def _retry_after_seconds(headers) -> Optional[int]:
        if not headers:
            return None

        value = None
        for key, item in headers.items():
            if str(key).lower() == 'retry-after':
                value = str(item).strip()
                break

        if not value:
            return None

        try:
            return max(0, int(value))
        except ValueError:
            pass

        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            seconds = (
                retry_at - datetime.now(timezone.utc)
            ).total_seconds()
            return max(0, int(seconds))
        except (TypeError, ValueError, OverflowError):
            return None

    def __call__(
        self,
        email: dict,
        result_ref: Optional[str] = None,
        attempt_id: Optional[str] = None,
    ) -> dict:
        if bool(result_ref) != bool(attempt_id):
            raise ValueError(
                'Both result_ref and attempt_id are required for correlation'
            )

        email_id = email.get('_uid', '')
        mail = self._create_email(email, email_id)

        if result_ref and attempt_id:
            personalization = mail.personalizations[0]
            personalization.add_custom_arg(
                CustomArg('lokole_ai_result_ref', result_ref)
            )
            personalization.add_custom_arg(
                CustomArg('lokole_ai_attempt_id', attempt_id)
            )

        try:
            status = self._client(mail)
        except TooManyRequestsError as ex:
            return {
                'outcome': RETRYABLE,
                'status_code': ex.status_code,
                'retry_after_seconds': self._retry_after_seconds(ex.headers),
                'error': 'SendGrid rate limit exceeded',
            }
        except HTTPError as ex:
            status = getattr(ex, 'status_code', None)
            outcome = (
                REJECTED if status is not None and 400 <= status < 500
                else UNKNOWN
            )
            return {
                'outcome': outcome,
                'status_code': status,
                'retry_after_seconds': None,
                'error': 'SendGrid HTTP error {}'.format(status),
            }
        except Exception as ex:
            return {
                'outcome': UNKNOWN,
                'status_code': getattr(ex, 'code', None),
                'retry_after_seconds': None,
                'error': 'SendGrid transport error: {}'.format(
                    type(ex).__name__
                ),
            }

        if 200 <= status < 300:
            outcome = ACCEPTED
        elif 400 <= status < 500:
            outcome = REJECTED
        else:
            outcome = UNKNOWN

        return {
            'outcome': outcome,
            'status_code': status,
            'retry_after_seconds': None,
            'error': None if outcome == ACCEPTED else (
                'Unexpected SendGrid response {}'.format(status)
            ),
        }
