"""Official registry discovery and HTTPS transport for user-selected MCP servers."""

import asyncio
import hashlib
import ipaddress
import json
import re
import socket
from urllib.parse import quote, urlsplit

from agents.mcp import MCPServerStreamableHttp
import httpx2

from .sources import SourceUnavailable


REGISTRY = 'https://registry.modelcontextprotocol.io/v0.1/servers'
OFFICIAL = 'io.modelcontextprotocol.registry/official'
SERVER_NAME = re.compile(r'[a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+')
HEADER_NAME = re.compile(r'(?:x-[a-z0-9-]+|[a-z0-9]+-api-key|api-key|authorization)', re.I)
HEADER_VALUE = re.compile(r'[\x21-\x7e]+')
KEY_TEMPLATE = re.compile(r'(Bearer )?\{[a-zA-Z0-9_.-]+\}', re.I)
PUBLIC_IPV6 = ipaddress.IPv6Network('2000::/3')


def public_url(raw: str) -> httpx2.URL:
    if not isinstance(raw, str) or len(raw) > 2048 or re.search(r'[\x00-\x20\x7f\\{}#]', raw):
        raise ValueError('Invalid URL')
    parsed = urlsplit(raw)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
            or parsed.port not in (None, 443) or parsed.netloc.endswith(':')):
        raise ValueError('Expected a public HTTPS address')
    url = httpx2.URL(raw)
    host = url.raw_host.decode()
    if not re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z](?:[a-z0-9-]*[a-z0-9])?', host):
        raise ValueError('Expected a public DNS name')
    if host.endswith(('.local', '.localhost', '.internal', '.test', '.invalid', '.home.arpa', '.onion')):
        raise ValueError('Expected a public DNS name')
    return url


def public_address(host: str) -> str:
    records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    if not addresses or any(
        not ip.is_global or ip.is_multicast or ip.is_reserved
        or isinstance(ip, ipaddress.IPv6Address) and (
            ip not in PUBLIC_IPV6 or ip.sixtofour is not None or ip.teredo is not None
        )
        for ip in addresses
    ):
        raise OSError('A public DNS address is required')
    return str(next((ip for ip in addresses if ip.version == 4), addresses[0]))


def pin_request(request: httpx2.Request, expected_host: str, address: str) -> None:
    # Dial only the DNS address we checked. Keep the original HTTP Host and TLS identity.
    request.extensions['sni_hostname'] = expected_host
    request.url = request.url.copy_with(host=address)


class PublicAsyncTransport(httpx2.AsyncHTTPTransport):
    def __init__(self, url: str):
        self.host = public_url(url).raw_host.decode()
        super().__init__(trust_env=False)

    async def handle_async_request(self, request):
        original = request.url
        try:
            if public_url(str(original)).raw_host.decode() != self.host:
                raise ValueError('Unexpected origin')
            address = await asyncio.to_thread(public_address, self.host)
        except (OSError, ValueError, httpx2.InvalidURL):
            raise httpx2.ConnectError('The MCP host must resolve to a public address', request=request) from None
        pin_request(request, self.host, address)
        try:
            return await super().handle_async_request(request)
        finally:
            request.url = original


class PublicTransport(httpx2.HTTPTransport):
    def __init__(self, url: str):
        self.host = public_url(url).raw_host.decode()
        super().__init__(trust_env=False)

    def handle_request(self, request):
        original = request.url
        try:
            if public_url(str(original)).raw_host.decode() != self.host:
                raise ValueError('Unexpected origin')
            address = public_address(self.host)
        except (OSError, ValueError, httpx2.InvalidURL):
            raise httpx2.ConnectError('The host must resolve to a public address', request=request) from None
        pin_request(request, self.host, address)
        try:
            return super().handle_request(request)
        finally:
            request.url = original


def fetch(url: str, method: str = 'GET', *, limit: int = 256 * 1024, headers_only: bool = False,
          raw_body: bool = False, **kwargs):
    """Read a bounded response from a public HTTPS origin without following redirects."""
    with httpx2.Client(transport=PublicTransport(url), follow_redirects=False, trust_env=False,
                       timeout=httpx2.Timeout(8), headers={'Accept': 'application/json'}) as client:
        with client.stream(method, url, **kwargs) as response:
            if headers_only or not response.is_success:
                return response.status_code, response.headers, None
            body = bytearray()
            for chunk in response.iter_bytes():
                if len(body) + len(chunk) > limit:
                    raise ValueError('Response too large')
                body.extend(chunk)
            if raw_body:
                return response.status_code, response.headers, bytes(body)
            return response.status_code, response.headers, json.loads(body) if body else None


def _registry(url: str, **kwargs) -> dict:
    try:
        status, _, data = fetch(url, limit=2 * 1024 * 1024, **kwargs)
    except (ValueError, httpx2.HTTPError, httpx2.InvalidURL):
        raise SourceUnavailable('The official MCP Registry could not be reached. Try again shortly.') from None
    if status == 404:
        raise SourceUnavailable('This server is no longer available in the MCP Registry.')
    if not isinstance(data, dict):
        raise SourceUnavailable('The official MCP Registry could not be reached. Try again shortly.')
    return data


def _remote(entry: dict, index: int) -> dict | None:
    if not isinstance(entry, dict) or entry.get('type') != 'streamable-http':
        return None
    try:
        url = str(public_url(entry.get('url')))
    except (ValueError, httpx2.InvalidURL):
        return None

    auth_headers = []
    for header in entry.get('headers') or []:
        if not isinstance(header, dict):
            continue
        name = header.get('name', '')
        secret = header.get('isSecret') or header.get('isRequired')
        if (not isinstance(name, str) or not HEADER_NAME.fullmatch(name)
                or name.lower().startswith(('x-forwarded-', 'x-original-', 'x-rewrite-'))):
            if secret:
                return None
            continue
        value = header.get('value')
        template = KEY_TEMPLATE.fullmatch(value) if isinstance(value, str) else None
        if secret or template:
            if value and not template:
                return None
            auth_headers.append((name, (template[1] or '') if template else
                                  ('Bearer ' if name.lower() == 'authorization' else '')))
    if len(auth_headers) > 1:
        return None
    header, prefix = auth_headers[0] if auth_headers else ('Authorization', 'Bearer ')
    return {'url': url, 'index': index, 'header': header, 'prefix': prefix,
            'oauth': not auth_headers or header.lower() == 'authorization'}


def _entry(record: dict) -> dict | None:
    server = record.get('server') if isinstance(record, dict) else None
    if not isinstance(server, dict) or record.get('_meta', {}).get(OFFICIAL, {}).get('status') != 'active':
        return None
    name = server.get('name', '')
    if not isinstance(name, str) or len(name) > 200 or not SERVER_NAME.fullmatch(name):
        return None
    remotes = [remote for index, entry in enumerate(server.get('remotes') or [])
               if (remote := _remote(entry, index))]
    title = server.get('title')
    description = server.get('description')
    return {'name': name, 'title': title[:100] if isinstance(title, str) and title.strip() else name,
            'description': description[:300] if isinstance(description, str) else '', 'remotes': remotes}


def search(query: str, cursor: str = '') -> tuple[list[dict], str]:
    if not 3 <= len(query) <= 100 or len(cursor) > 1024:
        raise SourceUnavailable('Enter 3 to 100 characters to search by server or publisher name.')
    params = {'search': query, 'version': 'latest', 'limit': 24}
    if cursor:
        params['cursor'] = cursor
    result = _registry(REGISTRY, params=params)
    cursor = result.get('metadata', {}).get('nextCursor', '')
    return ([item for record in result.get('servers', []) if (item := _entry(record))],
            cursor if isinstance(cursor, str) else '')


def select(name: str, index: int) -> dict:
    if len(name) > 200 or not SERVER_NAME.fullmatch(name) or not 0 <= index < 1024:
        raise SourceUnavailable('Choose a server and an endpoint from the official MCP Registry.')
    record = _entry(_registry(f"{REGISTRY}/{quote(name, safe='')}/versions/latest"))
    if record and record['name'] == name:
        for remote in record['remotes']:
            if remote['index'] == index:
                key = hashlib.sha256(f"{name}\n{remote['url']}".encode()).hexdigest()[:24]
                return {**remote, 'key': 'custom_' + key, 'name': name, 'title': record['title'],
                        'description': record['description']}
    raise SourceUnavailable('This endpoint no longer offers a supported public HTTPS connection.')


def validate_token(token: str) -> str:
    if not isinstance(token, str) or not 1 <= len(token) <= 8192 or not HEADER_VALUE.fullmatch(token):
        raise SourceUnavailable('Enter a valid API key or reconnect with OAuth.')
    return token


def server_params(remote: dict, token: str, *, oauth: bool = False) -> dict:
    def client_factory(headers=None, timeout=None, auth=None):
        return httpx2.AsyncClient(headers=headers, timeout=timeout, auth=auth, follow_redirects=False,
                                  trust_env=False, transport=PublicAsyncTransport(remote['url']))

    header, prefix = ('Authorization', 'Bearer ') if oauth else (remote['header'], remote['prefix'])
    return {'url': remote['url'], 'timeout': 12, 'sse_read_timeout': 30,
            'headers': {header: prefix + validate_token(token)}, 'httpx_client_factory': client_factory}


async def verify(remote: dict, token: str, *, oauth: bool = False) -> None:
    try:
        async with asyncio.timeout(16), MCPServerStreamableHttp(
            name=remote['key'], params=server_params(remote, token, oauth=oauth),
            client_session_timeout_seconds=12,
        ) as server:
            await server.list_tools()
    except Exception:
        raise SourceUnavailable(
            'Promotheus could not list tools at this endpoint. Check the authorization and try again.'
        ) from None
