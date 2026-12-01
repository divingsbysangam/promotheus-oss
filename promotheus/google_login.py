"""Google identity for the Connections dashboard, independent of Workspace tool grants."""

from base64 import urlsafe_b64encode
import hashlib
import json
import secrets
from urllib.parse import urlencode

from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.id_token import verify_oauth2_token

from .mcp_connections import ACCOUNTS, MCPConnections, _post
from .sources import SourceUnavailable


PURPOSE = 'dashboard:google'
TRANSFER = 'dashboard:google:transfer'


class GoogleLogin:
    def __init__(self, mcp: MCPConnections):
        self.mcp = mcp
        with mcp.state.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS dashboard_google_login (
                id INTEGER PRIMARY KEY CHECK (id = 1), subject TEXT NOT NULL, client BLOB NOT NULL
            )''')

    def subject(self) -> str | None:
        with self.mcp.state.connect() as db:
            row = db.execute('SELECT subject FROM dashboard_google_login WHERE id = 1').fetchone()
        return row[0] if row else None

    def start(self, redirect_uri: str, return_url: str, *, enroll: bool) -> tuple[str, str]:
        with self.mcp.state.connect() as db:
            row = db.execute('SELECT client FROM dashboard_google_login WHERE id = 1').fetchone()
        if enroll and not row:
            client = self.mcp.google_client()
        elif not enroll and row:
            client = json.loads(self.mcp.cipher.decrypt(row[0]))
        else:
            client = None
        if not client:
            raise SourceUnavailable('Connect Google Workspace before setting up Google sign-in.')
        verifier = secrets.token_urlsafe(48)
        nonce = secrets.token_urlsafe(32)
        state = self.mcp.stash(PURPOSE, {'client': client, 'redirect_uri': redirect_uri, 'return_url': return_url,
                                         'enroll': enroll, 'verifier': verifier, 'nonce': nonce}, lifetime=600)
        challenge = urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        params = dict(client_id=client[0], redirect_uri=redirect_uri, scope='openid email', response_type='code',
                      state=state, nonce=nonce, code_challenge=challenge, code_challenge_method='S256',
                      prompt='select_account')
        return f'{ACCOUNTS["google"].authorize}?{urlencode(params)}', state

    def relay(self, state: str, code: str) -> str | None:
        pending = self.mcp.pending(PURPOSE, state)
        if not pending:
            return None
        # The initiating browser must present its original host-only session to redeem this ticket.
        ticket = self.mcp.stash(TRANSFER, {'state': state, 'code': code}, lifetime=120)
        return f'{pending["return_url"]}?{urlencode(dict(state=state, ticket=ticket))}'

    def finish(self, state: str, ticket: str, return_url: str, *, can_enroll: bool) -> str:
        pending = self.mcp.pending(PURPOSE, state, consume=True)
        transfer = self.mcp.pending(TRANSFER, ticket, consume=True)
        if (not pending or not transfer or transfer['state'] != state or not transfer['code']
                or pending['return_url'] != return_url or (pending['enroll'] and not can_enroll)):
            raise SourceUnavailable('This Google sign-in expired. Start again.')
        client_id, client_secret = pending['client']
        tokens = _post(ACCOUNTS['google'].token, data={
            'client_id': client_id, 'client_secret': client_secret, 'grant_type': 'authorization_code',
            'code': transfer['code'], 'code_verifier': pending['verifier'], 'redirect_uri': pending['redirect_uri'],
        }, headers={'Accept': 'application/json'})
        try:
            claims = verify_oauth2_token(tokens['id_token'], Request(), audience=client_id)
        except (ValueError, GoogleAuthError, KeyError, TypeError):
            raise SourceUnavailable('Google could not verify your sign-in. Start again.') from None
        subject = claims.get('sub')
        verified = claims.get('email_verified')
        if (not isinstance(subject, str) or not subject or not claims.get('email')
                or (verified is not True and verified != 'true')
                or claims.get('nonce') != pending['nonce']):
            raise SourceUnavailable('Google could not verify your sign-in. Start again.')
        with self.mcp.state.connect() as db:
            if pending['enroll']:
                db.execute('INSERT OR IGNORE INTO dashboard_google_login VALUES (1, ?, ?)',
                           (subject, self.mcp.cipher.encrypt(json.dumps(pending['client']).encode())))
            owner = db.execute('SELECT subject FROM dashboard_google_login WHERE id = 1').fetchone()
        if not owner or not secrets.compare_digest(owner[0], subject):
            raise SourceUnavailable('Choose the Google account linked to Promotheus.')
        return subject
