from datetime import time
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import httpx2

from promotheus import mcp_registry, mcp_registry_oauth
from promotheus.config import Settings
from promotheus.connections import ConnectionStore
from promotheus.dashboard import create_dashboard
from promotheus.mcp_connections import MCPConnections
from promotheus.sources import SourceUnavailable
from promotheus.state import State


SERVER = 'io.github.example/tools'
ENDPOINT = 'https://tools.example.com/mcp'
REMOTE = {'key': 'custom_test', 'name': SERVER, 'title': 'Research tools', 'description': 'Search a source',
          'index': 0, 'url': ENDPOINT, 'header': 'X-API-Key', 'prefix': '', 'oauth': True}
RECORD = {
    'server': {'name': SERVER, 'title': REMOTE['title'], 'remotes': [
        {'type': 'streamable-http', 'url': ENDPOINT, 'headers': [{'name': 'X-API-Key', 'isSecret': True}]},
        {'type': 'streamable-http', 'url': 'https://{tenant}.example.com/mcp'},
        {'type': 'streamable-http', 'url': 'https://127.0.0.1/mcp'},
    ]},
    '_meta': {mcp_registry.OFFICIAL: {'status': 'active'}},
}


class RegistryTests(TestCase):
    def test_search_and_exact_lookup_use_latest_supported_remote(self):
        with patch.object(mcp_registry, 'fetch', side_effect=[
            (200, {}, {'servers': [RECORD], 'metadata': {'nextCursor': 'next-page'}}),
            (200, {}, RECORD),
        ]) as fetch:
            entries, cursor = mcp_registry.search('example')
            selection = mcp_registry.select(SERVER, 0)
        self.assertEqual(cursor, 'next-page')
        self.assertEqual([item['index'] for item in entries[0]['remotes']], [0])
        self.assertEqual(selection['url'], ENDPOINT)
        self.assertEqual(selection['header'], 'X-API-Key')
        self.assertEqual(fetch.call_args_list[0].kwargs['params']['version'], 'latest')
        self.assertIn('io.github.example%2Ftools/versions/latest', fetch.call_args.args[0])

    def test_transport_rejects_private_dns_and_preserves_tls_hostname(self):
        with (
            patch.object(mcp_registry.socket, 'getaddrinfo', return_value=[(None, None, None, '', ('127.0.0.1', 443))]),
            patch.object(httpx2.HTTPTransport, 'handle_request') as send,
        ):
            with self.assertRaises(httpx2.ConnectError):
                mcp_registry.PublicTransport(ENDPOINT).handle_request(httpx2.Request('GET', ENDPOINT))
        send.assert_not_called()

        def check(_transport, request):
            self.assertEqual(request.url.host, '1.1.1.1')
            self.assertEqual(request.headers['Host'], 'tools.example.com')
            self.assertEqual(request.extensions['sni_hostname'], 'tools.example.com')
            return httpx2.Response(307, headers={'Location': 'https://other.example.com'})

        with (
            patch.object(mcp_registry, 'public_address', return_value='1.1.1.1'),
            patch.object(httpx2.HTTPTransport, 'handle_request', autospec=True, side_effect=check) as send,
        ):
            status, _, _ = mcp_registry.fetch(ENDPOINT)
        self.assertEqual(status, 307)
        send.assert_called_once()

    def test_oauth_pkce_registration_and_exchange(self):
        issuer = 'https://auth.example.com'
        callback = 'https://dashboard.example.com/connections/custom/oauth/callback'
        with (
            patch.object(mcp_registry_oauth, 'public_address', return_value='1.1.1.1'),
            patch.object(mcp_registry_oauth, 'fetch', side_effect=[
                (401, {'WWW-Authenticate': 'Bearer scope="search.read"'}, None),
                (200, {}, {'resource': ENDPOINT, 'authorization_servers': [issuer]}),
                (200, {}, {'issuer': issuer, 'authorization_endpoint': issuer + '/authorize',
                           'token_endpoint': issuer + '/token', 'registration_endpoint': issuer + '/register',
                           'code_challenge_methods_supported': ['S256'],
                           'token_endpoint_auth_methods_supported': ['none']}),
                (201, {}, {'client_id': 'test-client'}),
                (200, {}, {'token_type': 'Bearer', 'access_token': 'example-oauth-token',
                           'refresh_token': 'example-refresh-token', 'expires_in': 3600}),
            ]) as fetch,
        ):
            target, oauth = mcp_registry_oauth.start(REMOTE, callback, 'oauth-state', '', '')
            credentials = mcp_registry_oauth.exchange(oauth, code='oauth-code')
        query = parse_qs(urlsplit(target).query)
        self.assertEqual(query['code_challenge_method'], ['S256'])
        self.assertEqual(query['scope'], ['search.read'])
        self.assertEqual(query['state'], ['oauth-state'])
        self.assertEqual(query['resource'], [ENDPOINT])
        self.assertEqual(fetch.call_args.kwargs['data']['code_verifier'], oauth['verifier'])
        self.assertNotIn('verifier', credentials['oauth'])
        self.assertEqual(credentials['refresh_token'], 'example-refresh-token')


class RegistryDashboardTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        folder = Path(directory.name)
        settings = Settings(ZoneInfo('Asia/Kolkata'), time(9), frozenset(range(7)), 'primary',
                            folder / 'google.json', '', folder / 'state.db', '', '', '')
        self.path = settings.state_db
        self.store = ConnectionStore(State(self.path), 'registry-test-connection-key')
        self.mcp = MCPConnections(self.store)
        self.client = create_dashboard(settings, self.store, '', secure=False, mcp=self.mcp,
                                       dashboard_url='https://dashboard.example.com').test_client()

    def sign_in(self):
        with self.client.session_transaction() as browser:
            browser['owner'] = True
            browser['csrf'] = 'fixture-csrf'

    def select(self):
        with patch.object(mcp_registry, 'select', return_value=REMOTE):
            page = self.client.get('/connections/custom/setup', query_string={'server': SERVER, 'remote': 0})
        self.assertIn(b'Connect with OAuth', page.data)
        self.assertIn(ENDPOINT.encode(), page.data)
        return re.search(rb'name="selection" value="([^"]+)"', page.data)[1].decode()

    def test_api_key_is_saved_after_tool_check_with_separate_slack_access(self):
        self.assertEqual(self.client.get('/connections/custom').location, '/login')
        self.sign_in()
        self.assertIn(b'Add custom MCP', self.client.get('/connections').data)
        selection = self.select()
        payload = {'csrf': 'fixture-csrf', 'selection': selection, 'method': 'api_key', 'api_key': 'example-secret'}
        with patch.object(mcp_registry, 'verify', new_callable=AsyncMock) as verify:
            response = self.client.post('/connections/custom/connect', data=payload)
            verify.assert_awaited_once_with(REMOTE, 'example-secret', oauth=False)
            verify.side_effect = SourceUnavailable('tool check failed')
            self.client.post('/connections/custom/connect', data={**payload, 'api_key': 'failed-key'})
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(REMOTE['key'], self.mcp.snapshot())
        self.assertIn(b'Research tools', self.client.get('/connections?tab=manage').data)
        self.assertEqual(self.client.post(response.location + '/allow', data={'csrf': 'fixture-csrf'}).status_code, 303)
        revision = self.mcp.snapshot()[REMOTE['key']]
        self.assertEqual(self.mcp.custom_runtime(REMOTE['key'], revision), (REMOTE, False))
        self.assertEqual(self.mcp.access_token(REMOTE['key'], revision), 'example-secret')
        self.assertNotIn(b'example-secret', self.path.read_bytes())
        self.client.post(response.location + '/disconnect', data={'csrf': 'fixture-csrf'})
        self.assertIsNone(self.mcp.custom_remote(REMOTE['key']))
        with self.assertRaises(SourceUnavailable):
            self.mcp.access_token(REMOTE['key'], revision)

    def test_oauth_callback_requires_matching_state_and_can_only_be_used_once(self):
        self.sign_in()
        selection = self.select()
        path = '/connections/custom/oauth/callback'
        with (
            patch.object(mcp_registry_oauth, 'start', return_value=(
                'https://auth.example.com/authorize', {'callback': 'https://dashboard.example.com' + path},
            )),
            patch.object(mcp_registry_oauth, 'exchange', return_value={
                'access_token': 'example-oauth-token', 'expires': None, 'oauth': {},
            }) as exchange,
            patch.object(mcp_registry, 'verify', new_callable=AsyncMock) as verify,
        ):
            response = self.client.post('/connections/custom/connect', data={
                'csrf': 'fixture-csrf', 'selection': selection, 'method': 'oauth',
            })
            self.assertIn(b'https://auth.example.com/authorize', response.data)
            with self.client.session_transaction() as browser:
                pending = browser['custom_mcp_oauth']['state']
            self.assertEqual(self.client.get(path, query_string={'state': 'bogus', 'code': 'grant'}).status_code, 400)
            self.assertEqual(self.client.get(path, query_string={'state': pending, 'code': 'grant'}).status_code, 303)
            self.assertEqual(self.client.get(path, query_string={'state': pending, 'code': 'grant'}).status_code, 400)
        exchange.assert_called_once()
        verify.assert_awaited_once_with(REMOTE, 'example-oauth-token', oauth=True)
