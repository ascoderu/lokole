from datetime import datetime
from unittest import TestCase
from unittest.mock import Mock

from opwen_email_server.mailers.ai import AI_ADDRESS
from opwen_email_server.mailers.ai import AIEmailFormatter


class AIEmailFormatterTest(TestCase):

    def setUp(self):
        self.provider = Mock()
        self.provider.research.return_value = {
            'answer': 'This is the research answer.',
            'sources': [
                {
                    'title': 'Example source',
                    'url': 'https://example.com',
                },
            ],
        }
        self.pdf_generator = Mock()
        self.pdf_generator.generate.return_value = b'%PDF-test-content'
        self.now = Mock(return_value=datetime(2026, 11, 5, 19, 30))
        self.formatter = AIEmailFormatter(
            provider=self.provider,
            pdf_generator=self.pdf_generator,
            now=self.now,
        )

    def test_formats_email_and_attaches_pdf(self):
        email = {
            'from': 'user@example.com',
            'to': [AI_ADDRESS],
            'subject': 'Research question',
            'body': 'Please explain this topic.',
            'attachments': [],
        }

        result = self.formatter(email)

        self.provider.research.assert_called_once_with(
            'Subject: Research question\n\nPlease explain this topic.'
        )
        self.pdf_generator.generate.assert_called_once_with(
            title='Research question',
            answer='This is the research answer.',
            sources=self.provider.research.return_value['sources'],
        )
        self.assertEqual(result['from'], AI_ADDRESS)
        self.assertEqual(result['to'], ['user@example.com'])
        self.assertEqual(result['subject'], 'Lokole AI: Research question')
        self.assertEqual(result['sent_at'], '2026-11-05 19:30')
        self.assertEqual(
            result['attachments'],
            [{
                'filename': 'Research_question.pdf',
                'content': b'%PDF-test-content',
            }],
        )

    def test_warns_when_incoming_attachments_are_not_processed(self):
        email = {
            'from': 'user@example.com',
            'subject': 'Research question',
            'body': 'Please investigate.',
            'attachments': [{
                'filename': 'notes.txt',
                'content': b'Original attachment',
            }],
        }

        result = self.formatter(email)

        self.provider.research.assert_called_once_with(
            'Subject: Research question\n\nPlease investigate.'
        )
        self.assertIn(
            'Lokole AI did not process them.',
            result['body'],
        )
        self.assertIn(
            'Only the subject and message body were used',
            result['body'],
        )
        self.assertEqual(
            result['attachments'],
            [{
                'filename': 'Research_question.pdf',
                'content': b'%PDF-test-content',
            }],
        )

    def test_uses_body_when_subject_is_empty(self):
        email = {
            'from': 'user@example.com',
            'subject': '',
            'body': 'Explain renewable energy.',
        }
        self.formatter(email)
        self.provider.research.assert_called_once_with(
            'Explain renewable energy.'
        )

    def test_uses_subject_when_body_is_empty(self):
        email = {
            'from': 'user@example.com',
            'subject': 'Explain renewable energy',
            'body': '',
        }
        self.formatter(email)
        self.provider.research.assert_called_once_with(
            'Explain renewable energy'
        )

    def test_uses_default_title_without_subject(self):
        email = {
            'from': 'user@example.com',
            'subject': '',
            'body': 'Explain renewable energy.',
        }
        self.formatter(email)
        self.pdf_generator.generate.assert_called_once_with(
            title='Lokole AI research answer',
            answer='This is the research answer.',
            sources=self.provider.research.return_value['sources'],
        )

    def test_sanitizes_attachment_filename(self):
        email = {
            'from': 'user@example.com',
            'subject': 'How does solar power work? / Part 1',
            'body': 'Explain.',
        }
        result = self.formatter(email)
        self.assertEqual(
            result['attachments'][0]['filename'],
            'How_does_solar_power_work_Part_1.pdf',
        )

    def test_rejects_empty_question(self):
        email = {
            'from': 'user@example.com',
            'subject': '  ',
            'body': '  ',
        }
        with self.assertRaises(ValueError):
            self.formatter(email)
        self.provider.research.assert_not_called()
        self.pdf_generator.generate.assert_not_called()

    def test_provider_error_propagates(self):
        self.provider.research.side_effect = RuntimeError(
            'Research service unavailable'
        )
        email = {
            'from': 'user@example.com',
            'subject': 'Research',
            'body': 'Please investigate.',
        }
        with self.assertRaisesRegex(
            RuntimeError,
            'Research service unavailable',
        ):
            self.formatter(email)
        self.pdf_generator.generate.assert_not_called()
