import io
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from promotheus.config import Settings
from promotheus.connections import ConnectionStore
from promotheus.dashboard import create_dashboard
from promotheus.mcp_connections import ACCOUNTS, MCPConnections, mcp_headers
from promotheus.sources import SourceUnavailable
from promotheus.state import State


class CatalogProvidersTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'state.sqlite'
        self.mcp = MCPConnections(ConnectionStore(State(self.path), 'catalog-simulated-encryption-key'))

    def test_monologue_uses_notes_read_oauth(self):
        provider = ACCOUNTS['monologue']
        callback = 'https://app.example.com/agent/oauth/monologue/callback'
        with patch('promotheus.mcp_connections._post', side_effect=[
            {'client_id': 'test-id', 'client_secret': 'test-secret'},
            {'access_token': 'test-monologue-token', 'refresh_token': 'test-refresh', 'expires_in': 900},
        ]) as post:
            uri, state = self.mcp.start('monologue', callback)
            query = parse_qs(urlsplit(uri).query)
            self.assertEqual(post.call_args.args, (provider.register,))
            self.assertEqual(query['scope'], ['notes:read offline_access'])
            self.assertEqual(query['resource'], ['https://api.monologue.to/mcp'])
            self.assertEqual(query['code_challenge_method'], ['S256'])
            self.mcp.finish('monologue', state, 'test-code')
        self.mcp.set_access('monologue', True)
        revision = self.mcp.snapshot()['monologue']
        self.assertEqual(self.mcp.access_token('monologue', revision), 'test-monologue-token')
        self.assertNotIn(b'test-monologue-token', self.path.read_bytes())

    def test_spotify_signin_uses_pkce_without_a_client_secret(self):
        provider = ACCOUNTS['spotify']
        callback = 'https://app.example.com/agent/oauth/spotify/callback'
        uri, nonce = self.mcp.start('spotify', callback, 'test-client')
        query = parse_qs(urlsplit(uri).query)
        self.assertEqual(query['code_challenge_method'], ['S256'])
        self.assertNotIn('access_type', query)
        with (
            patch('promotheus.mcp_connections._post', return_value={
                'access_token': 'spotify-test-access', 'refresh_token': 'spotify-test-refresh',
                'expires_in': 3600, 'scope': ' '.join(provider.scopes),
            }) as post,
            patch('promotheus.spotify_mcp.validate_access') as validate,
        ):
            self.mcp.finish('spotify', nonce, 'spotify-test-code')
        self.assertIn('code_verifier', post.call_args.kwargs['data'])
        self.assertNotIn('client_secret', post.call_args.kwargs['data'])
        validate.assert_called_once_with('spotify-test-access')

    def test_spotify_import_checks_scopes_and_saves_rotated_credentials(self):
        scopes = ' '.join(ACCOUNTS['spotify'].scopes)
        raw = b'{"client_id":"testclient", "refresh_token":"spotify-original-refresh"}'
        with (
            patch('promotheus.mcp_connections._post', side_effect=[
                {'access_token': 'read-only-test', 'scope': 'playlist-read-private'},
                {'access_token': 'first-test-access', 'refresh_token': 'rotated-test-refresh', 'scope': scopes,
                 'expires_in': 1},
                {'access_token': 'refreshed-test-access', 'scope': scopes, 'expires_in': 3600},
            ]) as post,
            patch('promotheus.spotify_mcp.validate_access') as validate,
        ):
            with self.assertRaisesRegex(SourceUnavailable, 'playlist permissions'):
                self.mcp.import_spotify(raw)
            self.assertNotIn('spotify', self.mcp.connected())
            self.mcp.import_spotify(raw)
            validate.assert_called_once_with('first-test-access')
            self.assertNotIn('spotify', self.mcp.snapshot())
            self.mcp.set_access('spotify', True)
            self.assertEqual(self.mcp.access_token('spotify', self.mcp.snapshot()['spotify']), 'refreshed-test-access')
        self.assertEqual(post.call_args.kwargs['data'], {
            'client_id': 'testclient', 'grant_type': 'refresh_token', 'refresh_token': 'rotated-test-refresh',
        })
        self.assertNotIn(b'rotated-test-refresh', self.path.read_bytes())

    def test_spotify_upload_requires_dashboard_owner_and_csrf(self):
        settings = replace(Settings.load(), state_db=self.path)
        app = create_dashboard(settings, ConnectionStore(State(self.path), 'test'), 'test', secure=False,
                               mcp=self.mcp, dashboard_url='https://app.example.com')
        client = app.test_client()
        endpoint = '/agent/accounts/spotify/import'
        with patch.object(self.mcp, 'import_spotify') as connect:
            self.assertEqual(client.post(endpoint).status_code, 400)
            with client.session_transaction() as browser:
                browser['csrf'] = 'test-csrf'
            self.assertEqual(client.post(endpoint, data={'csrf': 'test-csrf'}).location, '/login')
            with client.session_transaction() as browser:
                browser['owner'] = True
            response = client.post(endpoint, data={'csrf': 'test-csrf',
                'spotify_token': (io.BytesIO(b'{"test":1}'), 'spotify-token.json')})
        connect.assert_called_once_with(b'{"test":1}')
        self.assertEqual(response.location, '/connections?tab=manage&account=spotify')

    def test_existing_google_grants_do_not_enable_new_services(self):
        self.mcp._save_credentials('google', {
            'client_id': 'google-client', 'client_secret': 'google-client-secret',
            'access_token': 'test-existing-token', 'expires': None,
        })
        self.mcp.set_access('calendar', True)
        with self.assertRaisesRegex(SourceUnavailable, 'Authorize Gmail'):
            self.mcp.set_access('gmail', True)
        self.assertFalse(self.mcp.scope_current('slides'))
        self.assertEqual(set(self.mcp.snapshot()), {'calendar'})
        callback = 'https://app.example.com/agent/oauth/google/callback'
        ordinary_uri, _ = self.mcp.start('google', callback)
        self.assertNotIn('gmail.modify', ordinary_uri)
        uri, state = self.mcp.start('google', callback, service='gmail')
        query = parse_qs(urlsplit(uri).query)
        self.assertIn('https://www.googleapis.com/auth/gmail.modify', query['scope'][0])
        self.assertIn('https://www.googleapis.com/auth/calendar.events', query['scope'][0])
        self.assertNotIn('https://www.googleapis.com/auth/presentations', query['scope'][0])
        with patch('promotheus.mcp_connections._post', return_value={
            'access_token': 'test-new-google-token', 'scope': query['scope'][0],
        }):
            self.mcp.finish('google', state, 'test-code')
        self.mcp.set_access('gmail', True)
        self.assertEqual(set(self.mcp.snapshot()), {'calendar', 'gmail'})
        self.assertFalse(self.mcp.scope_current('slides'))
        uri, _ = self.mcp.start('google', callback, service='slides')
        self.assertIn('gmail.modify', uri)
        self.assertIn('presentations', uri)

    def test_api_token_probes_before_save_and_keeps_old_token_after_failure(self):
        with patch('promotheus.mcp_connections._verify_remote_token', new_callable=AsyncMock) as verify:
            self.mcp.connect_api_token('hunter', 'hunter-initial-test-token')
            verify.assert_awaited_once_with('hunter', 'hunter-initial-test-token')
            verify.side_effect = SourceUnavailable('test authentication error')
            with self.assertRaisesRegex(SourceUnavailable, 'test authentication error'):
                self.mcp.connect_api_token('hunter', 'hunter-rejected-test-token')
        self.mcp.set_access('hunter', True)
        revision = self.mcp.snapshot()['hunter']
        key = self.mcp.access_token('hunter', revision)
        self.assertEqual(mcp_headers('hunter', key)['X-API-Key'], 'hunter-initial-test-token')
        self.assertNotIn('Authorization', mcp_headers('hunter', key))
        self.assertEqual(mcp_headers('github', 'github-test-token')['Authorization'], 'Bearer github-test-token')
        self.assertNotIn(b'hunter-initial-test-token', self.path.read_bytes())
