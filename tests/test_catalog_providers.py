import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from promotheus.connections import ConnectionStore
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
