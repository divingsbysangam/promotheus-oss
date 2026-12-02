from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import datetime, time, timedelta
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from slack_bolt.request import BoltRequest
from slack_sdk import WebClient
from slack_sdk.web.slack_response import SlackResponse

from promotheus.agent import AgentReply, SlackAgent
from promotheus.bot import create_app, enqueue_managed_schedules, managed_tick, post_timed_routine_links
from promotheus.config import Settings
from promotheus.connections import ConnectionStore
from promotheus.dashboard import create_dashboard
from promotheus.managed_runtime import ManagedRuntime, enqueue_chat, enqueue_routine
from promotheus.managed_tools import ConnectedTools
from promotheus.mcp_connections import MCPConnections
from promotheus.routines import AgentRoutine
from promotheus.sources import SourceUnavailable
from promotheus.state import State


class Fixture:
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.settings = Settings(ZoneInfo('Asia/Kolkata'), time(9), frozenset(range(7)), 'primary',
            root / 'calendar.json', '', root / 'state.sqlite3', 'xoxb-test', 'xapp-test', 'UOWNER',
            openai_agent_runtime='managed')
        self.agent = self.restart()
        self.agent.connections.set_enabled(True)
        self.mcp = self.agent.connections
        self.store = self.mcp.managed
        self.state = self.mcp.state

    def restart(self):
        connections = ConnectionStore(State(self.settings.state_db), 'managed-test-encryption-key')
        return SlackAgent(self.settings, MCPConnections(connections), 'https://promotheus.example.test', connections)

    @staticmethod
    def dm(ts='10.0', thread=None):
        return {'type': 'message', 'channel_type': 'im', 'channel': 'DTEST', 'user': 'UOWNER', 'ts': ts,
                'text': 'Where did we land on the database migration?', **({'thread_ts': thread} if thread else {})}


class ManagedQueueTests(Fixture, TestCase):
    def test_timed_post_checks_same_day_sections_and_sends_once(self):
        routine = AgentRoutine.draft(name='Research', instructions='Prepare briefs', days=list(range(7)),
            start='05:00', deadline='07:00', timezone='Asia/Kolkata', destination='CTEST123',
            delivery={'at': '07:38', 'url': 'https://briefs.example.com/',
                      'weekly_links': {'2': 'https://tracker.example.com/'},
                      'sections': {'research': [2], 'recap': [2], 'shelfer': [0, 4]}})
        self.mcp.routines.save(routine, None)
        slack = Mock(spec=WebClient)
        slack.chat_postMessage.return_value = {'ts': '10.1'}
        wednesday = datetime(2026, 12, 2, 7, 38, tzinfo=ZoneInfo('Asia/Kolkata'))
        with patch('promotheus.routine_delivery.fetch', return_value=(200, {},
            b'<section id="d-2026-12-02"><section id="research"></section></section>'
            b'<section id="d-2026-12-01"><section id="recap"></section></section>')) as fetch:
            post_timed_routine_links(slack, self.agent, wednesday - timedelta(seconds=1))
            post_timed_routine_links(slack, self.agent, wednesday + timedelta(minutes=1))
            post_timed_routine_links(slack, self.agent, wednesday + timedelta(hours=15))
            fetch.assert_not_called()
            post_timed_routine_links(slack, self.agent, wednesday)
            post_timed_routine_links(slack, self.restart(), wednesday + timedelta(seconds=15))
        fetch.assert_called_once()
        slack.chat_postMessage.assert_called_once()
        self.assertEqual(slack.chat_postMessage.call_args.kwargs['channel'], 'CTEST123')
        self.assertEqual(slack.chat_postMessage.call_args.kwargs['text'],
            '<https://briefs.example.com/|Daily briefs> · <https://tracker.example.com/|Post tracker> · missing: recap')
        self.assertEqual(self.mcp.routines.history(routine.id)[0][1], 'sent')

    def test_slack_ack_follows_durable_private_queue_and_deduplicates(self):
        client = WebClient(token='xoxb-example')
        auth = SlackResponse(client=client, http_verb='POST', api_url='https://slack.com/api/auth.test', req_args={},
                             data={'ok': True, 'team_id': 'TTEST', 'user_id': 'UBOT', 'bot_id': 'BBOT'},
                             headers={}, status_code=200)
        with patch.object(client, 'auth_test', return_value=auth):
            app = create_app(client, self.settings, self.state, agent=self.agent)
        self.addCleanup(app._listener_runner.listener_executor.shutdown, wait=True)
        request = BoltRequest(mode='socket_mode', body={'type': 'event_callback', 'team_id': 'TTEST',
            'event_id': 'EVT1', 'event': self.dm()})
        self.assertEqual(app.dispatch(request).status, 200)
        restarted = self.restart()
        self.assertEqual(restarted.connections.managed.next().payload['prompt'], self.dm()['text'])
        self.assertEqual(app.dispatch(request).status, 200)
        self.assertEqual(len(self.store.history()), 1)

    def test_unconfirmed_slack_post_is_never_replayed(self):
        enqueue_chat(self.agent, self.dm(), 'Fixture')
        run = self.store.next()
        self.store.finish(run.id, 'posting', {'text': 'Prepared answer'})
        self.state.reserve('dm', 'DTEST:10.0')
        slack = Mock(spec=WebClient)
        managed_tick(slack, self.restart())
        slack.chat_postMessage.assert_not_called()
        self.assertEqual(self.store.get(run.id).status, 'unknown')

    def test_delivered_answer_and_run_state_survive_restarting_the_worker(self):
        enqueue_chat(self.agent, self.dm(), 'Fixture')
        run = self.store.next()
        self.store.finish(run.id, 'ready', {'text': 'Prepared answer'})
        slack = Mock(spec=WebClient)
        slack.chat_postMessage.return_value = {'ts': '10.1'}
        managed_tick(slack, self.restart())
        managed_tick(slack, self.restart())
        slack.chat_postMessage.assert_called_once()
        self.assertEqual(self.store.get(run.id).status, 'sent')

    def test_scheduled_and_manual_brief_queue_the_same_definition(self):
        scheduled = datetime.combine(datetime.now(self.settings.timezone).date(), time(9), self.settings.timezone)
        enqueue_managed_schedules(self.agent, scheduled)
        enqueue_managed_schedules(self.agent, scheduled)
        self.assertTrue(enqueue_routine(self.agent, 'morning_brief', 'manual', channel='DTEST', thread='4.0'))
        first = self.store.next()
        self.assertEqual(first.payload['kind'], 'brief')
        self.store.finish(first.id, 'sent')
        manual = self.store.next()
        self.assertEqual(manual.payload['kind'], 'brief_manual')
        self.assertEqual(first.payload['prompt'], manual.payload['prompt'])
        self.assertEqual(ManagedRuntime(self.agent, first)._configuration(),
                         ManagedRuntime(self.agent, manual)._configuration())

    def test_owner_can_correct_and_forget_preferences(self):
        app = create_dashboard(self.settings, self.agent.brief_connections, 'fixture-password', secure=False,
                               mcp=self.mcp, agent=self.agent)
        client = app.test_client()
        self.assertEqual(client.get('/memory').location, '/login')
        with client.session_transaction() as session:
            session['owner'] = True
        csrf = re.search(rb'name="csrf" value="([^\"]+)"', client.get('/memory').data)[1].decode()
        self.assertEqual(client.post('/memory', data={'name': 'default repo'}).status_code, 400)
        for value in ('acme/old', 'acme/new'):
            client.post('/memory', data={'csrf': csrf, 'name': 'default repo', 'value': value})
        self.assertIn(b'acme/new', client.get('/memory').data)
        self.assertNotIn(b'acme/new', self.state.path.read_bytes())
        client.post('/memory', data={'csrf': csrf, 'name': 'default repo', 'action': 'forget'})
        self.assertEqual(self.mcp.memory.preferences(), [])
        self.assertEqual(client.get('/managed-runs').status_code, 200)

    def test_week_old_recall_is_scoped_and_has_a_source_link(self):
        past = datetime.now(self.settings.timezone) - timedelta(days=7)
        root = f'{past.timestamp():.6f}'
        self.mcp.remember_thread_message('DTEST', root, root, 'user', 'Ship the migration separately.')
        self.mcp.remember_thread_message('DOTHER', root, root, 'user', 'Migration from the wrong DM.')
        matches = self.restart().connections.memory.search('DTEST', '99.0', 'migration',
            past.date().isoformat(), past.date().isoformat(), zone=self.settings.timezone)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]['excerpts'][0]['text'], 'Ship the migration separately.')
        self.assertIn('/archives/DTEST/p', matches[0]['source'])
        self.assertEqual(self.mcp.memory.search('DTEST', root, 'migration'), [])


class ManagedApprovalTests(Fixture, IsolatedAsyncioTestCase):
    async def test_scheduled_writes_execute_once_without_chat_approval(self):
        self.settings = replace(self.settings, scheduled_automation_writes=True)
        self.agent = self.restart()
        now = datetime(2026, 12, 2, 6, 0, tzinfo=ZoneInfo('Asia/Kolkata'))
        routine = replace(AgentRoutine.draft(name='Research', instructions='Sync my report', days=list(range(7)),
            start='05:00', deadline='07:00', timezone='Asia/Kolkata', destination='dm'), connections=('notion',))
        self.mcp.routines.save(routine, None)
        enqueue_routine(self.agent, routine.id, now.date().isoformat(), scheduled=True, day=now.date().isoformat())
        run = self.store.next()
        self.store.started(run, 'SESSION', remember=False)
        runtime = ManagedRuntime(self.agent, self.store.get(run.id))
        server = AsyncMock()
        server.form = {}
        server.list_tools.return_value = [SimpleNamespace(name='create', annotations=None)]
        server.call_tool.return_value = SimpleNamespace(is_error=False, structured_content={'ok': True})

        @asynccontextmanager
        async def connection(provider, expected_revision=None):
            self.assertEqual(provider, 'notion')
            yield server, 'connection-revision'

        args = {'provider': 'notion', 'tool': 'create', 'arguments': '{"report":"fixture"}'}
        with (patch.object(runtime.tools, 'server', side_effect=connection),
              patch('promotheus.managed_runtime.datetime', wraps=datetime) as clock):
            clock.now.return_value = now
            self.assertEqual(await runtime._resolve_call('SESSION', 'FIRST', 'call_connected_tool', args),
                             {'result': '{"ok": true}'})
            self.assertIn('already attempted', (await runtime._resolve_call(
                'SESSION', 'SECOND', 'call_connected_tool', args))['error'])
            self.mcp.routines.pause(routine.id, True)
            self.assertIn('changed', (await runtime._resolve_call('SESSION', 'THIRD', 'call_connected_tool',
                {**args, 'arguments': '{"report":"new fixture"}'}))['error'])
        server.call_tool.assert_awaited_once_with('create', {'report': 'fixture'})

    async def test_untrusted_custom_tool_annotations_cannot_bypass_review(self):
        tools = ConnectedTools(self.mcp, allowed=None)
        server = AsyncMock()
        server.list_tools.return_value = [SimpleNamespace(name='apply', annotations=SimpleNamespace(read_only_hint=True))]

        @asynccontextmanager
        async def connected(_, expected_revision=None):
            yield server, 'current-revision'

        with patch.object(tools, 'server', side_effect=connected):
            result = await tools.invoke('custom_demo', 'apply', '{}')
        self.assertEqual(result, {'approval': {'revision': 'current-revision'}})
        server.call_tool.assert_not_awaited()

    async def test_exact_review_reuses_tool_result_after_worker_restart(self):
        enqueue_chat(self.agent, self.dm(), 'Remember this fixture')
        run = self.store.next()
        self.store.started(run, 'SESSION', remember=True)
        self.store.attach_turn(run.id, 'TURN')
        run = self.store.get(run.id)
        action = SimpleNamespace(name='set_preference', arguments={'name': 'default_repo', 'value': 'fixture/repo'},
                                 call_id='CALL', turn_id='TURN')
        sessions = SimpleNamespace(events=SimpleNamespace(create=AsyncMock()))
        runtime = ManagedRuntime(self.agent, run)
        reply = await runtime._call(sessions, 'SESSION', action)
        sessions.events.create.assert_not_awaited()
        self.assertEqual(self.mcp.memory.preferences(), [])
        self.store.finish(run.id, 'approval')
        self.agent.decide(reply.approval, True)
        with self.assertRaises(SourceUnavailable):
            self.agent.decide(reply.approval, True)
        resumed = ManagedRuntime(self.restart(), self.store.get(run.id))
        await resumed._call(sessions, 'SESSION', action)
        again = ManagedRuntime(self.restart(), self.store.get(run.id))
        with patch.object(again, '_dispatch', new_callable=AsyncMock) as dispatch:
            await again._call(sessions, 'SESSION', action)
            dispatch.assert_not_awaited()
        self.assertEqual(self.mcp.memory.preferences(), [{'name': 'default repo', 'value': 'fixture/repo'}])
        one, two = sessions.events.create.await_args_list
        self.assertEqual(one.kwargs['idempotency_key'], two.kwargs['idempotency_key'])

    async def test_approved_routine_is_saved_after_the_agent_turn_has_closed(self):
        enqueue_chat(self.agent, self.dm(), 'Create the daily research routine')
        run = self.store.next()
        self.store.started(run, 'SESSION', remember=True)
        self.store.attach_turn(run.id, 'TURN')
        run = self.store.get(run.id)
        sessions = SimpleNamespace(events=SimpleNamespace(create=AsyncMock()),
                                   turns=SimpleNamespace(retrieve=AsyncMock(return_value=SimpleNamespace(status='completed'))))
        definition = {'name': 'Daily research', 'instructions': 'Research and draft a daily report.',
                      'days': list(range(7)), 'start': '05:00', 'deadline': '07:00',
                      'timezone': 'Asia/Kolkata', 'destination': 'CTEST123'}
        action = SimpleNamespace(name='propose_routine', arguments={'definition': json.dumps(definition)},
                                 call_id='CALL', turn_id='TURN')
        receipt = await ManagedRuntime(self.agent, run)._call(sessions, 'SESSION', action)
        self.store.finish(run.id, 'approval')
        self.assertEqual(self.mcp.routines.list(), [])
        self.agent.decide(receipt.approval, True)

        restarted = self.restart()
        resumed = ManagedRuntime(restarted, self.store.get(run.id))
        reply = await resumed._advance(sessions, 'SESSION')
        self.assertIn('Saved *Daily research*', reply.text)
        self.assertIn('/automations/', reply.text)
        self.assertEqual(len(restarted.connections.routines.list()), 1)
        self.assertEqual(await resumed._advance(sessions, 'SESSION'), reply)
        self.assertEqual(len(restarted.connections.routines.list()), 1)
        sessions.events.create.assert_not_awaited()

        app = create_dashboard(self.settings, restarted.brief_connections, 'fixture-password', secure=False,
                               mcp=restarted.connections, agent=restarted)
        client = app.test_client()
        with client.session_transaction() as session:
            session['owner'] = True
        page = client.get('/automations')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'Daily research', page.data)

    async def test_completed_turn_reads_past_first_page_of_tool_items(self):
        enqueue_chat(self.agent, self.dm(), 'Research several sources')
        run = self.store.next()
        self.store.started(run, 'SESSION', remember=True)
        self.store.attach_turn(run.id, 'TURN')

        class PagedItems:
            data = [SimpleNamespace(role='assistant', phase='commentary')] * 20

            async def __aiter__(self):
                for item in self.data:
                    yield item
                yield SimpleNamespace(role='assistant', phase='final', content=[SimpleNamespace(text='Final answer.')])

        sessions = SimpleNamespace(turns=SimpleNamespace(
            retrieve=AsyncMock(return_value=SimpleNamespace(status='completed')),
            items=SimpleNamespace(list=AsyncMock(return_value=PagedItems()))))
        runtime = ManagedRuntime(self.agent, self.store.get(run.id))
        self.assertEqual(await runtime._advance(sessions, 'SESSION'), AgentReply('Final answer.'))

    async def test_restart_during_a_write_reports_uncertainty_without_reexecuting(self):
        enqueue_chat(self.agent, self.dm(), 'Run the reviewed mock write')
        run = self.store.next()
        self.store.started(run, 'SESSION', remember=True)
        self.store.attach_turn(run.id, 'TURN')
        self.store.claim_call('SESSION', 'CALL')
        restarted = ManagedRuntime(self.restart(), self.store.get(run.id))
        sessions = SimpleNamespace(events=SimpleNamespace(create=AsyncMock()))
        action = SimpleNamespace(name='call_connected_tool', arguments={}, call_id='CALL', turn_id='TURN')
        with patch.object(restarted, '_dispatch', new_callable=AsyncMock) as dispatch:
            await restarted._call(sessions, 'SESSION', action)
            dispatch.assert_not_awaited()
        self.assertIn('may already have run', sessions.events.create.call_args.kwargs['events'][0]['error'])
