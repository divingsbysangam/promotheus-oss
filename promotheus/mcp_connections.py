from base64 import urlsafe_b64encode
from dataclasses import dataclass
import asyncio
import hashlib
import json
import secrets
from threading import Lock
from time import time
from urllib.parse import urlencode

from agents.mcp import MCPServerStreamableHttp
from cryptography.fernet import InvalidToken
import requests

from .connections import ConnectionStore
from .cora_mcp import run_cora
from .sources import SourceUnavailable


@dataclass(frozen=True)
class Service:
    account: str
    name: str
    url: str
    tool_timeout: int = 20
    google_scopes: tuple[str, ...] = ()


def google_scopes(*names: str) -> tuple[str, ...]:
    return tuple(f'https://www.googleapis.com/auth/{name}' for name in names)


APIFY_RESOURCE = 'https://mcp.apify.com'
# Apify defaults to a subset. Select all published categories, standalone tools, and built-in Actors.
APIFY_TOOLS = (
    'actors', 'docs', 'runs', 'storage', 'tasks', 'schedules', 'builds', 'versions', 'api', 'dev',
    'get-actor-list', 'delete-actor', 'apify/web-search', 'apify/web-fetch', 'apify/rag-web-browser',
)
SERVICES = {
    'calendar': Service('google', 'Calendar', 'https://calendarmcp.googleapis.com/mcp/v1'),
    'drive': Service('google', 'Drive', 'https://drivemcp.googleapis.com/mcp/v1'),
    'docs': Service('google', 'Docs', 'https://docsmcp.googleapis.com/mcp/v1'),
    'sheets': Service('google', 'Sheets', 'https://sheetsmcp.googleapis.com/mcp/v1'),
    'gmail': Service('google', 'Gmail', 'https://gmailmcp.googleapis.com/mcp/v1',
                     google_scopes=google_scopes('gmail.modify')),
    'slides': Service('google', 'Slides', 'https://slidesmcp.googleapis.com/mcp/v1',
                       google_scopes=google_scopes('presentations')),
    'universal_search': Service('google', 'Workspace Search', 'https://workspacemcp.googleapis.com/mcp/v1',
                                google_scopes=google_scopes('calendar.readonly', 'drive.readonly', 'gmail.readonly')),
    'todoist': Service('todoist', 'Todoist', 'https://ai.todoist.net/mcp'),
    'notion': Service('notion', 'Notion', 'https://mcp.notion.com/mcp'),
    'apify': Service('apify', 'Apify', f'{APIFY_RESOURCE}?tools={",".join(APIFY_TOOLS)}', tool_timeout=55),
    'spiral': Service('spiral', 'Spiral', 'https://api.writewithspiral.com/mcp/', tool_timeout=115),
    'cora': Service('cora', 'Cora', ''),
    'monologue': Service('monologue', 'Monologue', 'https://api.monologue.to/mcp'),
    'gamma': Service('gamma', 'Gamma', 'https://mcp.gamma.app/mcp', tool_timeout=60),
    'granola': Service('granola', 'Granola', 'https://mcp.granola.ai/mcp'),
    'cloudflare': Service('cloudflare', 'Cloudflare', 'https://mcp.cloudflare.com/mcp'),
    'superhuman': Service('superhuman', 'Superhuman', 'https://mcp.mail.superhuman.com/mcp'),
    'hunter': Service('hunter', 'Hunter', 'https://mcp.hunter.io/mcp'),
    'context7': Service('context7', 'Context7', 'https://mcp.context7.com/mcp'),
    'github': Service('github', 'GitHub', 'https://api.githubcopilot.com/mcp/'),
    'tavily': Service('tavily', 'Tavily', 'https://mcp.tavily.com/mcp/', tool_timeout=60),
    'gemini': Service('gemini', 'Gemini', '', tool_timeout=40),
    'googlephotos': Service('googlephotos', 'Google Photos', '', tool_timeout=35),
}


@dataclass(frozen=True)
class Account:
    name: str
    authorize: str = ''
    token: str = ''
    scopes: tuple[str, ...] = ()
    register: str = ''
    resource: str = ''
    api_token_url: str = ''
    api_token_label: str = 'API key'
    token_header: str = 'Authorization'
    token_prefix: str = 'Bearer '


ACCOUNTS = {
    'google': Account(
        'Google Workspace', 'https://accounts.google.com/o/oauth2/v2/auth', 'https://oauth2.googleapis.com/token',
        google_scopes(
            'calendar.calendarlist.readonly', 'calendar.events.freebusy', 'calendar.events',
            'drive', 'drive.readonly', 'drive.file', 'documents', 'spreadsheets',
        ),
    ),
    'todoist': Account(
        'Todoist', 'https://todoist.com/oauth/authorize', 'https://todoist.com/oauth/access_token',
        ('data:read_write', 'data:delete', 'project:delete'),
        'https://todoist.com/oauth/register', SERVICES['todoist'].url,
    ),
    'notion': Account(
        'Notion', 'https://mcp.notion.com/authorize', 'https://mcp.notion.com/token', ('default',),
        'https://mcp.notion.com/register', SERVICES['notion'].url,
    ),
    'apify': Account(
        'Apify', 'https://console.apify.com/authorize/oauth', 'https://console-backend.apify.com/oauth/apps/token',
        ('full_api_access',), 'https://console-backend.apify.com/oauth/apps', APIFY_RESOURCE,
    ),
    'spiral': Account(
        'Spiral', 'https://clerk.writewithspiral.com/oauth/authorize', 'https://clerk.writewithspiral.com/oauth/token',
        ('openid', 'profile', 'email', 'offline_access'), 'https://clerk.writewithspiral.com/oauth/register',
        'https://api.writewithspiral.com/mcp',
    ),
    'cora': Account('Cora', api_token_url='https://cora.computer/api_tokens', api_token_label='API token'),
    'monologue': Account(
        'Monologue', 'https://api.monologue.to/oauth/authorize', 'https://api.monologue.to/oauth/token',
        ('notes:read', 'offline_access'), 'https://api.monologue.to/oauth/register', SERVICES['monologue'].url,
    ),
    'gamma': Account(
        'Gamma', 'https://auth.gamma.app/oauth/authorize', 'https://auth.gamma.app/oauth/token',
        ('generate', 'gamma:read'), 'https://auth.gamma.app/oauth/register', 'https://mcp.gamma.app',
    ),
    'granola': Account(
        'Granola', 'https://mcp-auth.granola.ai/oauth2/authorize', 'https://mcp-auth.granola.ai/oauth2/token',
        ('openid', 'profile', 'email', 'offline_access'), 'https://mcp-auth.granola.ai/oauth2/register',
        SERVICES['granola'].url,
    ),
    'cloudflare': Account(
        'Cloudflare', 'https://mcp.cloudflare.com/authorize', 'https://mcp.cloudflare.com/token',
        ('offline_access', 'user:read', 'account:read'), 'https://mcp.cloudflare.com/register', SERVICES['cloudflare'].url,
    ),
    'superhuman': Account(
        'Superhuman', 'https://mcp.auth.mail.superhuman.com/oauth2/authorize',
        'https://mcp.auth.mail.superhuman.com/oauth2/token', ('openid', 'profile', 'email', 'offline_access'),
        'https://mcp.auth.mail.superhuman.com/oauth2/register', SERVICES['superhuman'].url,
    ),
    'hunter': Account('Hunter', api_token_url='https://hunter.io/dashboard/api', token_header='X-API-Key', token_prefix=''),
    'context7': Account('Context7', api_token_url='https://context7.com/dashboard'),
    'github': Account('GitHub', api_token_url='https://github.com/settings/personal-access-tokens',
                      api_token_label='Personal access token'),
    'tavily': Account('Tavily', api_token_url='https://app.tavily.com/home'),
    'gemini': Account('Gemini', api_token_url='https://aistudio.google.com/app/apikey'),
    'googlephotos': Account('Google Photos', api_token_url='https://dashboard.composio.dev/',
                            api_token_label='Composio project API key'),
}


def mcp_headers(account: str, token: str) -> dict[str, str]:
    provider = ACCOUNTS[account]
    return {provider.token_header: provider.token_prefix + token, 'Accept-Encoding': 'gzip'}


async def _verify_remote_token(account: str, token: str) -> None:
    server = MCPServerStreamableHttp(name=account, params={
        'url': SERVICES[account].url, 'headers': mcp_headers(account, token), 'timeout': 8,
    }, client_session_timeout_seconds=8)
    try:
        async with asyncio.timeout(10), server:
            tools = await server.list_tools()
    except Exception:
        raise SourceUnavailable(f'{ACCOUNTS[account].name} could not verify the credential. Check it and try again.') from None
    if not tools:
        raise SourceUnavailable(f'{ACCOUNTS[account].name} returned no available tools for this credential.')


def _post(url: str, **options) -> dict:
    try:
        response = requests.post(url, timeout=12, allow_redirects=False, **options)
        if not 200 <= response.status_code < 300:
            raise SourceUnavailable(f'Authorization failed (HTTP {response.status_code}). Try reconnecting.')
        result = response.json()
        if not isinstance(result, dict) or result.get('error'):
            raise ValueError
        return result
    except (requests.RequestException, ValueError):
        raise SourceUnavailable('The provider could not complete authorization. Try reconnecting.') from None


class MCPConnections:
    def __init__(self, connections: ConnectionStore):
        self.state = connections.state
        self.cipher = connections.cipher
        self.refresh_lock = Lock()
        with self.state.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS mcp_accounts (
                    account TEXT PRIMARY KEY, secret BLOB NOT NULL, revision TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mcp_access (service TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS mcp_preferences (name TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS mcp_pending (
                    purpose TEXT NOT NULL, key TEXT NOT NULL, secret BLOB NOT NULL, expires REAL NOT NULL,
                    PRIMARY KEY (purpose, key)
                );
            ''')

    def _pack(self, data: dict) -> bytes:
        return self.cipher.encrypt(json.dumps(data).encode())

    def _unpack(self, data: bytes) -> dict:
        try:
            return json.loads(self.cipher.decrypt(data))
        except (InvalidToken, ValueError):
            raise SourceUnavailable('Could not unlock the saved agent authorization.') from None

    def stash(self, purpose: str, data: dict, lifetime: int = 900) -> str:
        key = secrets.token_urlsafe(32)
        now = time()
        with self.state.connect() as db:
            db.execute('DELETE FROM mcp_pending WHERE expires <= ?', (now,))
            db.execute('INSERT INTO mcp_pending VALUES (?, ?, ?, ?)',
                       (purpose, key, self._pack(data), now + lifetime))
        return key

    def pending(self, purpose: str, key: str, *, consume: bool = False) -> dict | None:
        args = (purpose, key, time())
        with self.state.connect() as db:
            if consume:
                row = db.execute('DELETE FROM mcp_pending WHERE purpose=? AND key=? AND expires>? RETURNING secret',
                                 args).fetchone()
            else:
                row = db.execute('SELECT secret FROM mcp_pending WHERE purpose=? AND key=? AND expires>?',
                                 args).fetchone()
        return self._unpack(row[0]) if row else None

    def enabled(self) -> bool:
        with self.state.connect() as db:
            return db.execute("SELECT 1 FROM mcp_preferences WHERE name='slack_agent'").fetchone() is not None

    def set_enabled(self, enabled: bool) -> None:
        with self.state.connect() as db:
            if enabled:
                db.execute("INSERT OR IGNORE INTO mcp_preferences VALUES ('slack_agent')")
            else:
                db.execute("DELETE FROM mcp_preferences WHERE name='slack_agent'")
                db.execute("DELETE FROM mcp_pending WHERE purpose='approval'")

    def connected(self) -> set[str]:
        with self.state.connect() as db:
            return {row[0] for row in db.execute('SELECT account FROM mcp_accounts')}

    def snapshot(self) -> dict[str, str]:
        with self.state.connect() as db:
            accounts = {row[0]: row[1:] for row in db.execute('SELECT account, revision, secret FROM mcp_accounts')}
            enabled = {row[0] for row in db.execute('SELECT service FROM mcp_access')}
        google_grant = accounts.get('google')
        scopes = ()
        if google_grant and any(SERVICES[key].google_scopes for key in enabled if key in SERVICES):
            try:
                scopes = self._unpack(google_grant[1]).get('scopes', ())
            except SourceUnavailable:
                pass
        return {key: accounts[service.account][0] for key, service in SERVICES.items()
                if key in enabled and service.account in accounts and set(service.google_scopes).issubset(scopes)}

    def scope_current(self, service: str) -> bool:
        provider = SERVICES[service]
        if not provider.google_scopes:
            return True
        try:
            credentials = self._credentials('google')
        except SourceUnavailable:
            return False
        return bool(credentials and set(provider.google_scopes).issubset(credentials.get('scopes', ())))

    def set_access(self, service: str, enabled: bool) -> None:
        with self.state.connect() as db:
            if enabled:
                provider = SERVICES[service]
                row = db.execute('SELECT secret FROM mcp_accounts WHERE account=?', (provider.account,)).fetchone()
                if not row:
                    raise SourceUnavailable('Connect this account first.')
                if provider.google_scopes and not set(provider.google_scopes).issubset(
                    self._unpack(row[0]).get('scopes', ())
                ):
                    raise SourceUnavailable(f'Authorize {provider.name} in Google Workspace before enabling it.')
                db.execute('INSERT OR IGNORE INTO mcp_access VALUES (?)', (service,))
            else:
                db.execute('DELETE FROM mcp_access WHERE service=?', (service,))
            db.execute("DELETE FROM mcp_pending WHERE purpose='approval'")

    def disconnect(self, account: str) -> None:
        with self.state.connect() as db:
            db.execute('DELETE FROM mcp_accounts WHERE account=?', (account,))
            db.executemany('DELETE FROM mcp_access WHERE service=?',
                           [(key,) for key, service in SERVICES.items() if service.account == account])
            db.execute("DELETE FROM mcp_pending WHERE purpose IN ('approval', ?)", ('oauth:' + account,))

    def _credentials(self, account: str) -> dict | None:
        with self.state.connect() as db:
            row = db.execute('SELECT secret FROM mcp_accounts WHERE account=?', (account,)).fetchone()
        if row:
            return self._unpack(row[0])
        return None

    def google_client(self) -> tuple[str, str] | None:
        credentials = self._credentials('google')
        if credentials:
            return credentials['client_id'], credentials['client_secret']
        return None

    def start(self, account: str, redirect_uri: str, client_id: str = '', client_secret: str = '', *,
              service: str = '') -> tuple[str, str]:
        provider = ACCOUNTS[account]
        if provider.api_token_url:
            raise SourceUnavailable(f'Enter credentials for {provider.name} in Connections.')
        scopes = provider.scopes
        if service and (account != 'google' or service not in SERVICES or SERVICES[service].account != account):
            raise SourceUnavailable('Choose a Google Workspace service to authorize.')
        if provider.register:
            registration = _post(provider.register, json={
                'client_name': 'Promotheus', 'redirect_uris': [redirect_uri],
                'grant_types': ['authorization_code', 'refresh_token'], 'response_types': ['code'],
                'scope': ' '.join(provider.scopes), 'token_endpoint_auth_method': 'client_secret_post',
            })
            client_id, client_secret = registration.get('client_id'), registration.get('client_secret')
        elif not client_id and not client_secret:
            client_id, client_secret = self.google_client() or ('', '')
        if not client_id or not client_secret:
            if provider.register:
                raise SourceUnavailable(f'{provider.name} did not return usable OAuth registration credentials.')
            raise SourceUnavailable('Enter the OAuth client ID and secret from Google’s personal-mode setup.')
        if account == 'google':
            previous = self._credentials('google') or {}
            extra = SERVICES[service].google_scopes if service else ()
            if service == 'gmail':
                extra += google_scopes('gmail.settings.basic')
            scopes = tuple(dict.fromkeys((*scopes, *previous.get('scopes', ()), *extra)))
        verifier = secrets.token_urlsafe(48)
        challenge = urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        pending = {'client_id': client_id, 'client_secret': client_secret, 'verifier': verifier,
                   'redirect_uri': redirect_uri}
        state = self.stash('oauth:' + account, pending)
        params = dict(client_id=client_id, redirect_uri=redirect_uri, scope=' '.join(scopes),
                      response_type='code', state=state, code_challenge=challenge, code_challenge_method='S256')
        if provider.resource:
            params['resource'] = provider.resource
        else:
            params.update(access_type='offline', prompt='consent', include_granted_scopes='true')
        return provider.authorize + '?' + urlencode(params), state

    def finish(self, account: str, state: str, code: str) -> None:
        pending = self.pending('oauth:' + account, state, consume=True)
        if not pending or not code:
            raise SourceUnavailable('This sign-in ended or expired. Start again from Connections.')
        provider = ACCOUNTS[account]
        tokens = self._exchange(provider, pending, grant_type='authorization_code', code=code,
                                code_verifier=pending['verifier'], redirect_uri=pending['redirect_uri'])
        self._save_credentials(account, tokens)

    def connect_cora(self, token: str) -> None:
        if not token or len(token) > 4096 or any(char.isspace() for char in token):
            raise SourceUnavailable('Enter a valid Cora API token.')
        run_cora(token, 'whoami', '--format', 'json')
        self._save_credentials('cora', {'access_token': token, 'expires': None})

    def connect_api_token(self, account: str, token: str) -> None:
        provider = ACCOUNTS[account]
        if not provider.api_token_url:
            raise SourceUnavailable(f'Use {provider.name} sign-in in Connections.')
        if not token or len(token) > 4096 or any(ord(char) < 33 or ord(char) > 126 for char in token):
            raise SourceUnavailable(f'Enter a valid {provider.name} {provider.api_token_label.lower()}.')
        if account == 'cora':
            self.connect_cora(token)
            return
        if account == 'googlephotos':
            raise SourceUnavailable('Finish the Google Photos authorization with Composio in Connections.')
        if account == 'gemini':
            from .gemini_mcp import validate_api_key

            validate_api_key(token)
        else:
            asyncio.run(_verify_remote_token(account, token))
        self._save_credentials(account, {'access_token': token, 'expires': None})

    def save_composio_photos(self, credential: str) -> None:
        self._save_credentials('googlephotos', {'access_token': credential, 'expires': None})

    def _save_credentials(self, account: str, tokens: dict) -> None:
        with self.state.connect() as db:
            db.execute('''INSERT INTO mcp_accounts VALUES (?, ?, ?)
                          ON CONFLICT(account) DO UPDATE SET secret=excluded.secret, revision=excluded.revision''',
                       (account, self._pack(tokens), secrets.token_hex(16)))
            db.execute("DELETE FROM mcp_pending WHERE purpose='approval'")

    @staticmethod
    def _exchange(provider: Account, credentials: dict, **grant) -> dict:
        keys = {key: credentials[key] for key in ('client_id', 'client_secret')}
        if provider.resource:
            grant['resource'] = provider.resource
        data = _post(provider.token, data={**keys, **grant}, headers={'Accept': 'application/json'})
        token = data.get('access_token')
        if not isinstance(token, str) or not token or any(char.isspace() for char in token):
            raise SourceUnavailable('The provider did not return a usable access token.')
        try:
            expires = time() + int(data['expires_in']) if data.get('expires_in') is not None else None
        except (ValueError, TypeError, OverflowError):
            raise SourceUnavailable('The provider returned an invalid token expiration.') from None
        scope = data.get('scope')
        scopes = scope.split() if isinstance(scope, str) else credentials.get('scopes', ())
        return {**keys, 'access_token': token, 'expires': expires, 'scopes': scopes,
                'refresh_token': data.get('refresh_token') or credentials.get('refresh_token')}

    def access_token(self, key: str, revision: str) -> str:
        account = SERVICES[key].account
        with self.refresh_lock:
            with self.state.connect() as db:
                row = db.execute('''SELECT secret FROM mcp_accounts WHERE account=? AND revision=?
                                    AND EXISTS (SELECT 1 FROM mcp_access WHERE service=?)''',
                                 (account, revision, key)).fetchone()
            if not row:
                raise SourceUnavailable('Access to this connection changed. Start a new request.')
            credentials = self._unpack(row[0])
            if not set(SERVICES[key].google_scopes).issubset(credentials.get('scopes', ())):
                raise SourceUnavailable(f'Reconnect Google Workspace for {SERVICES[key].name}.')
            if credentials['expires'] is None or credentials['expires'] > time() + 60:
                return credentials['access_token']
            if not credentials.get('refresh_token'):
                raise SourceUnavailable(f'Reconnect {ACCOUNTS[account].name} in Connections.')
            tokens = self._exchange(ACCOUNTS[account], credentials, grant_type='refresh_token',
                                    refresh_token=credentials['refresh_token'])
            with self.state.connect() as db:
                if not db.execute('UPDATE mcp_accounts SET secret=? WHERE account=? AND revision=?',
                                  (self._pack(tokens), account, revision)).rowcount:
                    raise SourceUnavailable('Access to this connection changed. Start a new request.')
            if not set(SERVICES[key].google_scopes).issubset(tokens.get('scopes', ())):
                raise SourceUnavailable(f'Reconnect Google Workspace for {SERVICES[key].name}.')
            return tokens['access_token']
