from datetime import time
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from mcp.types import CallToolResult
from slack_sdk import WebClient

from promotheus.agent import AgentReply, SlackAgent
from promotheus.bot import handle_dm
from promotheus.config import Settings
from promotheus.connections import ConnectionStore
from promotheus.managed_pilot import _todoist_sample
from promotheus.mcp_connections import MCPConnections
from promotheus.state import State


class ManagedPilotTests(TestCase):
    def test_owner_can_start_one_thread_and_follow_up_after_restart(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = Settings(ZoneInfo('Asia/Kolkata'), time(9), frozenset(range(7)), 'primary',
                                root / 'calendar.json', '', root / 'state.sqlite3',
                                'xoxb-test', 'xapp-test', 'UOWNER')
            state = State(settings.state_db)
            mcp = MCPConnections(ConnectionStore(state, 'fixture-encryption-key'))
            mcp.set_enabled(True)
            agent = Mock(spec=SlackAgent, connections=mcp)
            agent.answer.return_value = AgentReply('Regular reply')
            slack = Mock(spec=WebClient)
            slack.chat_postMessage.side_effect = [{'ts': f'{n}.05'} for n in range(1, 7)]
            event = {'channel_type': 'im', 'channel': 'DTEST', 'user': 'UOWNER'}

            async def run(_, channel, thread, ts, prompt, session_id, *, stop):
                if stop:
                    state.clear_managed_pilot(channel, thread)
                elif session_id is None:
                    state.save_managed_session(channel, thread, 'session-fixture')
                return AgentReply('Pilot reply')

            with patch('promotheus.managed_pilot._run', side_effect=run) as hosted:
                def deliver(ts, text, **extra):
                    handle_dm({**event, 'ts': ts, 'text': text, **extra}, slack, settings, state, agent=agent)

                deliver('1.0', 'managed pilot: List a sample count', user='UOTHER')
                deliver('1.0', 'managed pilot: List a sample count')
                deliver('1.0', 'managed pilot: List a sample count')
                deliver('2.0', 'managed pilot: Another thread')
                deliver('3.0', 'Regular question')
                agent.connections = MCPConnections(ConnectionStore(State(settings.state_db), 'fixture-encryption-key'))
                deliver('4.0', 'How many did you find?', thread_ts='1.0')
                deliver('5.0', 'managed pilot: stop', thread_ts='1.0')

            assert state.managed_pilot() is None
            self.assertEqual([entry.args[4:] for entry in hosted.call_args_list], [
                ('List a sample count', None), ('How many did you find?', 'session-fixture'),
                ('stop', 'session-fixture'),
            ])
            self.assertTrue(hosted.call_args.kwargs['stop'])
            agent.answer.assert_called_once_with('Regular question', [], 'DTEST', '3.0')
            self.assertEqual(slack.chat_postMessage.call_args.kwargs['thread_ts'], '1.0')


class TodoistSampleTests(IsolatedAsyncioTestCase):
    async def test_todoist_sample_returns_only_count_and_pagination_flag(self):
        connections = Mock(spec=MCPConnections)
        connections.enabled.return_value = True
        connections.snapshot.return_value = {'todoist': 'revision'}
        connections.access_token.return_value = 'synthetic-token'
        server = AsyncMock()
        server.__aenter__.return_value = server
        server.call_tool.return_value = CallToolResult(content=[], structuredContent={
            'projects': [{'name': 'Private name', 'id': 'Private ID'}], 'hasMore': True,
        })
        with patch('promotheus.managed_pilot.ConnectedServer', return_value=server):
            result = await _todoist_sample(connections)
        self.assertEqual(json.loads(result), {'projects_in_sample': 1, 'more_projects': True})
        server.call_tool.assert_awaited_once_with('find-projects', {'limit': 5})
