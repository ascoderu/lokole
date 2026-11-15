from datetime import datetime
from io import BytesIO
from unittest import TestCase

from pypdf import PdfReader

from opwen_email_server.utils.pdf_generator import PDFGenerator


class PDFGeneratorTests(TestCase):

    def setUp(self):
        self.generator = PDFGenerator(
            now=lambda: datetime(2026, 11, 5, 16, 30)
        )

    def _extract_text(self, content):
        reader = PdfReader(BytesIO(content))
        return '\n'.join(
            page.extract_text() or ''
            for page in reader.pages
        )

    def test_generates_valid_pdf(self):
        result = self.generator.generate(
            title='Lokole AI answer',
            answer='This is a sample answer.',
        )

        self.assertTrue(result.startswith(b'%PDF-'))
        reader = PdfReader(BytesIO(result))
        self.assertEqual(len(reader.pages), 1)

    def test_includes_answer_and_title(self):
        result = self.generator.generate(
            title='Test question',
            answer='The answer is forty-two.',
        )

        text = self._extract_text(result)

        self.assertIn('Test question', text)
        self.assertIn('The answer is forty-two.', text)

    def test_includes_sources(self):
        result = self.generator.generate(
            title='Research answer',
            answer='A short answer.',
            sources=[
                {
                    'title': 'Example reference',
                    'url': 'https://example.org/article',
                }
            ],
        )

        text = self._extract_text(result)

        self.assertIn('Sources and references', text)
        self.assertIn('Example reference', text)
        self.assertIn('https://example.org/article', text)

    def test_source_url_is_clickable(self):
        result = self.generator.generate(
            title='Research answer',
            answer='A short answer.',
            sources=[
                {
                    'title': 'Example reference',
                    'url': 'https://example.org/article',
                }
            ],
        )

        reader = PdfReader(BytesIO(result))
        annotations = reader.pages[0].get('/Annots')

        self.assertTrue(annotations)

        links = [
            item.get_object()
            for item in annotations
            if item.get_object().get('/A')
        ]

        self.assertTrue(links)
        self.assertEqual(
            links[0]['/A']['/URI'],
            'https://example.org/article',
        )

    def test_invalid_source_url_is_not_clickable(self):
        result = self.generator.generate(
            title='Research answer',
            answer='A short answer.',
            sources=[
                {
                    'title': 'Unsafe reference',
                    'url': 'javascript:alert(1)',
                }
            ],
        )

        reader = PdfReader(BytesIO(result))
        annotations = reader.pages[0].get('/Annots') or []

        self.assertEqual(len(annotations), 0)

        text = self._extract_text(result)
        self.assertIn('Unsafe reference', text)
        self.assertIn('javascript:alert(1)', text)

    def test_source_url_with_credentials_is_not_clickable(self):
        result = self.generator.generate(
            title='Research answer',
            answer='A short answer.',
            sources=[
                {
                    'title': 'Credential URL',
                    'url': 'https://user:password@example.org/article',
                }
            ],
        )

        reader = PdfReader(BytesIO(result))
        annotations = reader.pages[0].get('/Annots') or []

        self.assertEqual(len(annotations), 0)

    def test_source_url_with_surrounding_whitespace_is_not_clickable(self):
        result = self.generator.generate(
            title='Research answer',
            answer='A short answer.',
            sources=[
                {
                    'title': 'Whitespace URL',
                    'url': ' https://example.org/article ',
                }
            ],
        )

        reader = PdfReader(BytesIO(result))
        annotations = reader.pages[0].get('/Annots') or []

        self.assertEqual(len(annotations), 0)

    def test_escapes_html_characters(self):
        result = self.generator.generate(
            title='A & B',
            answer='First < second & third > second.',
        )

        text = self._extract_text(result)

        self.assertIn('A & B', text)
        self.assertIn('First < second & third > second.', text)

    def test_preserves_french_and_portuguese_accents(self):
        answer = (
            'Éducation, français, português, ação, informação, '
            'Kinshasa, Bandundu.'
        )

        result = self.generator.generate(
            title='Éducation et informação',
            answer=answer,
        )

        text = self._extract_text(result)

        self.assertIn('Éducation et informação', text)
        self.assertIn(answer, text)

    def test_embeds_unicode_font_in_pdf(self):
        result = self.generator.generate(
            title='Unicode font test',
            answer='Éducation, português, ação.',
        )

        reader = PdfReader(BytesIO(result))
        embedded_fonts = []

        for page in reader.pages:
            resources = page.get('/Resources')
            if not resources:
                continue

            fonts = resources.get('/Font')
            if not fonts:
                continue

            for font_reference in fonts.get_object().values():
                font = font_reference.get_object()
                descriptor = font.get('/FontDescriptor')

                if descriptor:
                    descriptor = descriptor.get_object()
                    if descriptor.get('/FontFile2'):
                        embedded_fonts.append(font)

        self.assertTrue(
            embedded_fonts,
            'Expected the DejaVu TrueType font to be embedded in the PDF.',
        )

    def test_long_answer_spans_multiple_pages(self):
        answer = '\n\n'.join(
            ['This is a paragraph of test content. ' * 20] * 100
        )

        result = self.generator.generate(
            title='Long answer',
            answer=answer,
        )

        reader = PdfReader(BytesIO(result))

        self.assertGreater(len(reader.pages), 1)
