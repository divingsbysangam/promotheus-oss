"""Google Photos MCP tools backed by an isolated Composio session."""

import json
import os
import re
import secrets
from typing import Annotated
from urllib.parse import urlsplit

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field
import requests

from .sources import SourceUnavailable


API = 'https://backend.composio.dev/api/v3.1'
TOOLKIT = 'googlephotos'
TOOLS = ('GOOGLEPHOTOS_LIST_ALBUMS', 'GOOGLEPHOTOS_LIST_MEDIA_ITEMS',
         'GOOGLEPHOTOS_SEARCH_MEDIA_ITEMS', 'GOOGLEPHOTOS_CREATE_ALBUM')
CONSENT_HOSTS = {'connect.composio.dev', 'app.composio.dev'}
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False)
ALBUM_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False)
server = MCPServer('googlephotos')


def _request(api_key: str, method: str, path: str, **kwargs) -> dict:
    try:
        response = requests.request(method, API + path, headers={'x-api-key': api_key},
                                    timeout=(4, 15), allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise SourceUnavailable('Composio could not complete the request. Try again.') from None
    if response.status_code in (401, 403):
        raise SourceUnavailable('Composio refused the request. Check the project key and its permissions.')
    if response.status_code == 429:
        raise SourceUnavailable('Composio reached its current rate limit. Try again later.')
    if not 200 <= response.status_code < 300:
        raise SourceUnavailable(f'Composio could not complete the request (HTTP {response.status_code}).')
    try:
        result = response.json()
    except ValueError:
        raise SourceUnavailable('Composio returned an unreadable response.') from None
    if not isinstance(result, dict):
        raise SourceUnavailable('Composio returned an unreadable response.')
    return result


def _id(value, prefix: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(prefix + r'_[A-Za-z0-9_-]{1,128}', value):
        raise SourceUnavailable('Composio returned an invalid connection reference.')
    return value


def start_google_photos(api_key: str, callback_url: str) -> tuple[str, dict[str, str]]:
    """Create a Google Photos session and return its hosted consent URL and encrypted-store payload."""
    if not api_key or len(api_key) > 4096 or not api_key.isascii() or any(c.isspace() for c in api_key):
        raise SourceUnavailable('Enter a valid Composio project API key.')
    user_id = 'promotheus-' + secrets.token_urlsafe(18)
    session = _request(api_key, 'POST', '/tool_router/session', json={
        'user_id': user_id,
        'toolkits': {'enable': [TOOLKIT]},
        'tools': {TOOLKIT: {'enable': list(TOOLS)}},
        'instant': False,
        'workbench': {'enable': False},
        'proxy_execute': {'enable': False},
    })
    session_id = _id(session.get('session_id'), 'trs')
    link = _request(api_key, 'POST', f'/tool_router/session/{session_id}/link', json={
        'toolkit': TOOLKIT, 'callback_url': callback_url,
    })
    account_id = _id(link.get('connected_account_id'), 'ca')
    redirect_url = link.get('redirect_url', '')
    try:
        url = urlsplit(redirect_url)
        valid = (url.scheme == 'https' and url.hostname in CONSENT_HOSTS and url.port in (None, 443)
                 and url.username is None and url.path.startswith('/link/'))
    except (ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise SourceUnavailable('Composio returned an unexpected sign-in URL.')
    return redirect_url, {'api_key': api_key, 'session_id': session_id, 'account_id': account_id, 'user_id': user_id}


def finish_google_photos(pending: dict[str, str], session_uri: str | None = None) -> str:
    """Verify the active account against the setup record and return its private runtime credential."""
    api_key = pending['api_key']
    account_id = _id(pending['account_id'], 'ca')
    session_id = _id(pending['session_id'], 'trs')
    if session_uri:
        completed = _request(api_key, 'POST', '/connected_accounts/complete_auth', json={
            'session_uri': session_uri, 'user_id': pending['user_id'],
        })
        if completed.get('connected_account_id') != account_id or completed.get('toolkit_slug') != TOOLKIT:
            raise SourceUnavailable('Composio authorized a different connection. Try again.')
    account = _request(api_key, 'GET', f'/connected_accounts/{account_id}')
    if (account.get('id') != account_id or account.get('user_id') != pending['user_id']
            or account.get('toolkit', {}).get('slug') != TOOLKIT
            or account.get('status') != 'ACTIVE' or account.get('is_disabled')):
        raise SourceUnavailable('Google Photos authorization has not completed. Try connecting again.')
    _request(api_key, 'PATCH', f'/tool_router/session/{session_id}', json={
        'connected_accounts': {TOOLKIT: [account_id]},
    })
    return json.dumps({'api_key': api_key, 'session_id': session_id}, separators=(',', ':'))


def _execute(tool: str, arguments: dict) -> dict | list:
    credentials = json.loads(os.environ['COMPOSIO_PHOTOS_CREDENTIAL'])
    session_id = _id(credentials['session_id'], 'trs')
    result = _request(credentials['api_key'], 'POST', f'/tool_router/session/{session_id}/execute', json={
        'tool_slug': tool, 'arguments': arguments,
    })
    data = result.get('data')
    if result.get('result_type') != 'completed' or result.get('error') or not isinstance(data, (dict, list)):
        raise SourceUnavailable('Google Photos could not complete the request. Check your connection in Composio.')
    if isinstance(data, dict) and (data.get('successful') is False or data.get('error')):
        raise SourceUnavailable('Google Photos could not complete the request. Check your connection in Composio.')
    return data


@server.tool(annotations=READ_ONLY, structured_output=False)
def list_albums(page_size: Annotated[int, Field(ge=1, le=50)] = 20, page_token: str = '') -> dict | list:
    """List app-created Google Photos albums. Use the returned nextPageToken to continue."""
    args = {'pageSize': page_size, 'excludeNonAppCreatedData': True}
    if page_token:
        args['pageToken'] = page_token
    return _execute('GOOGLEPHOTOS_LIST_ALBUMS', args)


@server.tool(annotations=READ_ONLY, structured_output=False)
def list_media_items(page_size: Annotated[int, Field(ge=1, le=100)] = 25,
                     page_token: str = '', album_id: str = '') -> dict | list:
    """List app-created photos or videos. Pass a listed album ID to read that album's media."""
    args = {'pageSize': page_size}
    if page_token:
        args['pageToken'] = page_token
    if album_id:
        args['albumId'] = album_id
        return _execute('GOOGLEPHOTOS_SEARCH_MEDIA_ITEMS', args)
    return _execute('GOOGLEPHOTOS_LIST_MEDIA_ITEMS', args)


@server.tool(annotations=ALBUM_WRITE, structured_output=False)
def create_album(title: Annotated[str, Field(min_length=1, max_length=500)]) -> dict | list:
    """Create an empty Google Photos album owned by the connected app."""
    return _execute('GOOGLEPHOTOS_CREATE_ALBUM', {'title': title})


if __name__ == '__main__':
    server.run('stdio')
