"""Slack task progress without sending placeholder messages into the conversation."""

from contextlib import contextmanager
from contextvars import ContextVar
import logging
from time import monotonic

from slack_sdk.errors import SlackApiError


LOGGER = logging.getLogger(__name__)
_current = ContextVar('slack_progress', default=None)


def progress(phase: str) -> bool:
    display = _current.get()
    return display.update(phase) if display else False


class SlackProgress:
    def __init__(self, client, channel: str, thread: str):
        self.client, self.channel, self.thread = client, channel, thread
        self.updated_at = 0.0
        self.phase = ''
        self.waiting = False
        self.available = True
        self.lifecycle_only = False

    def _lifecycle(self, status: str) -> None:
        self.client.agents_sessions_setStatus(channel_id=self.channel, thread_ts=self.thread, status=status)

    def update(self, phase: str, *, initial: bool = False) -> bool:
        if not self.available or phase == self.phase or (not initial and monotonic() - self.updated_at < 1):
            return False
        self.updated_at, self.phase = monotonic(), phase
        try:
            if self.lifecycle_only:
                return False
            try:
                self.client.assistant_threads_setStatus(channel_id=self.channel, thread_ts=self.thread, status=phase)
            except SlackApiError as error:
                if error.response.get('error') not in {'unknown_method', 'deprecated_endpoint'}:
                    raise
                self._lifecycle('processing')
                self.lifecycle_only = True
            return True
        except (SlackApiError, OSError) as error:
            self.available = False
            LOGGER.info('Slack progress unavailable (%s)', type(error).__name__)
            return False

    def finish(self) -> None:
        if self.available:
            try:
                if not self.lifecycle_only:
                    self.client.assistant_threads_setStatus(channel_id=self.channel, thread_ts=self.thread, status='')
                if self.lifecycle_only or self.waiting:
                    self._lifecycle('suspended' if self.waiting else 'active')
            except (SlackApiError, OSError) as error:
                LOGGER.info('Could not finish Slack progress (%s)', type(error).__name__)


@contextmanager
def slack_progress(client, channel: str, thread: str):
    display = SlackProgress(client, channel, thread)
    value = _current.set(display)
    try:
        display.update('is reading your request…', initial=True)
        yield display
    finally:
        display.finish()
        _current.reset(value)
