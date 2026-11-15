import re
from datetime import datetime
from datetime import timezone
from typing import Callable
from typing import Optional

from opwen_email_server.services.ai_provider import OpenAIResearchProvider
from opwen_email_server.utils.pdf_generator import PDFGenerator

AI_ADDRESS = 'ai@bot.lokole.ca'


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class AIEmailFormatter:

    def __init__(
        self,
        provider: Optional[OpenAIResearchProvider] = None,
        pdf_generator: Optional[PDFGenerator] = None,
        now: Callable[[], datetime] = _utcnow,
    ):
        self._provider = provider or OpenAIResearchProvider()
        self._pdf_generator = pdf_generator or PDFGenerator()
        self._now = now

    @staticmethod
    def _get_filename(title: str) -> str:
        filename = re.sub(r'[^A-Za-z0-9._-]+', '_', title)
        filename = filename.strip('._')[:80]
        return (filename or 'Lokole_AI_answer') + '.pdf'

    def __call__(self, email: dict) -> dict:
        original_sender = email['from']
        original_subject = email.get('subject', '').strip()
        original_body = email.get('body', '').strip()
        had_attachments = bool(email.get('attachments'))

        if original_subject and original_body:
            question = 'Subject: {}\n\n{}'.format(
                original_subject,
                original_body,
            )
        else:
            question = original_body or original_subject

        if not question:
            raise ValueError('Research question cannot be empty.')

        title = original_subject or 'Lokole AI research answer'

        research = self._provider.research(question)

        pdf_content = self._pdf_generator.generate(
            title=title,
            answer=research['answer'],
            sources=research.get('sources', []),
        )

        email['to'] = [original_sender]
        email['from'] = AI_ADDRESS
        email['sent_at'] = self._now().strftime('%Y-%m-%d %H:%M')
        email['subject'] = 'Lokole AI: {}'.format(title)
        email['body'] = (
            'Your research answer is attached as a PDF document.'
        )

        if had_attachments:
            email['body'] += (
                '\n\nNote: Your original email included attachments. '
                'Lokole AI did not process them. Only the subject and '
                'message body were used for this research.'
            )
        email['attachments'] = [{
            'filename': self._get_filename(title),
            'content': pdf_content,
        }]

        return email
