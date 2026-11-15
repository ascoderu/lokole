from itertools import count
from mimetypes import guess_type
from time import sleep
from typing import Callable

from cached_property import cached_property
from python_http_client import BadRequestsError
from requests import delete as http_delete
from requests import get as http_get
from requests import patch as http_patch
from requests import post as http_post
from requests.exceptions import HTTPError
from sendgrid import SendGridAPIClient
from sendgrid.helpers.mail import Attachment
from sendgrid.helpers.mail import Content
from sendgrid.helpers.mail import Email
from sendgrid.helpers.mail import Mail
from sendgrid.helpers.mail import MailSettings
from sendgrid.helpers.mail import Personalization
from sendgrid.helpers.mail import SandBoxMode

from opwen_email_server.constants.sendgrid import INBOX_URL
from opwen_email_server.constants.sendgrid import MAILBOX_CREATE_URL
from opwen_email_server.constants.sendgrid import MAILBOX_DETAIL_URL
from opwen_email_server.utils.log import LogMixin
from opwen_email_server.utils.serialization import to_base64


class SendSendgridEmail(LogMixin):

    def __init__(self, key: str, sandbox: bool = False) -> None:
        self._key = key
        self._sandbox = sandbox

    @cached_property
    def _client(self) -> Callable[[Mail], int]:
        if not self._key:

            def send_email_fake(email: Mail) -> int:
                self.log_warning('No SendGrid key configured; email delivery skipped')
                return 202

            return send_email_fake

        client = SendGridAPIClient(api_key=self._key)

        def send_email(email: Mail) -> int:
            if self._sandbox:
                self.log_warning('SendGrid sandbox mode enabled; email not delivered')
                email.mail_settings = MailSettings()
                email.mail_settings.sandbox_mode = SandBoxMode()
                email.mail_settings.sandbox_mode.enable = True

            response = client.send(email.get())
            return response.status_code

        return send_email

    def __call__(self, email: dict) -> bool:
        email_id = email.get('_uid', '')
        email = self._create_email(email, email_id)
        return self._send_email(email, email_id)

    def _send_email(self, email: Mail, email_id: str) -> bool:
        self.log_debug('about to send email')
        try:
            status = self._client(email)
        except BadRequestsError as ex:
            status = ex.status_code
            self.log_safe_exception(ex, 'SendSendgridEmail')
        except Exception as ex:
            status = getattr(ex, 'code', -1)
            self.log_safe_exception(ex, 'SendSendgridEmail')
        else:
            self.log_info('email sent successfully')

        return status in (200, 201, 202)

    def _create_email(self, email: dict, email_id: str) -> Mail:
        self.log_debug('converting email to sendgrid format')
        mail = Mail()
        personalization = Personalization()

        for i, to in enumerate(email.get('to', [])):
            personalization.add_to(Email(to))
            self.log_debug('added to recipient list: to=%d', i)

        for i, cc in enumerate(email.get('cc', [])):
            personalization.add_cc(Email(cc))
            self.log_debug('added to recipient list: cc=%d', i)

        for i, bcc in enumerate(email.get('bcc', [])):
            personalization.add_bcc(Email(bcc))
            self.log_debug('added to recipient list: bcc=%d', i)

        mail.add_personalization(personalization)
        self.log_debug('added recipients')

        mail.subject = email.get('subject', '(no subject)')
        self.log_debug('added subject')

        mail.add_content(Content('text/html', email.get('body', '(no content)')))
        self.log_debug('added content')

        # at some point SendGrid had the ability to send from subdomains of a verified
        # domain, so verifying {domain} let us send from {client}.{domain}
        # ...this feature went away so the following is a work-around which
        # changes the from address to the verified root domain but using reply-to
        # so that the email still gets routed back to the original client
        # ...this is a pretty ugly hack and the real fix is to change the logic of
        # how we sign up users on clients to use the new format {user}-{client}@{domain}
        from_email = email.get('from')
        if from_email:
            user, client_domain = from_email.split('@')
            client_domain_parts = client_domain.split('.')
            if len(client_domain_parts) == 3:
                client = client_domain_parts[0]
                domain = '.'.join(client_domain_parts[1:])
                mail.from_email = Email('{}-{}@{}'.format(user, client, domain))
                mail.reply_to = Email(from_email)
            else:
                mail.from_email = Email(from_email)
            self.log_debug('added sender address')

        for i, attachment in enumerate(email.get('attachments', [])):
            mail.add_attachment(self._create_attachment(attachment))
            self.log_debug('added attachment: index=%d', i)

        self.log_debug('converted email to sendgrid format')
        return mail

    @classmethod
    def _create_attachment(cls, attachment: dict) -> Attachment:
        filename = attachment.get('filename', '')
        content = attachment.get('content', b'')

        return Attachment(
            disposition='attachment',
            file_name=filename,
            content_id=filename,
            file_type=guess_type(filename)[0],
            file_content=to_base64(content),
        )


class _SendgridManagement(LogMixin):

    def __init__(self, key: str) -> None:
        self._key = key

    def __call__(self, client_id: str, domain: str) -> None:
        if not self._key:
            self.log_warning('No SendGrid key configured; mailbox setup skipped')
            return

        self._run(client_id, domain)

    def _run(self, client_id: str, domain: str) -> None:
        raise NotImplementedError  # pragma: no cover


class DeleteSendgridMailbox(_SendgridManagement):

    def _run(self, client_id: str, domain: str) -> None:
        response = http_delete(
            url=MAILBOX_DETAIL_URL.format(domain),
            headers={
                'Authorization': f'Bearer {self._key}',
            },
        )

        if not response.ok and response.status_code != 404:
            response.raise_for_status()

        self.log_info('SendGrid mailbox deleted')


class SetupSendgridMailbox(_SendgridManagement):

    def __init__(
        self,
        key: str,
        max_retries: int,
        retry_interval_seconds: float,
        security_policy_id: str = '',
    ):
        super().__init__(key)
        self._max_retries = max_retries
        self._retry_interval_seconds = retry_interval_seconds
        self._security_policy_id = security_policy_id

    def _update_mailbox(self, domain, client_id, existing_config):
        payload = {
            'hostname': domain,
            'url': INBOX_URL.format(client_id),
            'spam_check': existing_config.get('spam_check', True),
            'send_raw': existing_config.get('send_raw', True),
        }
        if self._security_policy_id:
            payload['security_policy'] = self._security_policy_id

        response = http_patch(
            url=MAILBOX_DETAIL_URL.format(domain),
            json=payload,
            headers={'Authorization': f'Bearer {self._key}'},
        )
        if not response.ok:
            self.log_warning(
                'SendGrid webhook update failed: HTTP %s; response: %s',
                response.status_code,
                response.text[:1000],
            )
            response.raise_for_status()

        self.log_info('SendGrid mailbox updated')

    def _run(self, client_id: str, domain: str) -> None:
        for retry in count():
            get_response = http_get(
                url=MAILBOX_DETAIL_URL.format(domain),
                headers={'Authorization': f'Bearer {self._key}'},
            )

            if get_response.ok:
                existing_config = get_response.json()
                expected_url = INBOX_URL.format(client_id)
                current_url = existing_config.get('url', '')
                current_policy = existing_config.get('security_policy', '')

                url_mismatch = current_url != expected_url
                policy_mismatch = (
                    bool(self._security_policy_id)
                    and current_policy != self._security_policy_id
                )

                if url_mismatch or policy_mismatch:
                    if url_mismatch:
                        self.log_info('Updating stale SendGrid webhook configuration')
                    if policy_mismatch:
                        self.log_info('Updating SendGrid security policy')

                    try:
                        self._update_mailbox(
                            domain,
                            client_id,
                            existing_config,
                        )
                    except HTTPError as ex:
                        status = (
                            ex.response.status_code
                            if ex.response is not None
                            else None
                        )
                        if status != 429 and (
                            status is None or status < 500
                        ):
                            raise
                        if retry >= self._max_retries:
                            self.log_warning(
                                'Too many attempts to update SendGrid mailbox',
                            )
                            raise
                        sleep(self._retry_interval_seconds)
                        continue
                else:
                    self.log_debug(
                        'SendGrid mailbox already has the correct configuration',
                    )
                break

            if get_response.status_code != 404:
                get_response.raise_for_status()

            create_response = http_post(
                url=MAILBOX_CREATE_URL,
                json={
                    'hostname': domain,
                    'url': INBOX_URL.format(client_id),
                    'spam_check': True,
                    'send_raw': True,
                },
                headers={'Authorization': f'Bearer {self._key}'},
            )

            if create_response.ok:
                self.log_info('SendGrid mailbox set up')
                if self._security_policy_id:
                    try:
                        self._update_mailbox(
                            domain,
                            client_id,
                            {
                                'spam_check': True,
                                'send_raw': True,
                            },
                        )
                    except HTTPError as ex:
                        status = (
                            ex.response.status_code
                            if ex.response is not None
                            else None
                        )
                        if status != 429 and (
                            status is None or status < 500
                        ):
                            raise
                        if retry >= self._max_retries:
                            self.log_warning(
                                'Too many attempts to attach SendGrid security policy',
                            )
                            raise
                        sleep(self._retry_interval_seconds)
                        continue
                break

            if retry > self._max_retries:
                self.log_warning(
                    'Too many attempts to set up SendGrid mailbox',
                )
                create_response.raise_for_status()

            sleep(self._retry_interval_seconds)
