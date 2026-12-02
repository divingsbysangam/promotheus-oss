"""OAuth discovery, registration, and token exchange for remote MCP connections."""

from base64 import urlsafe_b64encode
import hashlib
import re
import secrets
from time import time

import httpx2

from .mcp_registry import fetch, public_address, public_url, validate_token
from .sources import SourceUnavailable


class DiscoveryError(SourceUnavailable):
    pass


def _metadata(url: str) -> dict | None:
    try:
        status, _, data = fetch(url)
    except (ValueError, httpx2.HTTPError, httpx2.InvalidURL):
        return None
    return data if status == 200 and isinstance(data, dict) else None


def _well_known(url: httpx2.URL, name: str) -> str:
    return str(url.copy_with(path=f'/.well-known/{name}{url.path.rstrip("/")}', query=None))


def _scope(header: str, name: str) -> str:
    value = re.search(rf'(?:^|[ ,]){name}="([^"\r\n]{{1,2048}})"', header, re.I)
    return value[1] if value else ''


def _discover(endpoint: str) -> dict:
    url = public_url(endpoint)
    _, headers, _ = fetch(endpoint, 'POST', headers_only=True,
                          headers={'Accept': 'application/json, text/event-stream'},
                          json={'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
                              'protocolVersion': '2025-11-25', 'capabilities': {},
                              'clientInfo': {'name': 'Promotheus', 'version': '1.0'},
                          }})
    challenge = headers.get('WWW-Authenticate', '')
    advertised = _scope(challenge, 'resource_metadata')
    candidates = [_well_known(url, 'oauth-protected-resource'),
                  _well_known(url.copy_with(path='/'), 'oauth-protected-resource')]
    if advertised:
        candidates.insert(0, advertised)
    for address in dict.fromkeys(candidates):
        metadata = _metadata(address)
        if metadata:
            break
    else:
        raise DiscoveryError('This server did not advertise MCP OAuth. Check its setup docs or use an API key.')

    resource = public_url(metadata.get('resource'))
    if (resource.raw_host != url.raw_host or
            not (url.path == resource.path or url.path.startswith(resource.path.rstrip('/') + '/'))):
        raise ValueError('OAuth resource does not match the server')
    issuers = metadata.get('authorization_servers')
    if not isinstance(issuers, list) or not issuers:
        raise DiscoveryError('This server did not advertise an OAuth authorization server.')
    issuer = public_url(issuers[0])
    if issuer.query:
        raise ValueError('Invalid issuer')
    for address in dict.fromkeys((
        _well_known(issuer, 'oauth-authorization-server'),
        _well_known(issuer, 'openid-configuration'),
        str(issuer.copy_with(path=issuer.path.rstrip('/') + '/.well-known/openid-configuration')),
    )):
        info = _metadata(address)
        if info and info.get('issuer') == issuers[0]:
            break
    else:
        raise DiscoveryError('The OAuth provider did not publish valid discovery metadata.')

    if 'code_challenge_methods_supported' in info and 'S256' not in info['code_challenge_methods_supported']:
        raise DiscoveryError('This OAuth provider does not support PKCE with S256.')
    scopes = _scope(challenge, 'scope') or ' '.join(
        value for value in metadata.get('scopes_supported', []) if isinstance(value, str)
    )
    authorize = public_url(info.get('authorization_endpoint'))
    public_address(authorize.raw_host.decode())
    return {'issuer': issuers[0], 'authorize': str(authorize), 'token': str(public_url(info.get('token_endpoint'))),
            'register': str(public_url(info['registration_endpoint'])) if info.get('registration_endpoint') else '',
            'methods': info.get('token_endpoint_auth_methods_supported', ['client_secret_basic']),
            'resource': str(resource), 'scope': scopes}


def _register(provider: dict, callback: str, method: str) -> tuple[str, str]:
    if not provider['register']:
        raise DiscoveryError('This OAuth provider requires a registered client. Enter its client ID to continue.')
    status, _, client = fetch(provider['register'], 'POST', json={
        'client_name': 'Promotheus',
        'redirect_uris': [callback],
        'grant_types': ['authorization_code', 'refresh_token'],
        'response_types': ['code'],
        'token_endpoint_auth_method': method,
    })
    if status not in (200, 201) or not isinstance(client, dict) or not client.get('client_id'):
        raise DiscoveryError('The provider did not register Promotheus. Enter a registered OAuth client ID.')
    if client.get('token_endpoint_auth_method', method) != method:
        raise DiscoveryError('The provider returned an unsupported OAuth client authentication method.')
    return client['client_id'], client.get('client_secret', '')


def start(remote: dict, callback: str, state: str, client_id: str, client_secret: str) -> tuple[str, dict]:
    if not remote['oauth']:
        raise DiscoveryError('Choose API key authentication for this endpoint.')
    if client_secret and not client_id:
        raise DiscoveryError('Enter the registered OAuth client ID for that client secret.')
    try:
        provider = _discover(remote['url'])
        supported = provider['methods']
        preferred = ('client_secret_basic', 'client_secret_post') if client_secret else (
            ('none',) if client_id else ('none', 'client_secret_basic', 'client_secret_post')
        )
        method = next((method for method in preferred if method in supported), '')
        if not method:
            raise DiscoveryError('Enter OAuth client credentials supported by the provider.')
        if not client_id:
            client_id, client_secret = _register(provider, callback, method)
        if method != 'none' and not client_secret:
            raise DiscoveryError('This OAuth provider requires a client secret.')
        verifier = secrets.token_urlsafe(48)
        challenge = urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        params = {'response_type': 'code', 'client_id': client_id, 'redirect_uri': callback, 'state': state,
                  'code_challenge': challenge, 'code_challenge_method': 'S256', 'resource': provider['resource']}
        if provider['scope']:
            params['scope'] = provider['scope']
        target = public_url(provider['authorize']).copy_merge_params(params)
    except (ValueError, TypeError, OSError, httpx2.HTTPError, httpx2.InvalidURL):
        raise DiscoveryError('Promotheus could not verify this server’s OAuth configuration.') from None
    return str(target), {'provider': provider, 'method': method, 'client_id': client_id,
                         'client_secret': client_secret, 'callback': callback, 'verifier': verifier}


def exchange(oauth: dict, *, code: str = '', refresh_token: str = '') -> dict:
    provider = oauth['provider']
    form = {'resource': provider['resource']}
    options = {}
    if refresh_token:
        form.update(grant_type='refresh_token', refresh_token=refresh_token)
    else:
        form.update(grant_type='authorization_code', code=code,
                    redirect_uri=oauth['callback'], code_verifier=oauth['verifier'])
    if oauth['method'] == 'client_secret_basic':
        options['auth'] = (oauth['client_id'], oauth['client_secret'])
    else:
        form['client_id'] = oauth['client_id']
        if oauth['method'] == 'client_secret_post':
            form['client_secret'] = oauth['client_secret']
    try:
        status, _, response = fetch(provider['token'], 'POST', data=form, **options)
        if status != 200 or not isinstance(response, dict) or response.get('token_type', '').lower() != 'bearer':
            raise ValueError('Expected bearer token')
        access_token = validate_token(response.get('access_token'))
        expires = response.get('expires_in')
        return {'access_token': access_token, 'expires': time() + int(expires) if expires is not None else None,
                'refresh_token': response.get('refresh_token') or refresh_token,
                'oauth': {key: value for key, value in oauth.items() if key not in {'verifier', 'callback'}}}
    except (SourceUnavailable, ValueError, TypeError, AttributeError, OverflowError, httpx2.HTTPError, httpx2.InvalidURL):
        raise SourceUnavailable('The OAuth provider did not issue a usable token. Reconnect and try again.') from None
