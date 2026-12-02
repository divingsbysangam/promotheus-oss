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

from . import github_oauth
from .connections import ConnectionStore
from .cora_mcp import run_cora
from . import mcp_registry, mcp_registry_oauth
from .routines import RoutineStore
from .sources import SourceUnavailable
from . import spotify_mcp
from .memory import PersonalMemory
from .managed_store import ManagedStore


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
    'hunter': Service('hunter', 'Hunter', 'https://mcp.hunter.io/mcp'),
    'context7': Service('context7', 'Context7', 'https://mcp.context7.com/mcp'),
    'github': Service('github', 'GitHub', github_oauth.MCP_URL),
    'tavily': Service('tavily', 'Tavily', 'https://mcp.tavily.com/mcp/', tool_timeout=60),
    'gemini': Service('gemini', 'Gemini', '', tool_timeout=40),
    'googlephotos': Service('googlephotos', 'Google Photos', '', tool_timeout=35),
    'spotify': Service('spotify', 'Spotify', ''),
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
    pkce_public: bool = False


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
    'hunter': Account('Hunter', api_token_url='https://hunter.io/dashboard/api', token_header='X-API-Key', token_prefix=''),
    'context7': Account('Context7', api_token_url='https://context7.com/dashboard'),
    'github': Account('GitHub'),
    'tavily': Account('Tavily', api_token_url='https://app.tavily.com/home'),
    'gemini': Account('Gemini', api_token_url='https://aistudio.google.com/app/apikey'),
    'googlephotos': Account('Google Photos', api_token_url='https://dashboard.composio.dev/',
                            api_token_label='Composio project API key'),
    'spotify': Account('Spotify', 'https://accounts.spotify.com/authorize', 'https://accounts.spotify.com/api/token',
                       spotify_mcp.SCOPES, pkce_public=True),
}


def mcp_headers(account: str, token: str) -> dict[str, str]:
    provider = ACCOUNTS[account]
    return {provider.token_header: provider.token_prefix + token, 'Accept-Encoding': 'gzip'}


async def _verify_remote_token(account: str, token: str, *, github_app: bool = False) -> None:
    headers = mcp_headers(account, token)
    if github_app:
        headers['X-MCP-Toolsets'] = github_oauth.TOOLSETS
    server = MCPServerStreamableHttp(name=account, params={
        'url': SERVICES[account].url, 'headers': headers, 'timeout': 8,
    }, client_session_timeout_seconds=8)
    try:
        async with asyncio.timeout(10), server:
            tools = await server.list_tools()
    except Exception:
        if github_app:
            raise SourceUnavailable(
                'GitHub verified your repository access, but GitHub MCP could not start. Check GitHub MCP access.'
            ) from None
        raise SourceUnavailable(f'{ACCOUNTS[account].name} could not verify the credential. Check it and try again.') from None
    if not tools:
        raise SourceUnavailable(f'{ACCOUNTS[account].name} returned no available tools for this credential.')
    if github_app and not {'pull_request_read', 'get_file_contents'}.issubset(
        tool.name for tool in tools if github_oauth.repository_tool(tool)
    ):
        raise SourceUnavailable('GitHub did not expose both file and pull-request tools for this installation.')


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
        self.routines = RoutineStore(self.state, self._pack, self._unpack)
        self.memory = PersonalMemory(self.state, self._pack, self._unpack)
        self.managed = ManagedStore(self.state, self._pack, self._unpack)
        with self.state.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS mcp_accounts (
                    account TEXT PRIMARY KEY, secret BLOB NOT NULL, revision TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mcp_access (service TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS mcp_preferences (name TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS mcp_custom (key TEXT PRIMARY KEY, remote TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS mcp_github_app (
                    id INTEGER PRIMARY KEY CHECK (id=1), secret BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mcp_github_setup (
                    id INTEGER PRIMARY KEY CHECK (id=1), stage TEXT NOT NULL, notice TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS agent_threads (
                    channel TEXT NOT NULL, thread TEXT NOT NULL, checkpoint BLOB NOT NULL,
                    PRIMARY KEY (channel, thread)
                );
                CREATE TABLE IF NOT EXISTS agent_thread_messages (
                    channel TEXT NOT NULL, thread TEXT NOT NULL, ts TEXT NOT NULL, message BLOB NOT NULL,
                    PRIMARY KEY (channel, thread, ts)
                );
                CREATE TABLE IF NOT EXISTS personal_preferences (
                    name TEXT PRIMARY KEY, data BLOB NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS managed_sessions (scope TEXT PRIMARY KEY, session TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS managed_runs (
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, status TEXT NOT NULL, payload BLOB NOT NULL,
                    session TEXT, previous_turn TEXT, turn TEXT, output BLOB,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS managed_runs_scope ON managed_runs(scope);
                CREATE TABLE IF NOT EXISTS managed_calls (
                    session TEXT NOT NULL, call TEXT NOT NULL, status TEXT NOT NULL, result BLOB,
                    PRIMARY KEY(session,call)
                );
                CREATE TABLE IF NOT EXISTS managed_run_reviews (
                    run TEXT PRIMARY KEY, call TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mcp_pending (
                    purpose TEXT NOT NULL, key TEXT NOT NULL, secret BLOB NOT NULL, expires REAL NOT NULL,
                    PRIMARY KEY (purpose, key)
                );
            ''')
            db.execute("DELETE FROM mcp_access WHERE service='superhuman'")
            db.execute("DELETE FROM mcp_accounts WHERE account='superhuman'")
            db.execute("DELETE FROM mcp_pending WHERE purpose='oauth:superhuman'")

    def _pack(self, data: dict) -> bytes:
        return self.cipher.encrypt(json.dumps(data).encode())

    def _unpack(self, data: bytes) -> dict:
        try:
            return json.loads(self.cipher.decrypt(data))
        except (InvalidToken, ValueError):
            raise SourceUnavailable('Could not unlock the saved agent authorization.') from None

    def task_context(self, channel: str, thread: str) -> dict:
        with self.state.connect() as db:
            row = db.execute('SELECT checkpoint FROM agent_threads WHERE channel=? AND thread=?',
                             (channel, thread)).fetchone()
        return self._unpack(row[0]) if row else {}

    def save_task_context(self, channel: str, thread: str, context: dict) -> None:
        with self.state.connect() as db:
            db.execute('''INSERT INTO agent_threads VALUES (?, ?, ?)
                          ON CONFLICT(channel, thread) DO UPDATE SET checkpoint=excluded.checkpoint''',
                       (channel, thread, self._pack(context)))

    def remember_thread_message(self, channel: str, thread: str, ts: str, role: str, text: str) -> None:
        with self.state.connect() as db:
            db.execute('INSERT OR IGNORE INTO agent_thread_messages VALUES (?, ?, ?, ?)',
                       (channel, thread, ts, self._pack({'role': role, 'content': text[:18000]})))
            db.execute('''DELETE FROM agent_thread_messages WHERE channel=? AND thread=? AND ts IN (
                              SELECT ts FROM agent_thread_messages WHERE channel=? AND thread=?
                              ORDER BY CAST(ts AS REAL) DESC LIMIT -1 OFFSET 24
                          )''', (channel, thread, channel, thread))

    def remembered_thread(self, channel: str, thread: str, before: str) -> list[dict]:
        with self.state.connect() as db:
            rows = db.execute('''SELECT message FROM agent_thread_messages WHERE channel=? AND thread=?
                                 AND CAST(ts AS REAL) < CAST(? AS REAL) ORDER BY CAST(ts AS REAL)''',
                              (channel, thread, before)).fetchall()
        recent = []
        remaining = 42000
        for row in reversed(rows):
            item = self._unpack(row[0])
            remaining -= len(item['content'])
            if remaining < 0:
                break
            recent.append(item)
        return recent[::-1]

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

    def latest_approval(self) -> tuple[str, str] | None:
        with self.state.connect() as db:
            row = db.execute("""SELECT key, secret FROM mcp_pending WHERE purpose='approval' AND expires>?
                ORDER BY rowid DESC LIMIT 1""", (time(),)).fetchone()
        if row:
            try:
                return row[0], self._unpack(row[1]).get('title', 'Review a pending action')
            except SourceUnavailable:
                pass
        return None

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

    def custom_remotes(self) -> dict[str, dict]:
        with self.state.connect() as db:
            return {key: json.loads(remote) for key, remote in db.execute('SELECT key, remote FROM mcp_custom')}

    def custom_remote(self, key: str) -> dict | None:
        with self.state.connect() as db:
            row = db.execute('SELECT remote FROM mcp_custom WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def custom_runtime(self, key: str, revision: str) -> tuple[dict, bool] | None:
        with self.state.connect() as db:
            row = db.execute('''SELECT remote, secret FROM mcp_custom
                                JOIN mcp_accounts ON account=key WHERE key=? AND revision=?''',
                             (key, revision)).fetchone()
        return (json.loads(row[0]), 'oauth' in self._unpack(row[1])) if row else None

    def connect_custom(self, remote: dict, tokens: dict) -> None:
        asyncio.run(mcp_registry.verify(remote, tokens['access_token'], oauth='oauth' in tokens))
        key = remote['key']
        with self.state.connect() as db:
            db.execute('''INSERT INTO mcp_custom VALUES (?, ?)
                          ON CONFLICT(key) DO UPDATE SET remote=excluded.remote''', (key, json.dumps(remote)))
            db.execute('''INSERT INTO mcp_accounts VALUES (?, ?, ?)
                          ON CONFLICT(account) DO UPDATE SET secret=excluded.secret, revision=excluded.revision''',
                       (key, self._pack(tokens), secrets.token_hex(16)))
            db.execute("DELETE FROM mcp_pending WHERE purpose='approval'")

    def snapshot(self) -> dict[str, str]:
        with self.state.connect() as db:
            accounts = {row[0]: row[1:] for row in db.execute('SELECT account, revision, secret FROM mcp_accounts')}
            enabled = {row[0] for row in db.execute('SELECT service FROM mcp_access')}
            custom = {row[0] for row in db.execute('SELECT key FROM mcp_custom')}
        google_grant = accounts.get('google')
        scopes = ()
        if google_grant and any(SERVICES[key].google_scopes for key in enabled if key in SERVICES):
            try:
                scopes = self._unpack(google_grant[1]).get('scopes', ())
            except SourceUnavailable:
                pass
        revisions = {key: accounts[service.account][0] for key, service in SERVICES.items()
                     if key in enabled and service.account in accounts and set(service.google_scopes).issubset(scopes)}
        revisions.update({key: accounts[key][0] for key in sorted(custom & enabled & accounts.keys())})
        return revisions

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
                db.execute('BEGIN IMMEDIATE')
                provider = SERVICES.get(service)
                account = provider.account if provider else service
                row = db.execute('SELECT secret FROM mcp_accounts WHERE account=?', (account,)).fetchone()
                if not row:
                    raise SourceUnavailable('Connect this account first.')
                if provider and provider.google_scopes and not set(provider.google_scopes).issubset(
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
            db.execute('DELETE FROM mcp_access WHERE service=? AND EXISTS (SELECT 1 FROM mcp_custom WHERE key=?)',
                       (account, account))
            db.execute('DELETE FROM mcp_custom WHERE key=?', (account,))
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

    def github_app(self) -> dict | None:
        with self.state.connect() as db:
            row = db.execute('SELECT secret FROM mcp_github_app WHERE id=1').fetchone()
        return self._unpack(row[0]) if row else None

    def save_github_app(self, app: dict) -> None:
        with self.state.connect() as db:
            if not db.execute('INSERT OR IGNORE INTO mcp_github_app VALUES (1, ?)', (self._pack(app),)).rowcount:
                raise SourceUnavailable('A GitHub App is already registered for this dashboard.')

    def github_overview(self) -> dict:
        app = self.github_app()
        credentials = self._credentials('github') or {}
        with self.state.connect() as db:
            setup = db.execute('SELECT stage, notice FROM mcp_github_setup WHERE id=1').fetchone()
        return {
            'registered': bool(app),
            'origin': app['origin'] if app else '',
            'repositories': credentials.get('repositories', []),
            'repository_selection': credentials.get('repository_selection', 'selected'),
            'settings': credentials.get('settings', []),
            'login': credentials.get('login', ''),
            'stage': setup[0] if setup else '',
            'notice': setup[1] if setup else '',
        }

    def set_github_setup(self, stage: str, notice: str = '') -> None:
        with self.state.connect() as db:
            db.execute('''INSERT INTO mcp_github_setup VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET stage=excluded.stage, notice=excluded.notice''',
                (stage, notice))

    def finish_github(self, app: dict, code: str, verifier: str, redirect_uri: str) -> None:
        tokens = github_oauth.exchange(app, code=code, code_verifier=verifier, redirect_uri=redirect_uri)
        selection = github_oauth.authorized_repositories(tokens['access_token'], app['id'])
        login = github_oauth.user_login(tokens['access_token'])
        self.set_github_setup('Verifying tools')
        asyncio.run(_verify_remote_token('github', tokens['access_token'], github_app=True))
        self._save_credentials('github', {**tokens, **selection, 'github_app': app['id'], 'login': login})

    def github_scope(self, token: str, revision: str) -> frozenset[str] | None:
        with self.state.connect() as db:
            row = db.execute("SELECT secret FROM mcp_accounts WHERE account='github' AND revision=?",
                             (revision,)).fetchone()
        if not row:
            raise SourceUnavailable('GitHub access changed. Start a new request.')
        credentials = self._unpack(row[0])
        if not credentials.get('github_app'):
            return None
        selection = github_oauth.authorized_repositories(token, credentials['github_app'])
        return frozenset(repo.casefold() for repo in selection['repositories'])

    def refresh_github_repositories(self) -> None:
        with self.state.connect() as db:
            row = db.execute("SELECT secret, revision FROM mcp_accounts WHERE account='github'").fetchone()
        credentials = self._unpack(row[0]) if row else {}
        if not credentials.get('github_app'):
            raise SourceUnavailable('Sign in with GitHub before refreshing repositories.')
        revision = row[1]
        token = self.access_token('github', revision, require_enabled=False)
        selection = github_oauth.authorized_repositories(token, credentials['github_app'])
        with self.state.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute("SELECT secret FROM mcp_accounts WHERE account='github' AND revision=?",
                                 (revision,)).fetchone()
            if not current:
                raise SourceUnavailable('GitHub access changed. Open Connections again.')
            db.execute("UPDATE mcp_accounts SET secret=? WHERE account='github' AND revision=?",
                       (self._pack({**self._unpack(current[0]), **selection}), revision))

    def start(self, account: str, redirect_uri: str, client_id: str = '', client_secret: str = '', *,
              service: str = '') -> tuple[str, str]:
        if account == 'github':
            raise SourceUnavailable('Use the GitHub App sign-in in Connections.')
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
        elif account == 'google' and not client_id and not client_secret:
            client_id, client_secret = self.google_client() or ('', '')
        if not client_id or (not provider.pkce_public and not client_secret):
            if provider.register:
                raise SourceUnavailable(f'{provider.name} did not return usable OAuth registration credentials.')
            if provider.pkce_public:
                raise SourceUnavailable(f'Enter the OAuth client ID from the {provider.name} developer dashboard.')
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
        elif account == 'google':
            params.update(access_type='offline', prompt='consent', include_granted_scopes='true')
        return provider.authorize + '?' + urlencode(params), state

    def finish(self, account: str, state: str, code: str) -> None:
        pending = self.pending('oauth:' + account, state, consume=True)
        if not pending or not code:
            raise SourceUnavailable('This sign-in ended or expired. Start again from Connections.')
        provider = ACCOUNTS[account]
        tokens = self._exchange(provider, pending, grant_type='authorization_code', code=code,
                                code_verifier=pending['verifier'], redirect_uri=pending['redirect_uri'])
        if account == 'spotify':
            self._save_spotify(tokens)
            return
        self._save_credentials(account, tokens)

    def import_spotify(self, raw: bytes) -> None:
        if len(raw) > spotify_mcp.MAX_CREDENTIAL_BYTES:
            raise SourceUnavailable('Choose a Spotify token JSON file smaller than 16 KB.')
        try:
            document = json.loads(raw)
            client_id = document['client_id']
            refresh_token = document['refresh_token']
            scope = document.get('scope', '')
        except (TypeError, KeyError, ValueError, AttributeError, RecursionError):
            raise SourceUnavailable('Choose a Spotify token JSON file with a client ID and refresh token.') from None
        if not (isinstance(client_id, str) and 1 <= len(client_id) <= 128 and client_id.isalnum()
                and isinstance(refresh_token, str) and 1 <= len(refresh_token) <= 8192
                and all(33 <= ord(character) <= 126 for character in refresh_token) and isinstance(scope, str)):
            raise SourceUnavailable('The Spotify token file contains invalid OAuth credentials.')
        credentials = {'client_id': client_id, 'refresh_token': refresh_token, 'scopes': scope.split()}
        tokens = self._exchange(ACCOUNTS['spotify'], credentials, grant_type='refresh_token', refresh_token=refresh_token)
        self._save_spotify(tokens)

    def _save_spotify(self, tokens: dict) -> None:
        if not tokens['refresh_token'] or not set(spotify_mcp.SCOPES).issubset(tokens['scopes']):
            raise SourceUnavailable('Reconnect Spotify and grant the requested playlist permissions.')
        spotify_mcp.validate_access(tokens['access_token'])
        self._save_credentials('spotify', tokens)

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
        keys = {'client_id': credentials['client_id']}
        if not provider.pkce_public:
            keys['client_secret'] = credentials['client_secret']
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

    def access_token(self, key: str, revision: str, *, require_enabled: bool = True) -> str:
        service = SERVICES.get(key)
        account = service.account if service else key
        required_scopes = set(service.google_scopes) if service else set()
        with self.refresh_lock:
            with self.state.connect() as db:
                row = db.execute('''SELECT secret FROM mcp_accounts WHERE account=? AND revision=?
                                    AND (NOT ? OR EXISTS (SELECT 1 FROM mcp_access WHERE service=?))''',
                                 (account, revision, require_enabled, key)).fetchone()
            if not row:
                raise SourceUnavailable('Access to this connection changed. Start a new request.')
            credentials = self._unpack(row[0])
            if not required_scopes.issubset(credentials.get('scopes', ())):
                raise SourceUnavailable(f'Reconnect Google Workspace for {service.name}.')
            if credentials['expires'] is None or credentials['expires'] > time() + 60:
                return credentials['access_token']
            if not credentials.get('refresh_token'):
                name = ACCOUNTS[account].name if service else 'this MCP server'
                raise SourceUnavailable(f'Reconnect {name} in Connections.')
            if account == 'github' and credentials.get('github_app'):
                app = self.github_app()
                if not app or app['id'] != credentials['github_app']:
                    raise SourceUnavailable('Reconnect the GitHub App in Connections.')
                tokens = {**credentials, **github_oauth.exchange(app, grant_type='refresh_token',
                                                                 refresh_token=credentials['refresh_token'])}
            elif service:
                tokens = self._exchange(ACCOUNTS[account], credentials, grant_type='refresh_token',
                                        refresh_token=credentials['refresh_token'])
            else:
                tokens = mcp_registry_oauth.exchange(credentials['oauth'], refresh_token=credentials['refresh_token'])
            with self.state.connect() as db:
                if not db.execute('UPDATE mcp_accounts SET secret=? WHERE account=? AND revision=?',
                                  (self._pack(tokens), account, revision)).rowcount:
                    raise SourceUnavailable('Access to this connection changed. Start a new request.')
            if not required_scopes.issubset(tokens.get('scopes', ())):
                raise SourceUnavailable(f'Reconnect Google Workspace for {service.name}.')
            return tokens['access_token']
