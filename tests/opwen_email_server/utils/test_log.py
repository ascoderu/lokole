from unittest import TestCase
from unittest.mock import patch

from opwen_email_server.utils.log import LogMixin


class LogEventTests(TestCase):

    @patch.object(LogMixin, '_telemetry_client')
    def test_log_event_retains_only_approved_properties(self, mock_client):
        logger = LogMixin()
        properties = {
            'domain': 'private.example',
            'client_id': 'private-client',
            'username': 'private-user',
            'num_emails': 3,
            'num_users': 2,
            'folder': 'received',
            'unknown': 'private-value',
        }

        with patch.object(logger, 'log_info') as mock_log_info:
            logger.log_event('test-event', properties)

        expected = {
            'num_emails': 3,
            'num_users': 2,
            'folder': 'received',
        }
        mock_log_info.assert_called_once_with('%s|%s', 'test-event', expected)
        mock_client.track_event.assert_called_once_with('test-event', expected)

    @patch.object(LogMixin, '_telemetry_client')
    def test_log_event_rejects_invalid_values(self, mock_client):
        logger = LogMixin()
        properties = {
            'num_emails': -1,
            'num_users': 'many',
            'folder': 'private-folder',
        }

        with patch.object(logger, 'log_info') as mock_log_info:
            logger.log_event('test-event', properties)

        mock_log_info.assert_called_once_with('%s|%s', 'test-event', {})
        mock_client.track_event.assert_called_once_with('test-event', {})

    @patch.object(LogMixin, '_telemetry_client')
    def test_log_event_handles_missing_properties(self, mock_client):
        logger = LogMixin()

        with patch.object(logger, 'log_info') as mock_log_info:
            logger.log_event('test-event')

        mock_log_info.assert_called_once_with('%s|%s', 'test-event', {})
        mock_client.track_event.assert_called_once_with('test-event', {})
