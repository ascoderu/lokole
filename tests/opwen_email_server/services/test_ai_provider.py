from unittest import TestCase
from unittest.mock import Mock
from unittest.mock import patch

from requests import RequestException

from opwen_email_server.services.ai_provider import AIProviderError
from opwen_email_server.services.ai_provider import OpenAIResearchProvider


class OpenAIResearchProviderTests(TestCase):

    def setUp(self):
        self.post = Mock()
        self.response = Mock()
        self.post.return_value = self.response

        self.provider = OpenAIResearchProvider(
            api_key='test-key',
            api_url='https://api.example.org/v1/responses',
            model='gpt-6-astra',
            timeout=30,
            post=self.post,
        )

    def test_sends_web_search_request(self):
        self.response.json.return_value = {
            'status': 'completed',
            'output': [
                {
                    'type': 'message',
                    'content': [
                        {
                            'type': 'output_text',
                            'text': 'Research answer.',
                            'annotations': [],
                        }
                    ],
                }
            ],
        }

        result = self.provider.research('A research question')

        self.assertEqual(result['answer'], 'Research answer.')
        self.assertEqual(result['sources'], [])

        args, kwargs = self.post.call_args

        self.assertEqual(
            args[0],
            'https://api.example.org/v1/responses',
        )
        self.assertEqual(
            kwargs['headers']['Authorization'],
            'Bearer test-key',
        )
        self.assertEqual(kwargs['timeout'], 30)
        self.assertEqual(kwargs['json']['model'], 'gpt-6-astra')
        self.assertEqual(kwargs['json']['input'], 'A research question')
        self.assertEqual(
            kwargs['json']['tools'],
            [
                {
                    'type': 'web_search',
                    'search_context_size': 'medium',
                }
            ],
        )
        self.assertEqual(kwargs['json']['tool_choice'], 'required')
        self.assertIn(
            'web_search_call.action.sources',
            kwargs['json']['include'],
        )

    def test_joins_multiple_answer_sections_with_paragraph_breaks(self):
        result = self.provider._parse_response({
            'status': 'completed',
            'output': [
                {
                    'type': 'message',
                    'content': [
                        {
                            'type': 'output_text',
                            'text': 'First paragraph.',
                            'annotations': [],
                        },
                        {
                            'type': 'output_text',
                            'text': 'Second paragraph.',
                            'annotations': [],
                        },
                    ],
                },
            ],
        })

        self.assertEqual(
            result['answer'],
            'First paragraph.\n\nSecond paragraph.',
        )

    def test_extracts_citations_and_search_sources(self):
        self.response.json.return_value = {
            'status': 'completed',
            'output': [
                {
                    'type': 'web_search_call',
                    'action': {
                        'sources': [
                            {
                                'title': 'Example source',
                                'url': 'https://example.org/article',
                            },
                            {
                                'title': 'Another source',
                                'url': 'https://example.org/second',
                            },
                        ],
                    },
                },
                {
                    'type': 'message',
                    'content': [
                        {
                            'type': 'output_text',
                            'text': 'Research answer.',
                            'annotations': [
                                {
                                    'type': 'url_citation',
                                    'title': 'Example source',
                                    'url': 'https://example.org/article',
                                },
                            ],
                        }
                    ],
                },
            ],
        }

        result = self.provider.research('Research question')

        self.assertEqual(result['answer'], 'Research answer.')
        self.assertEqual(
            result['sources'],
            [
                {
                    'title': 'Example source',
                    'url': 'https://example.org/article',
                },
                {
                    'title': 'Another source',
                    'url': 'https://example.org/second',
                },
            ],
        )

    def test_uses_url_when_source_title_is_missing(self):
        result = self.provider._parse_response({
            'output': [
                {
                    'type': 'message',
                    'content': [
                        {
                            'type': 'output_text',
                            'text': 'Answer.',
                            'annotations': [
                                {
                                    'url': 'https://example.org/article',
                                },
                            ],
                        }
                    ],
                }
            ],
        })

        self.assertEqual(
            result['sources'],
            [
                {
                    'title': 'https://example.org/article',
                    'url': 'https://example.org/article',
                }
            ],
        )

    def test_ignores_invalid_and_duplicate_source_urls(self):
        result = self.provider._parse_response({
            'output': [
                {
                    'type': 'message',
                    'content': [
                        {
                            'type': 'output_text',
                            'text': 'Answer.',
                            'annotations': [
                                {'url': 'javascript:alert(1)'},
                                {'url': 'not-a-url'},
                                {'url': 'https://example.org/article'},
                                {'url': 'https://example.org/article'},
                            ],
                        }
                    ],
                }
            ],
        })

        self.assertEqual(len(result['sources']), 1)
        self.assertEqual(
            result['sources'][0]['url'],
            'https://example.org/article',
        )

    @patch.dict(
        'os.environ',
        {
            'LOKOLE_AI_OPENAI_API_KEY': 'environment-key',
            'LOKOLE_AI_OPENAI_API_URL': (
                'https://environment.example.org/responses'
            ),
            'LOKOLE_AI_OPENAI_MODEL': 'environment-model',
            'LOKOLE_AI_OPENAI_TIMEOUT_SECONDS': '45',
        },
    )
    def test_reads_environment_when_provider_is_created(self):
        provider = OpenAIResearchProvider(post=self.post)

        self.assertEqual(provider._api_key, 'environment-key')
        self.assertEqual(
            provider._api_url,
            'https://environment.example.org/responses',
        )
        self.assertEqual(provider._model, 'environment-model')
        self.assertEqual(provider._timeout, 45)

    def test_reads_updated_environment_for_new_provider(self):
        with patch.dict(
            'os.environ',
            {'LOKOLE_AI_OPENAI_API_KEY': 'first-key'},
        ):
            first = OpenAIResearchProvider(post=self.post)

        with patch.dict(
            'os.environ',
            {'LOKOLE_AI_OPENAI_API_KEY': 'second-key'},
        ):
            second = OpenAIResearchProvider(post=self.post)

        self.assertEqual(first._api_key, 'first-key')
        self.assertEqual(second._api_key, 'second-key')

    def test_rejects_invalid_timeout_configuration(self):
        for timeout in ('not-a-number', '0', '-5'):
            with self.subTest(timeout=timeout):
                with self.assertRaises(AIProviderError):
                    OpenAIResearchProvider(
                        api_key='test-key',
                        timeout=timeout,
                    )

    def test_rejects_source_urls_with_credentials(self):
        result = self.provider._parse_response({
            'output': [
                {
                    'type': 'message',
                    'content': [
                        {
                            'type': 'output_text',
                            'text': 'Valid answer.',
                            'annotations': [
                                {
                                    'url': (
                                        'https://user:password@example.org/'
                                    ),
                                },
                                {
                                    'url': 'https://example.org/article',
                                },
                            ],
                        }
                    ],
                }
            ],
        })

        self.assertEqual(len(result['sources']), 1)
        self.assertEqual(
            result['sources'][0]['url'],
            'https://example.org/article',
        )

    def test_rejects_source_urls_with_surrounding_whitespace(self):
        result = self.provider._parse_response({
            'output': [
                {
                    'type': 'message',
                    'content': [
                        {
                            'type': 'output_text',
                            'text': 'Valid answer.',
                            'annotations': [
                                {
                                    'url': ' https://example.org/article ',
                                },
                            ],
                        }
                    ],
                }
            ],
        })

        self.assertEqual(result['sources'], [])

    def test_rejects_missing_api_key(self):
        provider = OpenAIResearchProvider(api_key='')

        with self.assertRaises(AIProviderError):
            provider.research('Research question')

        self.post.assert_not_called()

    def test_rejects_empty_question(self):
        with self.assertRaises(AIProviderError):
            self.provider.research('   ')

        self.post.assert_not_called()

    def test_handles_http_errors(self):
        self.post.side_effect = RequestException('Connection failed')

        with self.assertRaises(AIProviderError):
            self.provider.research('Research question')

    def test_handles_invalid_json(self):
        self.response.json.side_effect = ValueError('Invalid JSON')

        with self.assertRaises(AIProviderError):
            self.provider.research('Research question')

    def test_rejects_incomplete_response(self):
        self.response.json.return_value = {
            'status': 'failed',
            'output': [],
        }

        with self.assertRaises(AIProviderError):
            self.provider.research('Research question')

    def test_rejects_response_without_answer(self):
        self.response.json.return_value = {
            'status': 'completed',
            'output': [],
        }

        with self.assertRaises(AIProviderError):
            self.provider.research('Research question')

    def test_ignores_malformed_content_collection(self):
        result = self.provider._parse_response({
            'output': [
                {
                    'type': 'message',
                    'content': None,
                },
                {
                    'type': 'message',
                    'content': [
                        {
                            'type': 'output_text',
                            'text': 'Valid answer.',
                            'annotations': [],
                        }
                    ],
                },
            ],
        })

        self.assertEqual(result['answer'], 'Valid answer.')
        self.assertEqual(result['sources'], [])

    def test_ignores_malformed_annotations_collection(self):
        result = self.provider._parse_response({
            'output': [
                {
                    'type': 'message',
                    'content': [
                        {
                            'type': 'output_text',
                            'text': 'Valid answer.',
                            'annotations': None,
                        }
                    ],
                }
            ],
        })

        self.assertEqual(result['answer'], 'Valid answer.')
        self.assertEqual(result['sources'], [])

    def test_ignores_malformed_search_sources_collection(self):
        result = self.provider._parse_response({
            'output': [
                {
                    'type': 'web_search_call',
                    'action': {
                        'sources': None,
                    },
                },
                {
                    'type': 'message',
                    'content': [
                        {
                            'type': 'output_text',
                            'text': 'Valid answer.',
                            'annotations': [],
                        }
                    ],
                },
            ],
        })

        self.assertEqual(result['answer'], 'Valid answer.')
        self.assertEqual(result['sources'], [])

    def test_ignores_malformed_ipv6_source_url(self):
        result = self.provider._parse_response({
            'output': [
                {
                    'type': 'message',
                    'content': [
                        {
                            'type': 'output_text',
                            'text': 'Valid answer.',
                            'annotations': [
                                {'url': 'https://[invalid-ipv6]/article'},
                                {'url': 'https://example.org/article'},
                            ],
                        }
                    ],
                }
            ],
        })

        self.assertEqual(result['answer'], 'Valid answer.')
        self.assertEqual(len(result['sources']), 1)
        self.assertEqual(
            result['sources'][0]['url'],
            'https://example.org/article',
        )

    def test_uses_url_when_source_title_is_not_a_string(self):
        result = self.provider._parse_response({
            'output': [
                {
                    'type': 'message',
                    'content': [
                        {
                            'type': 'output_text',
                            'text': 'Answer.',
                            'annotations': [
                                {
                                    'title': {'unexpected': 'value'},
                                    'url': 'https://example.org/article',
                                },
                            ],
                        }
                    ],
                }
            ],
        })

        self.assertEqual(
            result['sources'][0]['title'],
            'https://example.org/article',
        )


if __name__ == '__main__':
    import unittest
    unittest.main()
