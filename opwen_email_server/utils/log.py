from logging import CRITICAL
from logging import DEBUG
from logging import INFO
from logging import WARNING
from logging import Logger
from logging import getLogger
from typing import Any
from typing import Iterable
from typing import Optional

from applicationinsights import TelemetryClient
from applicationinsights.channel import AsynchronousQueue
from applicationinsights.channel import AsynchronousSender
from applicationinsights.channel import NullSender
from applicationinsights.channel import TelemetryChannel
from cached_property import cached_property

from opwen_email_server.config import APPINSIGHTS_HOST
from opwen_email_server.config import APPINSIGHTS_KEY
from opwen_email_server.utils.collections import singleton


@singleton
def _create_telemetry_channel() -> TelemetryChannel:
    sender = AsynchronousSender(APPINSIGHTS_HOST) if APPINSIGHTS_HOST else NullSender()
    queue = AsynchronousQueue(sender)
    return TelemetryChannel(queue=queue)


class LogMixin:
    _telemetry_channel = _create_telemetry_channel()
    _telemetry_key = APPINSIGHTS_KEY or '00000000-0000-0000-0000-000000000000'

    @cached_property
    def _logger(self) -> Logger:
        return getLogger('gunicorn.error')

    @cached_property
    def _telemetry_client(self) -> TelemetryClient:
        return TelemetryClient(self._telemetry_key, self._telemetry_channel)

    def log_debug(self, message: str, *args: Any):
        self._log(DEBUG, message, args)

    def log_info(self, message: str, *args: Any):
        self._log(INFO, message, args)

    def log_warning(self, message: str, *args: Any):
        self._log(WARNING, message, args)

    def log_safe_exception(self, ex: Exception, action_name: str):
        exception_type = type(ex).__name__
        self._log(
            CRITICAL,
            '%s failed (%s)',
            (action_name, exception_type),
        )
        self._telemetry_client.track_trace(
            '%s failed' % action_name,
            {'exception_type': exception_type},
            severity='CRITICAL',
        )
        self._telemetry_channel.flush()

    def _log(self, level: int, log_message: str, log_args: Iterable[Any]):
        self._logger.log(level, log_message, *log_args)

    @staticmethod
    def _safe_event_properties(properties: Optional[dict]) -> dict:
        properties = properties or {}
        safe_properties = {}

        for key in ('num_emails', 'num_users'):
            value = properties.get(key)
            if type(value) is int and value >= 0:
                safe_properties[key] = value

        folder = properties.get('folder')
        if folder in ('received', 'sent'):
            safe_properties['folder'] = folder

        return safe_properties

    def log_event(self, event_name: str, properties: Optional[dict] = None):
        safe_properties = self._safe_event_properties(properties)
        self.log_info('%s|%s', event_name, safe_properties)
        self._telemetry_client.track_event(event_name, safe_properties)
