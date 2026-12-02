import asyncio
from datetime import time
from html import unescape
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from agents.mcp import MCPServerStreamableHttp

from promotheus import github_oauth
from promotheus.agent import ConnectedServer
from promotheus.config import Settings
from promotheus.connections import ConnectionStore
from promotheus.dashboard import create_dashboard
from promotheus.mcp_connections import MCPConnections
from promotheus.sources import SourceUnavailable
from promotheus.state import State


ORIGIN = 'https://promotheus.example.com'
APP = {'id': 42, 'slug': 'promotheus-fixture', 'client_id': 'test-client', 'client_secret': 'test-app-secret',
       'origin': ORIGIN}
SELECTION = {'repositories': ['octocat/chosen'], 'settings': ['https://github.com/settings/installations/18'],
             'repository_selection': 'selected'}


class GitHubOAuthTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        self.settings = Settings(ZoneInfo('Asia/Kolkata'), time(9), frozenset(range(7)), 'primary',
                                 folder / 'test.json', '', folder / 'state.sqlite', '', '', '')
        self.state = State(self.settings.state_db)
        self.store = ConnectionStore(self.state, 'test-encryption-key')
        self.mcp = MCPConnections(self.store)
        self.client = create_dashboard(self.settings, self.store, '', secure=False, mcp=self.mcp,
                                       dashboard_url=ORIGIN).test_client()

    def test_manifest_and_oauth_flow_is_bound_to_the_owner_and_selects_repositories(self):
        detail = '/connections?tab=manage&account=github'
        self.assertEqual(self.client.get(detail).location, '/login')
        with self.client.session_transaction() as browser:
            browser['owner'] = True
            browser['csrf'] = 'fixture-csrf'
        self.assertIn(b'Install Promotheus on GitHub', self.client.get(detail).data)
        self.assertEqual(self.client.post('/agent/github/register').status_code, 400)
        page = self.client.post('/agent/github/register', data={'csrf': 'fixture-csrf'})
        self.assertEqual(page.status_code, 200)
        self.assertIn("form-action 'self' https://github.com", page.headers['Content-Security-Policy'])
        state = re.search(rb'apps/new\?state=([^"]+)', page.data)[1].decode()
        manifest = json.loads(unescape(re.search(rb'name="manifest" value="([^"]+)', page.data)[1].decode()))
        self.assertFalse(manifest['public'])
        self.assertEqual(manifest['name'], 'Promotheus for Slack')
        self.assertFalse(manifest['hook_attributes']['active'])
        self.assertEqual(manifest['default_permissions']['contents'], 'write')
        self.assertEqual(manifest['default_permissions']['pull_requests'], 'write')
        self.assertEqual(manifest['callback_urls'], [ORIGIN + '/agent/github/oauth/callback'])
        registration = '/agent/github/registered'
        with patch.object(github_oauth, 'register_app', return_value=APP) as register:
            self.assertEqual(self.client.get(registration, query_string={'state': 'bogus', 'code': 'test'}).status_code, 400)
            install = self.client.get(registration, query_string={'state': state, 'code': 'test'})
            self.assertEqual(install.status_code, 200)
        register.assert_called_once_with('test', ORIGIN)
        install_state = re.search(rb'/apps/promotheus-fixture/installations/new\?state=([^"]+)', install.data)[1].decode()
        self.assertNotIn(b'test-app-secret', self.state.path.read_bytes())
        self.assertIn(b'Install Promotheus on GitHub', self.client.get(detail).data)
        self.assertNotIn('https://github.com', self.client.get(detail).headers['Content-Security-Policy'])
        self.assertIsNone(self.mcp._credentials('github'))

        callback = '/agent/github/oauth/callback'
        with patch.object(github_oauth, '_discover', return_value={
            'authorize': 'https://github.com/login/oauth/authorize', 'token': github_oauth.TOKEN_URL,
        }):
            self.assertEqual(self.client.get('/agent/github/installed', query_string={'state': 'wrong'}).status_code, 400)
            installed = {'state': install_state, 'installation_id': '18', 'setup_action': 'install'}
            oauth = self.client.get('/agent/github/installed', query_string=installed)
            self.assertEqual(oauth.status_code, 200)
            self.assertEqual(self.client.get('/agent/github/installed', query_string=installed).status_code, 400)
        href = unescape(re.search(rb'id="oauth-continue" href="([^"]+)', oauth.data)[1].decode())
        query = parse_qs(urlsplit(href).query)
        self.assertEqual(query['scope'], ['offline_access'])
        self.assertEqual(query['code_challenge_method'], ['S256'])
        self.assertEqual(query['redirect_uri'], [ORIGIN + callback])
        incoming = {'state': query['state'][0], 'code': 'github-code'}
        with (
            patch.object(github_oauth, 'exchange', return_value={
                'access_token': 'ghu_test-session', 'refresh_token': 'ghr_test-session', 'expires': None,
            }) as exchange,
            patch.object(github_oauth, 'user_login', return_value='octocat'),
            patch.object(github_oauth, 'authorized_repositories',
                         return_value={**SELECTION, 'repository_selection': 'all'}) as repos,
            patch('promotheus.mcp_connections._verify_remote_token', new_callable=AsyncMock) as mcp_probe,
        ):
            self.assertEqual(self.client.get(callback, query_string=incoming).status_code, 303)
            self.assertEqual(self.client.get(callback, query_string=incoming).status_code, 400)
        self.assertEqual(len(exchange.call_args.kwargs['code_verifier']), 64)
        repos.assert_called_once_with('ghu_test-session', APP['id'])
        mcp_probe.assert_awaited_once_with('github', 'ghu_test-session', github_app=True)
        self.assertIn(b'octocat/chosen', self.client.get(detail).data)
        self.assertIn(b'All repositories</strong> is enabled on GitHub.', self.client.get(detail).data)
        self.assertNotIn(b'ghr_test-session', self.state.path.read_bytes())
        self.assertNotIn('github', self.mcp.snapshot())
        refreshed = {**SELECTION, 'repositories': ['octocat/updated']}
        with patch.object(github_oauth, 'authorized_repositories', return_value=refreshed):
            response = self.client.post('/agent/github/repositories', data={'csrf': 'fixture-csrf'})
        self.assertEqual(response.status_code, 303)
        self.assertIn(b'octocat/updated', self.client.get(detail).data)
        self.assertNotIn('github', self.mcp.snapshot())

    def test_both_installation_modes_use_the_authenticated_repository_list(self):
        for mode in ('all', 'selected'):
            installation = {'app_id': APP['id'], 'id': 18, 'repository_selection': mode}
            with self.subTest(mode=mode), patch.object(github_oauth, '_request', side_effect=[
                {'installations': [installation, {**installation, 'app_id': 99, 'id': 30}]},
                {'repositories': [{'full_name': 'octocat/chosen'}]},
            ]) as api:
                self.assertEqual(github_oauth.authorized_repositories('ghu_fixture', APP['id']),
                                 {**SELECTION, 'repository_selection': mode})
                self.assertEqual(api.call_count, 2)
                self.assertTrue(api.call_args.args[1].endswith('/user/installations/18/repositories'))

    def test_expired_credentials_rotate_without_losing_oauth_repository_scope(self):
        self.mcp.save_github_app(APP)
        self.mcp._save_credentials('github', {
            'access_token': 'ghu_stale', 'refresh_token': 'ghr_stale', 'expires': 0,
            'github_app': APP['id'], 'login': 'octocat', **SELECTION,
        })
        self.mcp.set_access('github', True)
        revision = self.mcp.snapshot()['github']
        with patch.object(github_oauth, 'exchange', return_value={
            'access_token': 'ghu_new', 'refresh_token': 'ghr_new', 'expires': 9999999999,
        }) as exchange:
            self.assertEqual(self.mcp.access_token('github', revision), 'ghu_new')
            self.assertEqual(self.mcp.access_token('github', revision), 'ghu_new')
        exchange.assert_called_once_with(APP, grant_type='refresh_token', refresh_token='ghr_stale')
        with patch.object(github_oauth, 'authorized_repositories', return_value=SELECTION) as selection:
            self.assertEqual(self.mcp.github_scope('ghu_new', revision), frozenset({'octocat/chosen'}))
        selection.assert_called_once_with('ghu_new', APP['id'])

    def test_github_mcp_tools_cannot_read_or_write_outside_the_authorized_repositories(self):
        target = {'properties': {'owner': {}, 'repo': {}}}
        tools = [SimpleNamespace(name='pull_request_read', input_schema=target),
                 SimpleNamespace(name='fork_repository', input_schema=target),
                 SimpleNamespace(name='search_code', input_schema={'properties': {'query': {}}})]
        remote = ConnectedServer(self.mcp, 'github', 'revision', 'ghu_fixture', {},
                                 github_repos=frozenset({'octocat/chosen'}))
        with (
            patch.object(remote, 'check_access'),
            patch.object(MCPServerStreamableHttp, 'list_tools', new_callable=AsyncMock, return_value=tools),
            patch.object(MCPServerStreamableHttp, 'call_tool', new_callable=AsyncMock) as invoke,
        ):
            self.assertEqual(asyncio.run(remote.list_tools()), [tools[0]])
            with self.assertRaises(SourceUnavailable):
                asyncio.run(remote.call_tool('pull_request_read', {'owner': 'octocat', 'repo': 'other'}))
            with self.assertRaises(SourceUnavailable):
                asyncio.run(remote.call_tool('search_code', {'query': 'org:octocat'}))
            with self.assertRaises(SourceUnavailable):
                asyncio.run(remote.call_tool('create_pull_request', {
                    'owner': 'octocat', 'repo': 'chosen', 'head': 'other:private-fork',
                }))
            asyncio.run(remote.call_tool('pull_request_read', {'owner': 'Octocat', 'repo': 'Chosen'}))
        invoke.assert_awaited_once()

    def test_return_without_install_state_offers_oauth_and_keeps_failure_visible(self):
        self.mcp.save_github_app(APP)
        with self.client.session_transaction() as browser:
            browser['owner'] = True
            browser['csrf'] = 'fixture-csrf'
        page = self.client.get('/agent/github/installed?installation_id=18', follow_redirects=True)
        self.assertIn(b'Finish GitHub sign-in', page.data)
        self.assertIn(b'App registered', page.data)
        with patch.object(github_oauth, '_discover', return_value={
            'authorize': 'https://github.com/login/oauth/authorize', 'token': github_oauth.TOKEN_URL,
        }):
            self.client.post('/agent/github/sign-in', data={'csrf': 'fixture-csrf'})
        detail = '/connections?tab=manage&account=github'
        self.assertIn(b'Awaiting GitHub authorization', self.client.get(detail).data)
        with self.client.session_transaction() as browser:
            state = browser['github_oauth_state']
        error = 'Install the GitHub App on your account and grant access to at least one repository.'
        with patch.object(self.mcp, 'finish_github', side_effect=SourceUnavailable(error)):
            page = self.client.get('/agent/github/oauth/callback', query_string={'code': 'fixture', 'state': state},
                                   follow_redirects=True)
        self.assertIn(b'Action needed', page.data)
        self.assertIn(error.encode(), self.client.get(detail).data)
        self.assertIn(b'Action needed', self.client.get('/connections').data)
        self.assertIsNone(self.mcp._credentials('github'))
