import os
from typing import Callable
from typing import Dict
from typing import List
from typing import Optional
from urllib.parse import urlparse

from requests import RequestException
from requests import post as http_post


class AIProviderError(Exception):
    """Raised when an AI research request cannot be completed."""


class OpenAIResearchProvider:

    def __init__(
        self,
        api_key: Optional[str] = None,
        api_url: Optional[str] = None,
        model: Optional[str] = None,
        timeout: Optional[int] = None,
        post: Callable = http_post,
    ):
        self._api_key = (
            api_key
            if api_key is not None
            else os.environ.get('LOKOLE_AI_OPENAI_API_KEY', '')
        )
        self._api_url = (
            api_url
            if api_url is not None
            else os.environ.get(
                'LOKOLE_AI_OPENAI_API_URL',
                'https://api.openai.com/v1/responses',
            )
        )
        self._model = (
            model
            if model is not None
            else os.environ.get('LOKOLE_AI_OPENAI_MODEL', 'gpt-6-astra')
        )

        timeout_value = (
            timeout
            if timeout is not None
            else os.environ.get('LOKOLE_AI_OPENAI_TIMEOUT_SECONDS', '90')
        )

        try:
            self._timeout = int(timeout_value)
        except (TypeError, ValueError) as ex:
            raise AIProviderError(
                'OpenAI timeout must be a positive integer.'
            ) from ex

        if self._timeout <= 0:
            raise AIProviderError(
                'OpenAI timeout must be a positive integer.'
            )

        self._post = post

    def research(self, question: str) -> Dict:
        if not self._api_key:
            raise AIProviderError('OpenAI API key is not configured.')

        if not question or not question.strip():
            raise AIProviderError('Research question cannot be empty.')

        payload = {
            'model': self._model,
            'instructions': (
                'You are Lokole AI, a research assistant. '
                'Research the question using the web. '
                'Provide a clear, factual and useful answer. '
                'Distinguish verified facts from uncertainty. '
                'Cite sources in your answer and never invent references.'
            ),
            'tools': [
                {
                    'type': 'web_search',
                    'search_context_size': 'medium',
                }
            ],
            'tool_choice': 'required',
            'include': ['web_search_call.action.sources'],
            'input': question.strip(),
        }

        try:
            response = self._post(
                self._api_url,
                json=payload,
                headers={
                    'Authorization': 'Bearer {}'.format(self._api_key),
                    'Content-Type': 'application/json',
                },
                timeout=self._timeout,
            )
            response.raise_for_status()
            data = response.json()
        except RequestException as ex:
            raise AIProviderError(
                'The OpenAI research request failed.'
            ) from ex
        except ValueError as ex:
            raise AIProviderError(
                'The OpenAI response was not valid JSON.'
            ) from ex

        return self._parse_response(data)

    def _parse_response(self, data: dict) -> Dict:
        if not isinstance(data, dict):
            raise AIProviderError('Invalid OpenAI response structure.')

        if data.get('status') not in (None, 'completed'):
            raise AIProviderError('The research response was not completed.')

        output = data.get('output')
        if not isinstance(output, list):
            raise AIProviderError('OpenAI response has no valid output.')

        answer_parts = []
        sources = []
        seen_urls = set()

        for item in output:
            if not isinstance(item, dict):
                continue

            if item.get('type') == 'message':
                content_items = item.get('content')
                if not isinstance(content_items, list):
                    continue

                for content in content_items:
                    if not isinstance(content, dict):
                        continue

                    if content.get('type') != 'output_text':
                        continue

                    text = content.get('text', '')
                    if isinstance(text, str) and text.strip():
                        answer_parts.append(text.strip())

                    annotations = content.get('annotations', [])
                    if isinstance(annotations, list):
                        for annotation in annotations:
                            self._add_source(
                                sources,
                                seen_urls,
                                annotation,
                            )

            if item.get('type') == 'web_search_call':
                action = item.get('action')
                if not isinstance(action, dict):
                    continue

                search_sources = action.get('sources', [])
                if isinstance(search_sources, list):
                    for source in search_sources:
                        self._add_source(sources, seen_urls, source)

        answer = '\n\n'.join(answer_parts)

        if not answer:
            raise AIProviderError('OpenAI returned no research answer.')

        return {
            'answer': answer,
            'sources': sources,
        }

    @staticmethod
    def _add_source(
        sources: List[Dict],
        seen_urls: set,
        source: Optional[dict],
    ) -> None:
        if not isinstance(source, dict):
            return

        url = source.get('url')
        if not isinstance(url, str):
            return

        if url != url.strip():
            return

        if not url or any(character.isspace() for character in url):
            return

        try:
            parsed_url = urlparse(url)
            if (
                parsed_url.scheme not in ('http', 'https')
                or not parsed_url.netloc
                or not parsed_url.hostname
                or parsed_url.username is not None
                or parsed_url.password is not None
            ):
                return
        except ValueError:
            return

        if url in seen_urls:
            return

        seen_urls.add(url)

        title = source.get('title')
        if not isinstance(title, str) or not title.strip():
            title = url

        sources.append({
            'title': title.strip(),
            'url': url,
        })
