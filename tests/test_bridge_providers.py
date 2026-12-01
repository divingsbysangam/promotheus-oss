import json
import os
import unittest
from unittest.mock import Mock, patch

from promotheus import composio_photos, gemini_mcp
from promotheus.sources import SourceUnavailable


def response(body, status=200):
    return Mock(status_code=status, **{'json.return_value': body})


class BridgeProviderTests(unittest.TestCase):
    def test_gemini_checks_the_model_without_generating_text(self):
        with patch('promotheus.gemini_mcp.requests.request', return_value=response({
            'supportedGenerationMethods': ['generateContent'],
        })) as request:
            gemini_mcp.validate_api_key('test-gemini-key')
        request.assert_called_once_with('GET', gemini_mcp.MODEL_URL,
                                        headers={'x-goog-api-key': 'test-gemini-key'},
                                        timeout=(4, 22), allow_redirects=False)

    def test_gemini_uses_only_the_visible_candidate_text(self):
        payload = {'candidates': [{'content': {'parts': [
            {'thought': True, 'text': 'internal'}, {'text': 'A brief '}, {'text': 'answer.'},
        ]}}]}
        with (
            patch.dict(os.environ, {'GEMINI_API_KEY': 'test-key'}),
            patch('promotheus.gemini_mcp.requests.request', return_value=response(payload)) as request,
        ):
            self.assertEqual(gemini_mcp.generate_text('Write a brief answer'), 'A brief answer.')
        self.assertEqual(request.call_args.args, ('POST', gemini_mcp.MODEL_URL + ':generateContent'))
        self.assertEqual(request.call_args.kwargs['json']['contents'], [
            {'parts': [{'text': 'Write a brief answer'}]},
        ])

    def test_composio_connects_and_pins_the_authorized_google_photos_account(self):
        callback_url = 'https://promotheus.example.com/agent/oauth/googlephotos/callback'
        with patch('promotheus.composio_photos.requests.request', side_effect=[
            response({'session_id': 'trs_owner'}, 201),
            response({'connected_account_id': 'ca_owner', 'redirect_url': 'https://connect.composio.dev/link/abc'}, 201),
        ]) as request:
            url, pending = composio_photos.start_google_photos('test-composio-key', callback_url)
        self.assertEqual(url, 'https://connect.composio.dev/link/abc')
        session_data = request.call_args_list[0].kwargs['json']
        self.assertEqual(session_data['toolkits']['enable'], ['googlephotos'])
        self.assertFalse(session_data['proxy_execute']['enable'])
        self.assertEqual(request.call_args_list[1].kwargs['json']['callback_url'], callback_url)
        with patch('promotheus.composio_photos.requests.request', side_effect=[
            response({'id': 'ca_owner', 'user_id': pending['user_id'], 'status': 'ACTIVE',
                      'toolkit': {'slug': 'googlephotos'}}),
            response({}),
        ]) as request:
            self.assertEqual(json.loads(composio_photos.finish_google_photos(pending)), {
                'api_key': 'test-composio-key', 'session_id': 'trs_owner',
            })
        self.assertEqual(request.call_args.kwargs['json'], {'connected_accounts': {'googlephotos': ['ca_owner']}})

    def test_composio_rejects_unexpected_consent_hosts_and_foreign_accounts(self):
        with patch('promotheus.composio_photos.requests.request', side_effect=[
            response({'session_id': 'trs_owner'}, 201),
            response({'connected_account_id': 'ca_owner',
                      'redirect_url': 'https://connect.composio.dev.other.test/link/abc'}, 201),
        ]):
            with self.assertRaisesRegex(SourceUnavailable, 'unexpected sign-in URL'):
                composio_photos.start_google_photos('test-key', 'https://promotheus.example.com/callback')
        pending = {'api_key': 'test-key', 'session_id': 'trs_owner', 'account_id': 'ca_owner', 'user_id': 'owner'}
        with patch('promotheus.composio_photos.requests.request', return_value=response({
            'id': 'ca_owner', 'user_id': 'another-user', 'status': 'ACTIVE', 'toolkit': {'slug': 'googlephotos'},
        })) as request:
            with self.assertRaisesRegex(SourceUnavailable, 'authorization has not completed'):
                composio_photos.finish_google_photos(pending)
        self.assertEqual(request.call_count, 1)

    def test_composio_executes_photo_actions_against_the_saved_session(self):
        with (
            patch.dict(os.environ, {'COMPOSIO_PHOTOS_CREDENTIAL': '{"api_key":"test-key","session_id":"trs_owner"}'}),
            patch('promotheus.composio_photos.requests.request', return_value=response({
                'result_type': 'completed', 'data': {'mediaItems': []},
            })) as request,
        ):
            self.assertEqual(composio_photos.list_media_items(album_id='album1'), {'mediaItems': []})
        self.assertEqual(request.call_args.args, ('POST', composio_photos.API + '/tool_router/session/trs_owner/execute'))
        self.assertEqual(request.call_args.kwargs['json']['tool_slug'], 'GOOGLEPHOTOS_SEARCH_MEDIA_ITEMS')
        self.assertEqual(request.call_args.kwargs['json']['arguments']['albumId'], 'album1')
