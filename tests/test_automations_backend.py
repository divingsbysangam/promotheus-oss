from datetime import datetime, time, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from slack_sdk import WebClient

from promotheus.bot import run_manual_brief, scheduled_tick
from promotheus.config import Settings
from promotheus.state import State


class AutomationBackendTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name)
        self.settings = Settings(ZoneInfo('Asia/Kolkata'), time(9), frozenset(range(7)), 'primary',
                                 path / 'calendar.json', '', path / 'state.sqlite',
                                 'xoxb-test', 'xapp-test', 'UOWNER')
        self.state = State(self.settings.state_db)
        self.client = Mock(spec=WebClient)
        self.client.conversations_open.return_value = {'channel': {'id': 'DOWNER'}}
        self.client.chat_postMessage.return_value = {'ts': '123.456'}
        self.now = datetime(2026, 12, 2, 3, 30, tzinfo=timezone.utc)

    def test_persisted_pause_leaves_manual_and_scheduled_deliveries_independent(self):
        self.assertFalse(self.state.brief_paused())
        self.state.set_brief_paused(True)
        restarted = State(self.settings.state_db)
        self.assertTrue(restarted.brief_paused())
        with patch('promotheus.routines.build_brief', return_value='Morning report') as render:
            scheduled_tick(self.client, self.settings, restarted, self.now)
            render.assert_not_called()
            self.assertEqual(run_manual_brief(self.client, self.settings, restarted, None, 'request-1'), 'sent')
            duplicate = run_manual_brief(self.client, self.settings, restarted, None, 'request-1')
            self.assertEqual(duplicate, 'already_requested')
            self.client.conversations_open.assert_called_once_with(users='UOWNER')
            self.client.chat_postMessage.assert_called_once_with(channel='DOWNER', text='Morning report',
                                                               parse='none', unfurl_links=False, unfurl_media=False)
            self.assertEqual(restarted.brief_history(), [])
            restarted.set_brief_paused(False)
            scheduled_tick(self.client, self.settings, restarted, self.now)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertEqual(restarted.automation_usage(), (2, 2))
        self.assertEqual([row[:2] for row in restarted.automation_history()],
                         [('brief', 'sent'), ('brief_manual', 'sent')])
        self.assertEqual(restarted.automation_history(limit=1)[0][3], '123.456')

    def test_pause_between_prepare_and_claim_blocks_the_post(self):
        def pause(*args, **kwargs):
            State(self.settings.state_db).set_brief_paused(True)
            return 'Morning report'

        with patch('promotheus.routines.build_brief', side_effect=pause):
            scheduled_tick(self.client, self.settings, self.state, self.now)
        self.client.chat_postMessage.assert_not_called()
        self.assertEqual(self.state.automation_history(), [])

    def test_uncertain_manual_delivery_is_recorded_without_reposting(self):
        self.client.chat_postMessage.side_effect = TimeoutError
        with patch('promotheus.routines.build_brief', return_value='Morning report'), self.assertLogs('promotheus.bot'):
            result = run_manual_brief(self.client, self.settings, self.state, None, 'request-2')
        self.assertEqual(result, 'unknown')
        duplicate = run_manual_brief(self.client, self.settings, self.state, None, 'request-2')
        self.assertEqual(duplicate, 'already_requested')
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual(self.state.automation_history()[0][:2], ('brief_manual', 'unknown'))
        self.assertEqual(self.state.automation_usage(), (0, 1))
