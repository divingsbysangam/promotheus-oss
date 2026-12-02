import asyncio
from dataclasses import replace
from datetime import datetime, time
from html import unescape
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from agents.tool_context import ToolContext
from mcp import types
from slack_sdk import WebClient

from promotheus.agent import AgentReply, CoraServer, SlackAgent, google_review, requires_approval
from promotheus.bot import handle_dm, scheduled_tick
from promotheus.config import Settings
from promotheus.connections import ConnectionStore
from promotheus.dashboard import create_dashboard
from promotheus.mcp_connections import MCPConnections, SERVICES
from promotheus.sources import SourceUnavailable
from promotheus.state import State


class AgentTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name)
        self.settings = Settings(
            ZoneInfo('Asia/Kolkata'), time(9), frozenset(range(7)), 'primary', path / 'calendar.json',
            '', path / 'state.sqlite3', 'xoxb-test', 'xapp-test', 'UOWNER',
        )
        self.state = State(self.settings.state_db)
        self.store = ConnectionStore(self.state, 'agent-test-encryption-key')
        self.mcp = MCPConnections(self.store)
        self.password = 'agent-test-password-separate'
        origin = 'https://promotheus.example.com'
        self.agent = SlackAgent(self.settings, self.mcp, origin)
        app = create_dashboard(self.settings, self.store, self.password, secure=False,
                               mcp=self.mcp, dashboard_url=origin, agent=self.agent)
        self.client = app.test_client()

    def csrf(self, path='/connections'):
        return re.search(rb'name="csrf" value="([^"]+)"', self.client.get(path).data)[1].decode()

    def login(self):
        self.client.post('/login', data={'password': self.password, 'csrf': self.csrf('/login')})

    def oauth_target(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.location)
        self.assertIn("form-action 'self'", response.headers['Content-Security-Policy'])
        self.assertIn(b'/static/oauth-continue.js', response.data)
        return unescape(re.search(rb'id="oauth-continue" href="([^"]+)"', response.data)[1].decode())

    def test_agent_consent_and_individual_google_access(self):
        self.login()
        self.assertEqual(self.client.post('/agent/enable', data={'csrf': self.csrf()}).status_code, 400)
        self.assertFalse(self.mcp.enabled())
        self.client.post('/agent/enable', data={'csrf': self.csrf(), 'consent': 'yes'})
        self.assertTrue(self.mcp.enabled())
        self.assertEqual(self.mcp.snapshot(), {})
        self.client.post('/agent/services/drive/allow', data={'csrf': self.csrf()})
        self.assertEqual(self.mcp.snapshot(), {})
        self.client.post('/agent/pause', data={'csrf': self.csrf()})
        self.assertFalse(self.mcp.enabled())

    def test_open_in_slack_uses_the_configured_workspace(self):
        settings = replace(self.settings, slack_workspace_url='https://team-example.slack.com')
        self.client = create_dashboard(settings, self.store, self.password, secure=False, mcp=self.mcp).test_client()
        self.login()
        dashboard = self.client.get('/connections').data
        self.assertIn(b'href="https://team-example.slack.com"', dashboard)

    def test_agent_dashboard_hides_old_cards_and_keeps_direct_brief_settings(self):
        self.login()
        dashboard = self.client.get('/connections').data
        self.assertIn(b'Slack agent', dashboard)
        self.assertIn(b'Google Workspace', dashboard)
        self.assertNotIn(b'Existing connections', dashboard)
        self.assertNotIn(b'aria-labelledby="calendar-title"', dashboard)
        edit = self.client.get('/connections?edit=calendar').data
        self.assertIn(b'Authorized Google token JSON', edit)
        self.assertNotIn(b'aria-labelledby="todoist-title"', edit)

    def test_connections_links_to_the_latest_active_approval(self):
        self.mcp.set_enabled(True)
        self.mcp.stash('approval', {'title': 'Older approval'})
        key = self.mcp.stash('approval', {'title': 'Draft <review>'})
        self.mcp.stash('approval', {'title': 'Expired approval'}, lifetime=-1)
        self.assertEqual(self.client.get('/connections').location, '/login')
        self.login()
        dashboard = self.client.get('/connections').data
        self.assertIn(f'/agent/approvals/{key}'.encode(), dashboard)
        self.assertIn(b'Draft &lt;review&gt;', dashboard)
        self.assertNotIn(b'Older approval', dashboard)
        self.assertNotIn(b'Expired approval', dashboard)
        self.mcp.set_enabled(False)
        self.assertNotIn(b'Action awaiting approval', self.client.get('/connections').data)

    def test_retired_superhuman_connection_is_removed_from_saved_state(self):
        self.mcp._save_credentials('superhuman', {'access_token': 'fixture'})
        self.mcp._save_credentials('todoist', {'access_token': 'fixture'})
        self.mcp.set_access('superhuman', True)
        self.mcp.set_access('todoist', True)
        oauth_state = self.mcp.stash('oauth:superhuman', {'client_secret': 'fixture'})

        store = MCPConnections(self.store)
        self.assertEqual(store.connected(), {'todoist'})
        self.assertEqual(set(store.snapshot()), {'todoist'})
        self.assertIsNone(store.pending('oauth:superhuman', oauth_state))
        with self.state.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM mcp_access WHERE service='superhuman'").fetchone())

        self.login()
        self.assertNotIn(b'Superhuman', self.client.get('/connections').data)
        self.assertEqual(self.client.get('/connections?account=superhuman').status_code, 404)
        self.assertEqual(self.client.get('/agent/oauth/superhuman/callback').status_code, 404)

    def test_automations_display_real_history_and_require_csrf_for_controls(self):
        path = '/automations/morning_brief'
        self.assertEqual(self.client.get(path).location, '/login')
        self.login()
        self.state.reserve_scheduled_brief('2026-12-01')
        self.state.finish('brief', '2026-12-01', 'sent', '1.0')
        index = self.client.get('/automations').data
        self.assertIn(b'Morning brief', index)
        self.assertIn(b'9:00 a.m. IST', index)
        self.assertIn(b'Your Slack DM', index)
        self.assertEqual(self.client.post(path + '/pause').status_code, 400)
        self.assertEqual(self.client.post(path + '/pause', data={'csrf': self.csrf(path)}).location, path)
        self.assertTrue(self.state.brief_paused())
        page = self.client.get(path).data
        self.assertIn(b'Delivered', page)
        self.assertIn(b'Resume', page)
        run_id = re.search(rb'name="run_id" value="([^"]+)"', page)[1].decode()
        with patch('promotheus.dashboard.run_manual_brief', return_value='sent') as run:
            response = self.client.post(path + '/run', data={'run_id': run_id, 'csrf': self.csrf(path)})
            self.assertEqual(response.location, path)
            self.assertEqual(run.call_args.args[-1], run_id)

    def test_google_photos_callback_requires_the_same_owner_session(self):
        self.login()
        detail = '/connections?account=googlephotos'
        with patch('promotheus.dashboard.start_google_photos', return_value=(
            'https://connect.composio.dev/link/fixture', {'api_key': 'private-composio-fixture'},
        )) as start:
            response = self.client.post('/agent/accounts/googlephotos/connect', data={
                'csrf': self.csrf(detail), 'api_token': 'private-composio-fixture',
            })
        self.assertNotIn(b'private-composio-fixture', response.data)
        self.assertNotIn(b'private-composio-fixture', self.state.path.read_bytes())
        callback = urlsplit(start.call_args.args[1])
        self.assertEqual(self.client.get(callback.path + '?state=wrong').status_code, 400)
        with patch('promotheus.dashboard.finish_google_photos', return_value='private-credential-fixture'):
            response = self.client.get(callback.path + '?' + callback.query)
        self.assertEqual(response.location, '/connections?tab=manage&account=googlephotos')
        self.assertIn('googlephotos', self.mcp.connected())
        self.assertNotIn('googlephotos', self.mcp.snapshot())
        self.assertNotIn(b'private-credential-fixture', self.state.path.read_bytes())

    def test_google_oauth_enforces_state_and_persists_only_encrypted_tokens(self):
        self.login()
        start = self.client.post('/agent/accounts/google/connect', data={
            'csrf': self.csrf(), 'client_id': 'fake-client-id', 'client_secret': 'fake-client-secret',
        })
        target = urlsplit(self.oauth_target(start))
        self.assertEqual(target.hostname, 'accounts.google.com')
        self.assertNotIn(b'fake-client-secret', start.data)
        query = parse_qs(target.query)
        self.assertEqual(query['access_type'], ['offline'])
        self.assertEqual(query['code_challenge_method'], ['S256'])
        self.assertIn('https://www.googleapis.com/auth/documents', query['scope'][0])
        self.assertIn('https://www.googleapis.com/auth/calendar.events', query['scope'][0])
        callback = '/agent/oauth/google/callback'
        self.assertEqual(self.client.get(callback + '?state=not-mine&code=code').status_code, 400)
        with patch('promotheus.mcp_connections._post', return_value={
            'access_token': 'fake-access-token', 'refresh_token': 'fake-refresh-token', 'expires_in': 3600,
        }) as exchange:
            finished = self.client.get(callback, query_string={'state': query['state'][0], 'code': 'one-time'})
            self.assertEqual(finished.status_code, 303)
            self.assertEqual(exchange.call_args.kwargs['data']['redirect_uri'],
                             'https://promotheus.example.com' + callback)
        self.assertEqual(self.client.get(callback, query_string={'state': query['state'][0]}).status_code, 400)
        self.assertEqual(self.mcp.connected(), {'google'})
        self.assertEqual(self.mcp.snapshot(), {})
        self.client.post('/agent/services/sheets/allow', data={'csrf': self.csrf()})
        snapshot = self.mcp.snapshot()
        self.assertEqual(set(snapshot), {'sheets'})
        self.assertEqual(self.mcp.access_token('sheets', snapshot['sheets']), 'fake-access-token')
        self.assertNotIn(b'fake-client-secret', self.state.path.read_bytes())
        self.assertNotIn(b'fake-access-token', self.state.path.read_bytes())
        self.client.post('/agent/services/sheets/pause', data={'csrf': self.csrf()})
        with self.assertRaises(SourceUnavailable):
            self.mcp.access_token('sheets', snapshot['sheets'])

    def test_dashboard_google_login_binds_one_owner_and_retires_the_access_key(self):
        legacy = 'https://promotheus.example.com'
        branded = 'https://connections.example.com'
        app = create_dashboard(self.settings, self.store, self.password, mcp=self.mcp,
                               dashboard_url=legacy, dashboard_alias=branded)
        self.mcp._save_credentials('google', {'client_id': 'google-web-client',
                                              'client_secret': 'dashboard-test-client-secret'})
        client = app.test_client()
        old_session = app.test_client()

        def csrf(browser, path='/login', origin=branded):
            page = browser.get(path, base_url=origin)
            return re.search(rb'name="csrf" value="([^"]+)"', page.data)[1].decode()

        def password_sign_in(browser):
            return browser.post('/login', base_url=branded, data={'csrf': csrf(browser), 'password': self.password})

        def begin(browser, path, origin=branded):
            response = browser.post('/login/google', base_url=origin, data={'csrf': csrf(browser, path, origin)})
            return parse_qs(urlsplit(self.oauth_target(response)).query)

        callback = '/login/google/callback'

        def finish(browser, query, *, subject='owner-subject', origin=branded, verified=True, nonce=None):
            relay = app.test_client().get('/agent/oauth/google/callback', base_url=legacy,
                                         query_string={'state': query['state'][0], 'code': 'google-code'})
            self.assertEqual(relay.status_code, 303)
            self.assertTrue(relay.location.startswith(origin + callback))
            self.assertNotIn('google-code', relay.location)
            self.assertEqual(app.test_client().get(relay.location).status_code, 400)
            with (
                patch('promotheus.google_login._post', return_value={'id_token': 'id-token'}),
                patch('promotheus.google_login.verify_oauth2_token', return_value={
                    'sub': subject, 'email': 'owner@example.com', 'email_verified': verified,
                    'nonce': query['nonce'][0] if nonce is None else nonce,
                }) as verify,
            ):
                result = browser.get(relay.location)
            self.assertEqual(verify.call_args.kwargs['audience'], 'google-web-client')
            return result

        denied = client.post('/login/google', base_url=branded, data={'csrf': csrf(client)})
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(password_sign_in(client).status_code, 303)
        self.assertEqual(password_sign_in(old_session).status_code, 303)
        query = begin(client, '/connections')
        self.assertEqual(query['scope'], ['openid email'])
        self.assertEqual(query['redirect_uri'], [legacy + '/agent/oauth/google/callback'])
        self.assertEqual(query['code_challenge_method'], ['S256'])
        self.assertEqual(client.get(callback, base_url=branded, query_string={'state': 'wrong'}).status_code, 400)
        self.assertEqual(finish(client, query).location, '/connections')
        self.assertNotIn(b'dashboard-test-client-secret', self.state.path.read_bytes())
        self.assertEqual(client.get('/connections', base_url=branded).status_code, 200)
        self.assertEqual(old_session.get('/connections', base_url=branded).location, '/login')
        self.assertEqual(password_sign_in(old_session).status_code, 405)
        self.assertNotIn(b'Dashboard access key', old_session.get('/login', base_url=branded).data)

        self.mcp.disconnect('google')
        query = begin(old_session, '/login')
        self.assertEqual(finish(old_session, query, subject='other-google-account').location, '/login')
        query = begin(old_session, '/login')
        self.assertEqual(finish(old_session, query, verified=False).location, '/login')
        query = begin(old_session, '/login')
        self.assertEqual(finish(old_session, query, nonce='wrong-nonce').location, '/login')
        query = begin(old_session, '/login', legacy)
        self.assertEqual(query['redirect_uri'], [legacy + '/agent/oauth/google/callback'])
        self.assertEqual(finish(old_session, query, origin=legacy).location, '/connections')
        self.assertEqual(old_session.get('/connections', base_url=legacy).status_code, 200)

    def test_todoist_and_notion_sign_in_pages_send_only_public_oauth_parameters(self):
        self.login()
        for account, hostname in [('todoist', 'todoist.com'), ('notion', 'mcp.notion.com')]:
            with self.subTest(account=account):
                with patch('promotheus.mcp_connections._post', return_value={
                    'client_id': 'registered-id', 'client_secret': 'private-registration-secret',
                }):
                    page = self.client.post(f'/agent/accounts/{account}/connect', data={'csrf': self.csrf()})
                target = urlsplit(self.oauth_target(page))
                query = parse_qs(target.query)
                self.assertEqual(target.hostname, hostname)
                self.assertEqual(query['client_id'], ['registered-id'])
                self.assertEqual(query['code_challenge_method'], ['S256'])
                self.assertNotIn(b'private-registration-secret', page.data)

    def test_apify_connects_with_full_access_and_enables_the_tool_catalog(self):
        self.login()
        self.assertIn(b'Sign in to Apify', self.client.get('/connections?account=apify').data)
        callback = '/agent/oauth/apify/callback'
        resource = 'https://mcp.apify.com'
        with patch('promotheus.mcp_connections._post', side_effect=[
            {'client_id': 'registered-id', 'client_secret': 'private-apify-secret'},
            {'access_token': 'private-apify-token', 'refresh_token': 'private-apify-refresh', 'expires_in': 3600},
        ]) as post:
            page = self.client.post('/agent/accounts/apify/connect', data={'csrf': self.csrf()})
            target = urlsplit(self.oauth_target(page))
            query = parse_qs(target.query)
            self.assertEqual(target.hostname, 'console.apify.com')
            self.assertEqual(query['resource'], [resource])
            self.assertEqual(query['scope'], ['full_api_access'])
            self.assertEqual(query['code_challenge_method'], ['S256'])
            self.assertNotIn(b'private-apify-secret', page.data)
            finished = self.client.get(callback, query_string={'state': query['state'][0], 'code': 'one-time'})
            self.assertEqual(finished.location, '/connections?tab=manage&account=apify')
        registration, exchange = post.call_args_list
        self.assertEqual(registration.args[0], 'https://console-backend.apify.com/oauth/apps')
        self.assertEqual(registration.kwargs['json']['scope'], 'full_api_access')
        self.assertEqual(exchange.args[0], 'https://console-backend.apify.com/oauth/apps/token')
        self.assertEqual(exchange.kwargs['data']['resource'], resource)
        self.assertEqual(exchange.kwargs['data']['redirect_uri'], 'https://promotheus.example.com' + callback)
        self.assertNotIn(b'private-apify-token', self.state.path.read_bytes())
        self.assertEqual(self.mcp.connected(), {'apify'})
        self.assertEqual(self.mcp.snapshot(), {})
        self.client.post('/agent/services/apify/allow', data={'csrf': self.csrf()})
        revision = self.mcp.snapshot()['apify']
        self.assertEqual(self.mcp.access_token('apify', revision), 'private-apify-token')

        selectors = parse_qs(urlsplit(SERVICES['apify'].url).query)['tools'][0].split(',')
        self.assertCountEqual(selectors, [
            'actors', 'docs', 'runs', 'storage', 'tasks', 'schedules', 'builds', 'versions', 'api', 'dev',
            'get-actor-list', 'delete-actor', 'apify/web-search', 'apify/web-fetch', 'apify/rag-web-browser',
        ])

    def test_apify_paid_calls_require_review_even_with_a_read_only_hint(self):
        annotations = types.ToolAnnotations(readOnlyHint=True)
        for name in ('call-actor', 'call-actor-task', 'call-actor-mcp-tool', 'send-server-actor-request',
                     'build-actor', 'apify.apify--web-fetch'):
            with self.subTest(name=name):
                self.assertTrue(requires_approval('apify', types.Tool(name=name, inputSchema={},
                                                                     annotations=annotations)))
        self.assertFalse(requires_approval('apify', types.Tool(name='search-actors', inputSchema={},
                                                              annotations=annotations)))
        self.assertTrue(requires_approval('apify', types.Tool(name='delete-actor', inputSchema={})))

    def test_spiral_sign_in_uses_its_oauth_resource_and_requests_offline_access(self):
        self.login()
        self.assertIn(b'Sign in to Spiral', self.client.get('/connections?account=spiral').data)
        with patch('promotheus.mcp_connections._post', return_value={
            'client_id': 'spiral-id', 'client_secret': 'private-spiral-secret',
        }) as register:
            page = self.client.post('/agent/accounts/spiral/connect', data={'csrf': self.csrf()})
        target = urlsplit(self.oauth_target(page))
        query = parse_qs(target.query)
        self.assertEqual(target.hostname, 'clerk.writewithspiral.com')
        self.assertEqual(register.call_args.args[0], 'https://clerk.writewithspiral.com/oauth/register')
        self.assertEqual(query['resource'], ['https://api.writewithspiral.com/mcp'])
        self.assertIn('offline_access', query['scope'][0].split())
        self.assertNotIn(b'private-spiral-secret', page.data)

    def test_cora_validates_and_encrypts_the_token_and_exposes_mcp_tools(self):
        self.login()
        self.assertIn(b'Cora API token', self.client.get('/connections?account=cora').data)
        path = '/agent/accounts/cora/connect'
        token = 'private-cora-token'
        with patch('promotheus.mcp_connections.run_cora', side_effect=[
            SourceUnavailable('Cora rejected the connection.'), {'status': 'ok'},
        ]) as verify:
            form = {'csrf': self.csrf(), 'api_token': token}
            rejected = self.client.post(path, data=form, follow_redirects=True)
            self.assertIn(b'Cora rejected the connection.', rejected.data)
            self.assertEqual(self.mcp.connected(), set())
            response = self.client.post(path, data=form)
        verify.assert_called_with(token, 'whoami', '--format', 'json')
        self.assertEqual(response.location, '/connections?tab=manage&account=cora')
        self.assertNotIn(token.encode(), self.state.path.read_bytes())
        self.assertEqual(self.mcp.snapshot(), {})
        self.mcp.set_enabled(True)
        self.client.post('/agent/services/cora/allow', data={'csrf': self.csrf()})
        revision = self.mcp.snapshot()['cora']
        self.assertEqual(self.mcp.access_token('cora', revision), token)

        async def discover():
            async with CoraServer(self.mcp, revision, token) as server:
                tools = {tool.name: tool for tool in await server.list_tools()}
                self.assertTrue({'search_email', 'get_thread', 'get_latest_brief'} <= tools.keys())
                self.assertFalse(requires_approval('cora', tools['search_email']))
                self.mcp.set_access('cora', False)
                with self.assertRaisesRegex(SourceUnavailable, 'Access changed'):
                    await server.call_tool('search_email', {'query': 'receipt'})

        asyncio.run(discover())

    def test_write_approval_is_one_time_and_revoked_when_access_changes(self):
        self.mcp.set_enabled(True)
        agent = SlackAgent(self.settings, self.mcp, 'https://promotheus.example.com')
        record = {'channel': 'DTEST', 'thread': '1.0', 'access': {}}
        approval = self.mcp.stash('approval', record)
        self.assertIn('Declined', agent.decide(approval, False)[2].text)
        with self.assertRaisesRegex(SourceUnavailable, 'already used'):
            agent.decide(approval, True)
        approval = self.mcp.stash('approval', record)
        self.mcp.set_access('notion', False)
        with self.assertRaisesRegex(SourceUnavailable, 'expired'):
            agent.decide(approval, True)
        self.assertTrue(requires_approval('calendar', SimpleNamespace(name='create_event', annotations=None)))
        self.assertFalse(requires_approval('calendar', SimpleNamespace(name='calendar.list_events', annotations=None)))
        self.assertTrue(requires_approval('notion', SimpleNamespace(name='unknown-new-tool', annotations=None)))

    def test_google_review_uses_the_provider_bound_confirmation(self):
        approval = types.InputRequiredResult.model_validate({
            'resultType': 'input_required', 'requestState': 'opaque',
            'inputRequests': {'review': {'method': 'elicitation/create', 'params': {
                'mode': 'form', 'message': 'Create a calendar event?', 'requestedSchema': {
                    'type': 'object', 'properties': {'approval_choice': {'type': 'string',
                                                                        'enum': ['ALLOW_ONCE', 'DENY_ONCE']}},
                },
            }}},
        })
        self.assertEqual(google_review(approval), {'request_key': 'review', 'request_state': 'opaque',
                                                  'field': 'approval_choice', 'message': 'Create a calendar event?'})

    def test_a_provider_that_rejects_tool_listing_does_not_block_other_apps(self):
        self.mcp.set_enabled(True)
        settings = replace(self.settings, openai_api_key='fixture-key')
        agent = SlackAgent(settings, self.mcp, 'https://promotheus.example.com')
        denied = SimpleNamespace(name='calendar', list_tools=AsyncMock(side_effect=ValueError('HTTP 401')))
        ready = SimpleNamespace(name='todoist', list_tools=AsyncMock(return_value=[object()]))
        with (
            patch('promotheus.agent.MCPServerManager') as manager,
            patch('promotheus.agent.Runner.run', new_callable=AsyncMock) as run,
            self.assertLogs('promotheus.agent', level='WARNING'),
        ):
            manager.return_value.__aenter__.return_value.active_servers = [denied, ready]
            run.return_value = SimpleNamespace(interruptions=[], final_output='Todoist worked.')
            reply = asyncio.run(agent._run('Check both apps', [], 'DTEST', '1.0'))
        self.assertEqual(reply.text, 'Todoist worked.')
        sdk_agent = run.call_args.args[0]
        self.assertEqual(sdk_agent.mcp_servers, [ready])
        self.assertIn('Calendar (provider rejected authorization (401))', sdk_agent.instructions)

    def test_saved_brief_matches_the_scheduled_message_and_preserves_its_delivery_slot(self):
        self.mcp.set_enabled(True)
        settings = replace(self.settings, openai_api_key='fixture-key')
        agent = SlackAgent(settings, self.mcp, 'https://promotheus.example.com', brief_connections=self.store)
        slack = Mock(spec=WebClient)
        slack.conversations_open.return_value = {'channel': {'id': 'DTEST'}}
        slack.chat_postMessage.return_value = {'ts': '1.2'}
        report = '*Daily brief*\n<https://calendar.google.com/event?eid=demo|Planning &amp; review>'
        message = 'run my morning brief now'

        async def invoke_routine(sdk_agent, run_input, **_kwargs):
            self.assertEqual(run_input[-1], {'role': 'user', 'content': message})
            tool = next(tool for tool in sdk_agent.tools if tool.name == 'run_saved_routine')
            self.assertIn(tool.name, sdk_agent.tool_use_behavior['stop_at_tool_names'])
            args = '{"routine_id":"morning_brief"}'
            context = ToolContext(context=None, tool_name=tool.name, tool_call_id='call_demo', tool_arguments=args)
            output = await tool.on_invoke_tool(context, args)
            return SimpleNamespace(interruptions=[], final_output=output)

        day = datetime.now(settings.timezone).date()
        with (
            patch('promotheus.agent.Runner.run', side_effect=invoke_routine),
            patch('promotheus.routines.build_brief', return_value=report) as build,
        ):
            handle_dm({'channel_type': 'im', 'user': 'UOWNER', 'channel': 'DTEST',
                       'ts': '1.0', 'text': message}, slack, settings, self.state, agent=agent)
            self.assertEqual(self.state.brief_history(), [])
            scheduled_tick(slack, settings, self.state,
                           datetime.combine(day, settings.brief_time, settings.timezone), self.store)

        self.assertEqual(build.call_count, 2)
        for call in build.call_args_list:
            self.assertEqual(call.args, (settings, day))
            self.assertIs(call.kwargs['connections'], self.store)
        manual, scheduled = [call.kwargs for call in slack.chat_postMessage.call_args_list]
        self.assertEqual(manual['text'], report)
        self.assertEqual(scheduled['text'], report)
        self.assertEqual(manual['thread_ts'], '1.0')
        self.assertNotIn('thread_ts', scheduled)

    def test_web_review_requires_owner_and_shares_one_time_state_with_slack(self):
        self.mcp.set_enabled(True)
        reply = self.agent._approval({'channel': 'DTEST', 'thread': '1.0', 'access': {}},
                                     'Create task?', '</textarea><script>', 900)
        target = urlsplit(reply.review_url).path
        self.assertEqual(self.client.get(target).location, '/login')
        self.login()
        form = self.client.get(target)
        self.assertNotIn(b'</textarea><script>', form.data)
        self.assertIn(b'&lt;/textarea&gt;&lt;script&gt;', form.data)
        self.assertEqual(self.client.post(target, data={'decision': 'decline'}).status_code, 400)
        with patch('promotheus.dashboard.post_agent_reply') as slack:
            result = self.client.post(target, data={'csrf': self.csrf(target), 'decision': 'decline'})
            self.assertIn(b'Declined', result.data)
            self.assertEqual(slack.call_args.args[1:3], ('DTEST', '1.0'))
        with self.assertRaises(SourceUnavailable):
            self.agent.decide(reply.approval, True)

    def test_dm_uses_agent_history_and_displays_approval_buttons(self):
        client = Mock(spec=WebClient)
        client.chat_postMessage.return_value = {'ts': '1.4'}
        client.conversations_replies.return_value = {'messages': [
            {'ts': '1.0', 'user': 'UOWNER', 'text': 'Find the release notes'},
            {'ts': '1.1', 'bot_id': 'BTEST', 'text': 'The checklist is in Notion.'},
            {'ts': '1.2', 'user': 'UNRELATED', 'text': 'Unrelated'},
            {'ts': '1.3', 'user': 'UOWNER', 'text': 'Add a release item.'},
        ]}
        agent = Mock(spec=SlackAgent)
        agent.connections = self.mcp
        agent.answer.return_value = AgentReply('Add the proposed task?', 'opaque-one-time-id')
        self.mcp.set_enabled(True)
        event = {'channel_type': 'im', 'channel': 'DTEST', 'user': 'UOWNER', 'ts': '1.3',
                 'thread_ts': '1.0', 'text': 'Add a release item.'}
        handle_dm(event, client, self.settings, self.state, agent=agent)
        agent.answer.assert_called_once_with(event['text'], [
            {'role': 'user', 'content': 'Find the release notes'},
            {'role': 'assistant', 'content': 'The checklist is in Notion.'},
        ], 'DTEST', '1.0')
        message = client.chat_postMessage.call_args.kwargs
        self.assertEqual(message['thread_ts'], '1.0')
        self.assertEqual(message['blocks'][1]['elements'][0]['action_id'], 'agent_approve')

    def test_dm_recovers_delivered_replies_after_restart_when_slack_history_fails(self):
        self.mcp.set_enabled(True)
        client = Mock(spec=WebClient)
        client.chat_postMessage.return_value = {'ts': '1.1'}
        agent = Mock(spec=SlackAgent, connections=self.mcp)
        agent.answer.return_value = AgentReply('I found the architecture notes in a private Notion page.')
        event = {'channel_type': 'im', 'channel': 'DTEST', 'user': 'UOWNER', 'ts': '1.0',
                 'text': 'Find the architecture notes.'}
        handle_dm(event, client, self.settings, self.state, agent=agent)

        restarted = Mock(spec=SlackAgent, connections=MCPConnections(self.store))
        restarted.answer.return_value = AgentReply('Here is the revised summary.')
        client.conversations_replies.side_effect = OSError('Slack history unavailable')
        client.chat_postMessage.return_value = {'ts': '1.3'}
        followup = {**event, 'thread_ts': '1.0', 'ts': '1.2', 'text': 'Summarize the second section.'}
        handle_dm(followup, client, self.settings, self.state, agent=restarted)

        restarted.answer.assert_called_once_with(followup['text'], [
            {'role': 'user', 'content': event['text']},
            {'role': 'assistant', 'content': agent.answer.return_value.text},
        ], 'DTEST', '1.0')
        data = self.state.path.read_bytes()
        self.assertNotIn(event['text'].encode(), data)
        self.assertNotIn(agent.answer.return_value.text.encode(), data)

    def test_dm_with_uncertain_delivery_preserves_only_the_owner_message(self):
        self.mcp.set_enabled(True)
        client = Mock(spec=WebClient)
        client.chat_postMessage.side_effect = TimeoutError()
        agent = Mock(spec=SlackAgent, connections=self.mcp)
        agent.answer.return_value = AgentReply('This post could be missing.')
        event = {'channel_type': 'im', 'channel': 'DTEST', 'user': 'UOWNER', 'ts': '1.0',
                 'text': 'Check the release notes.'}
        handle_dm(event, client, self.settings, self.state, agent=agent)

        self.assertEqual(self.mcp.remembered_thread('DTEST', '1.0', '1.2'), [
            {'role': 'user', 'content': event['text']},
        ])
        self.assertEqual(self.mcp.remembered_thread('DOTHER', '1.0', '1.2'), [])

    def test_long_thread_preserves_original_and_checkpoint_after_restart(self):
        self.mcp.set_enabled(True)
        settings = replace(self.settings, openai_api_key='fixture-key')
        slack = Mock(spec=WebClient)
        slack.chat_postMessage.return_value = {'ts': '99.1'}
        original = 'Review the release architecture using GitHub. ' + 'x' * 3400 + ' Preserve API compatibility.'
        slack.conversations_replies.return_value = {'messages': [
            {'ts': '1.0', 'text': original, 'user': 'UOWNER'},
            *({'ts': f'{n}.0', 'text': f'Follow-up {n}', 'user': 'UOWNER'} for n in range(2, 40)),
        ]}

        async def first_run(sdk_agent, inputs, **_kwargs):
            self.assertTrue(any(original in item['content'] for item in inputs))
            tool = next(tool for tool in sdk_agent.tools if tool.name == 'save_task_checkpoint')
            args = '{"checkpoint":"Review PR 42 in example/repo. Keep API compatibility."}'
            context = ToolContext(context=None, tool_name=tool.name, tool_call_id='call_checkpoint', tool_arguments=args)
            await tool.on_invoke_tool(context, args)
            return SimpleNamespace(interruptions=[], final_output='Ready.')

        agent = SlackAgent(settings, self.mcp, 'https://promotheus.example.com')
        event = {'channel_type': 'im', 'channel': 'DTEST', 'user': 'UOWNER', 'thread_ts': '1.0'}
        with patch('promotheus.agent.Runner.run', side_effect=first_run):
            handle_dm({**event, 'ts': '40.0', 'text': 'Use the release branch.'}, slack, settings, self.state, agent=agent)
        slack.assistant_threads_setStatus.assert_any_call(
            channel_id='DTEST', thread_ts='1.0', status='is reading your request…',
        )
        slack.assistant_threads_setStatus.assert_called_with(channel_id='DTEST', thread_ts='1.0', status='')
        self.assertNotIn(b'Keep API compatibility', self.state.path.read_bytes())

        reloaded = SlackAgent(settings, MCPConnections(self.store), 'https://promotheus.example.com')
        with patch('promotheus.agent.Runner.run', new_callable=AsyncMock) as run:
            run.return_value = SimpleNamespace(interruptions=[], final_output='Updated.')
            reloaded.answer('Also include deployment risks.', [], 'DTEST', '1.0')
        restored = run.call_args.args[1][0]['content']
        self.assertIn('Preserve API compatibility', restored)
        self.assertIn('Use the release branch', restored)
        self.assertIn('Review PR 42 in example/repo', restored)

    def test_approved_routine_appears_in_dashboard_and_preview_stays_private(self):
        from promotheus.bot import agent_routines_tick

        self.login()
        self.mcp.set_enabled(True)
        settings = replace(self.settings, openai_api_key='fixture-key')
        agent = SlackAgent(settings, self.mcp, 'https://promotheus.example.com')
        args = ('{"name":"PR review digest","instructions":"Summarize open PR findings and architectural risks.",'
                '"days":[0,1,2,3,4,5,6],"start":"05:00","deadline":"08:00","timezone":"Asia/Kolkata",'
                '"destination":"CPROJECT99","routine_id":""}')

        async def propose(sdk_agent, _inputs, **_kwargs):
            tool = next(tool for tool in sdk_agent.tools if tool.name == 'propose_routine')
            context = ToolContext(context=None, tool_name=tool.name, tool_call_id='call_propose', tool_arguments=args)
            output = await tool.on_invoke_tool(context, args)
            return SimpleNamespace(interruptions=[], final_output=output)

        with patch('promotheus.agent.Runner.run', side_effect=propose):
            first = agent.answer('Schedule my PR review digest.', [], 'DTEST', '1.0')
            revised = agent.answer('Keep it daily.', [], 'DTEST', '1.0')
        self.assertEqual(self.mcp.routines.list(), [])
        with self.assertRaises(SourceUnavailable):
            agent.decide(first.approval, True)
        _, _, result = agent.decide(revised.approval, True)
        routine = self.mcp.routines.list()[0]
        self.assertIn('/automations/' + routine.id, result.text)
        path = '/automations/' + routine.id
        self.assertIn(b'PR review digest', self.client.get('/automations').data)
        self.assertIn(b'Summarize open PR findings', self.client.get(path).data)
        self.assertTrue(self.mcp.routines.enqueue(routine, 'preview-request'))
        slack = Mock(spec=WebClient)
        slack.conversations_open.return_value = {'channel': {'id': 'DTEST'}}
        slack.chat_postMessage.return_value = {'ts': '2.2'}
        outside_window = datetime(2026, 12, 2, 10, tzinfo=settings.timezone)
        during_window = datetime(2026, 12, 3, 5, tzinfo=settings.timezone)
        with patch.object(agent, 'run_routine', return_value=AgentReply('Draft findings.')) as render:
            agent_routines_tick(slack, settings, self.state, agent, outside_window)
            self.assertEqual(slack.chat_postMessage.call_args.kwargs['channel'], 'DTEST')
            agent_routines_tick(slack, settings, self.state, agent, during_window)
            self.assertEqual(slack.chat_postMessage.call_args.kwargs['channel'], 'CPROJECT99')
            agent_routines_tick(slack, settings, self.state, agent, during_window)
            self.assertEqual(render.call_count, 2)
