"""GitHub App registration and repository-scoped OAuth for the GitHub MCP server."""

from base64 import urlsafe_b64encode
from hashlib import sha256
import logging
import re
from time import time
from urllib.parse import quote, urlencode

import httpx2
import requests

from .mcp_registry_oauth import _discover
from .sources import SourceUnavailable


LOGGER = logging.getLogger(__name__)
MCP_URL = 'https://api.githubcopilot.com/mcp/'
API = 'https://api.github.com'
WEB = 'https://github.com'
TOKEN_URL = WEB + '/login/oauth/access_token'
TOOLSETS = 'repos,pull_requests,actions'
NAME = re.compile(r'[A-Za-z0-9_-]{1,100}')
FULL_NAME = re.compile(r'[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}')
TARGETLESS = {'create_repository', 'fork_repository'}
TOKEN_ERRORS = {
    'bad_verification_code': 'GitHub rejected the sign-in code. Start a fresh sign-in from Connections.',
    'redirect_uri_mismatch': 'The GitHub App callback URL does not match this Connections address.',
    'incorrect_client_credentials': 'GitHub rejected the registered app credentials.',
    'bad_refresh_token': 'GitHub authorization expired. Sign in again from Connections.',
    'invalid_grant': 'GitHub could not use this authorization. Sign in again from Connections.',
}


def repository_tool(tool) -> bool:
    return (tool.name not in TARGETLESS
            and {'owner', 'repo'}.issubset(tool.input_schema.get('properties', {})))


def app_manifest(origin: str, registered: str, callback: str, setup: str) -> dict:
    return {
        'name': 'Promotheus for Slack',
        'url': origin,
        'description': 'Private coding and pull request assistant for your Promotheus Slack agent.',
        'redirect_url': registered,
        'callback_urls': [callback],
        'setup_url': setup,
        'request_oauth_on_install': False,
        'public': False,
        'hook_attributes': {'url': origin, 'active': False},
        'default_permissions': {'contents': 'write', 'pull_requests': 'write',
                                'actions': 'read', 'checks': 'read'},
        'default_events': [],
    }


def _request(method: str, url: str, *, token: str = '', **options) -> dict:
    headers = {'Accept': 'application/json'}
    if url.startswith(API + '/'):
        headers.update(Accept='application/vnd.github+json', **{'X-GitHub-Api-Version': '2022-11-28'})
    if token:
        headers['Authorization'] = 'Bearer ' + token
    operation = ('OAuth token' if url == TOKEN_URL else 'app registration'
                 if url.startswith(API + '/app-manifests/') else 'repository access'
                 if url.startswith(API + '/user/installations') else 'account identity')
    try:
        response = requests.request(method, url, headers=headers, timeout=(4, 10), allow_redirects=False, **options)
        data = response.json()
    except (requests.RequestException, ValueError) as error:
        LOGGER.warning('GitHub %s could not be read (%s)', operation, type(error).__name__)
        raise SourceUnavailable(f'Could not verify GitHub {operation}. Try again from Connections.') from None
    error = data.get('error') if isinstance(data, dict) else None
    safe_error = error if isinstance(error, str) and error in TOKEN_ERRORS else None
    if not 200 <= response.status_code < 300 or not isinstance(data, dict) or error:
        LOGGER.warning('GitHub %s failed (HTTP %s, %s)', operation, response.status_code,
                       safe_error or 'provider rejected request')
        if safe_error:
            raise SourceUnavailable(TOKEN_ERRORS[safe_error])
        if response.status_code in (401, 403):
            raise SourceUnavailable(f'GitHub denied {operation}. Check the app installation and sign in again.')
        raise SourceUnavailable(f'GitHub {operation} failed. Check the app installation or reconnect.')
    LOGGER.info('GitHub %s verified (HTTP %s)', operation, response.status_code)
    return data


def register_app(code: str, origin: str) -> dict:
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', code):
        raise SourceUnavailable('GitHub app registration ended or expired. Start again from Connections.')
    data = _request('POST', f'{API}/app-manifests/{quote(code, safe="")}/conversions')
    fields = {key: data.get(key) for key in ('id', 'slug', 'client_id', 'client_secret')}
    if (
        not isinstance(fields['id'], int) or fields['id'] < 1
        or not isinstance(fields['slug'], str) or not NAME.fullmatch(fields['slug'])
        or any(not isinstance(fields[key], str) or not 1 <= len(fields[key]) <= 256
               or not fields[key].isascii() or any(char.isspace() for char in fields[key])
               for key in ('client_id', 'client_secret'))
    ):
        raise SourceUnavailable('GitHub returned an incomplete app registration.')
    # This OAuth flow does not need the private key or webhook secret returned by GitHub.
    return {**fields, 'origin': origin}


def authorize(app: dict, redirect_uri: str, state: str, verifier: str) -> str:
    try:
        oauth = _discover(MCP_URL)
    except (SourceUnavailable, OSError, ValueError, httpx2.HTTPError, httpx2.InvalidURL):
        raise SourceUnavailable('Could not verify GitHub’s MCP OAuth settings. Try again shortly.') from None
    if oauth['authorize'] != WEB + '/login/oauth/authorize' or oauth['token'] != TOKEN_URL:
        raise SourceUnavailable('GitHub advertised an unexpected sign-in endpoint.')
    challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip('=')
    params = {'client_id': app['client_id'], 'redirect_uri': redirect_uri, 'state': state,
              'code_challenge': challenge, 'code_challenge_method': 'S256',
              'scope': 'offline_access', 'allow_signup': 'false', 'prompt': 'select_account'}
    return oauth['authorize'] + '?' + urlencode(params)


def exchange(app: dict, **grant) -> dict:
    data = _request('POST', TOKEN_URL, data={
        'client_id': app['client_id'], 'client_secret': app['client_secret'], **grant,
    })
    token, refresh = data.get('access_token'), data.get('refresh_token')
    expiry = data.get('expires_in')
    if (not isinstance(token, str) or not re.fullmatch(r'ghu_[A-Za-z0-9_]+', token)
            or not isinstance(refresh, str) or not re.fullmatch(r'ghr_[A-Za-z0-9_]+', refresh)
            or not isinstance(expiry, int) or isinstance(expiry, bool) or not 0 < expiry <= 28800):
        raise SourceUnavailable('GitHub did not return expiring GitHub App credentials. Sign in again.')
    return {'access_token': token, 'refresh_token': refresh, 'expires': time() + expiry}


def user_login(token: str) -> str:
    login = _request('GET', API + '/user', token=token).get('login')
    if not isinstance(login, str) or not NAME.fullmatch(login):
        raise SourceUnavailable('GitHub did not return a recognizable account.')
    return login


def _pages(path: str, field: str, token: str):
    for page in range(1, 31):
        data = _request('GET', API + path, token=token, params={'per_page': 100, 'page': page})
        rows = data.get(field)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise SourceUnavailable('GitHub returned incomplete repository permissions.')
        yield from rows
        if len(rows) < 100:
            return
    raise SourceUnavailable('GitHub returned too many repositories to verify this connection.')


def authorized_repositories(token: str, app_id: int) -> dict:
    repos, settings, modes = set(), set(), set()
    for installation in _pages('/user/installations', 'installations', token):
        if installation.get('app_id') != app_id or installation.get('suspended_at'):
            continue
        mode = installation.get('repository_selection')
        if mode not in ('all', 'selected'):
            raise SourceUnavailable('GitHub did not return a recognizable repository access setting.')
        modes.add(mode)
        install_id = installation.get('id')
        if not isinstance(install_id, int) or isinstance(install_id, bool) or install_id < 1:
            raise SourceUnavailable('GitHub returned an invalid installation.')
        account = installation.get('account') or {}
        login = account.get('login', '')
        prefix = (f'/organizations/{login}' if account.get('type') == 'Organization'
                  and isinstance(login, str) and NAME.fullmatch(login) else '')
        settings.add(f'{WEB}{prefix}/settings/installations/{install_id}')
        for repository in _pages(f'/user/installations/{install_id}/repositories', 'repositories', token):
            name = repository.get('full_name')
            if isinstance(name, str) and FULL_NAME.fullmatch(name):
                repos.add(name)
    if not repos:
        raise SourceUnavailable('Install the GitHub App on your account and grant access to at least one repository.')
    return {'repositories': sorted(repos, key=str.casefold), 'settings': sorted(settings),
            'repository_selection': next(iter(modes)) if len(modes) == 1 else 'mixed'}
