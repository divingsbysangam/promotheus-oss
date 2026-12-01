import base64
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from urllib.parse import quote, urlsplit

from cryptography.fernet import Fernet, InvalidToken
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials
import requests

from .config import Settings
from .slack_text import escape_text
from .sources import CALENDAR_SCOPES, HTTP_TIMEOUT, SourceUnavailable
from .state import State


@dataclass(frozen=True)
class Provider:
    name: str
    mark: str
    description: str
    slack_use: str
    setup_url: str = ""


PROVIDERS = {
    "calendar": Provider("Google Calendar", "31", "Events on your selected calendar", "Daily brief"),
    "todoist": Provider(
        "Todoist", "✓", "Active tasks, due dates, and priorities", "Daily brief",
        "https://app.todoist.com/app/settings/integrations/developer",
    ),
    "notion": Provider(
        "Notion", "N", "Page and database titles shared with your integration", "Slack page search",
        "https://www.notion.so/my-integrations",
    ),
}
NOTION_API = "https://api.notion.com/v1/"
NOTION_VERSION = "2026-12-01"


@dataclass(frozen=True)
class Connection:
    connected: bool = False
    slack_enabled: bool = False
    account: str = ""
    checked_at: str = ""
    error: str = ""


def normalize_secret(provider: str, value: str) -> str:
    value = value.strip()
    if provider != "calendar":
        if not value or len(value) > 2048 or any(character.isspace() for character in value):
            raise SourceUnavailable("Enter the integration token.")
        return value

    try:
        data = json.loads(value)
        fields = ("client_id", "client_secret", "refresh_token")
        if not all(isinstance(data[key], str) and data[key] for key in fields):
            raise ValueError
        return json.dumps({key: data[key] for key in fields})
    except (ValueError, KeyError, TypeError):
        raise SourceUnavailable("Choose the authorized Google token JSON file.") from None


def check_connection(provider: str, credential: str, settings: Settings) -> str:
    try:
        if provider == "calendar":
            credentials = Credentials.from_authorized_user_info(json.loads(credential), scopes=CALENDAR_SCOPES)
            with AuthorizedSession(credentials, refresh_timeout=HTTP_TIMEOUT) as session:
                calendar_id = quote(settings.calendar_id, safe="")
                response = session.get(
                    f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events",
                    params={"maxResults": 1, "fields": "summary"},
                    timeout=HTTP_TIMEOUT,
                )
                response.raise_for_status()
                return response.json().get("summary") or settings.calendar_id
        if provider == "todoist":
            response = requests.get(
                "https://api.todoist.com/api/v1/user",
                headers={"Authorization": f"Bearer {credential}"},
                timeout=HTTP_TIMEOUT,
            )
            response.raise_for_status()
            data = response.json()
            return data.get("full_name") or data.get("email") or "Todoist account"
        response = requests.get(
            NOTION_API + "users/me", headers=_notion_headers(credential), timeout=HTTP_TIMEOUT
        )
        response.raise_for_status()
        data = response.json()
        return data.get("bot", {}).get("workspace_name") or data.get("name") or "Notion workspace"
    except requests.HTTPError as error:
        raise SourceUnavailable(
            f"{PROVIDERS[provider].name} returned HTTP {error.response.status_code}. Check the authorization."
        ) from None
    except (requests.RequestException, GoogleAuthError, ValueError, KeyError, AttributeError):
        raise SourceUnavailable(f"Could not verify {PROVIDERS[provider].name}. Check the connection.") from None


def notion_search(credential: str, query: str) -> str:
    if len(query) > 200:
        raise SourceUnavailable("Send a Notion title search of up to 200 characters.")
    try:
        response = requests.post(
            NOTION_API + "search", headers=_notion_headers(credential),
            json={"query": query, "page_size": 5}, timeout=HTTP_TIMEOUT,
        )
        response.raise_for_status()
        rows = response.json()["results"]
    except (requests.RequestException, KeyError, ValueError):
        raise SourceUnavailable("Could not search Notion. Check the connection.") from None

    results = []
    for row in rows:
        titles = row.get("title") or next(
            (property.get("title", []) for property in row.get("properties", {}).values()
             if property.get("type") == "title"), []
        )
        title = "".join(part.get("plain_text", "") for part in titles) or "Untitled"
        url = row.get("url") or ""
        label = escape_text(" ".join(title.split())[:120].replace("|", "¦"))
        if _notion_link(url):
            results.append(f"• <{url}|{label}>")
    return "\n".join(["*Notion matches*", *results]) if results else "No shared Notion titles matched."


def _notion_link(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return (
        parsed.scheme == "https" and parsed.hostname is not None
        and parsed.username is None
        and (parsed.hostname in {"notion.so", "notion.site"}
             or parsed.hostname.endswith((".notion.so", ".notion.site")))
        and not any(character.isspace() or character in "<>|" for character in url)
    )


def _notion_headers(credential: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {credential}", "Notion-Version": NOTION_VERSION}


class ConnectionStore:
    def __init__(self, state: State, encryption_key: str):
        self.state = state
        self.session_key = hashlib.sha256(b'promotheus/dashboard/session\0' + encryption_key.encode()).digest()
        key = base64.urlsafe_b64encode(hashlib.sha256(encryption_key.encode()).digest())
        self.cipher = Fernet(key)
        with state.connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS connections (
                    provider TEXT PRIMARY KEY,
                    credential BLOB,
                    slack_enabled INTEGER NOT NULL DEFAULT 0,
                    account TEXT NOT NULL DEFAULT '',
                    checked_at TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT ''
                )
            """)

    def seed(self, settings: Settings, calendar_json: str = "") -> None:
        if not calendar_json and settings.google_token_file.is_file():
            calendar_json = settings.google_token_file.read_text(encoding="utf-8")
        for provider, value in (("calendar", calendar_json), ("todoist", settings.todoist_token)):
            if value:
                credential = self._encrypt(normalize_secret(provider, value))
                with self.state.connect() as db:
                    db.execute(
                        "INSERT OR IGNORE INTO connections(provider, credential, slack_enabled) VALUES (?, ?, 1)",
                        (provider, credential),
                    )

    def _encrypt(self, credential: str) -> bytes:
        return self.cipher.encrypt(credential.encode())

    def _decrypt(self, value: bytes) -> str:
        try:
            return self.cipher.decrypt(value).decode()
        except InvalidToken:
            raise SourceUnavailable("The saved credential cannot be unlocked. Reconnect this app.") from None

    def status(self, provider: str) -> Connection:
        with self.state.connect() as db:
            row = db.execute("""
                SELECT credential IS NOT NULL, slack_enabled, account, checked_at, error
                FROM connections WHERE provider = ?
            """, (provider,)).fetchone()
        return Connection(bool(row[0]), bool(row[1]), *row[2:]) if row else Connection()

    def for_slack(self, provider: str) -> str:
        with self.state.connect() as db:
            row = db.execute(
                "SELECT credential, slack_enabled FROM connections WHERE provider = ?", (provider,)
            ).fetchone()
        if not row or row[0] is None:
            raise SourceUnavailable(f"Connect {PROVIDERS[provider].name} in Promotheus settings.")
        if not row[1]:
            raise SourceUnavailable(f"Slack access to {PROVIDERS[provider].name} is paused.")
        return self._decrypt(row[0])

    def save(self, provider: str, value: str, settings: Settings) -> None:
        secret = normalize_secret(provider, value)
        account = check_connection(provider, secret, settings)
        with self.state.connect() as db:
            db.execute("""
                INSERT INTO connections(provider, credential, account, checked_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(provider) DO UPDATE SET credential=excluded.credential,
                    account=excluded.account, checked_at=excluded.checked_at, error=''
            """, (provider, self._encrypt(secret), account))

    def test(self, provider: str, settings: Settings) -> None:
        with self.state.connect() as db:
            row = db.execute("SELECT credential FROM connections WHERE provider = ?", (provider,)).fetchone()
        if not row or row[0] is None:
            raise SourceUnavailable("Connect this app first.")
        try:
            account = check_connection(provider, self._decrypt(row[0]), settings)
        except SourceUnavailable as error:
            with self.state.connect() as db:
                db.execute("""
                    UPDATE connections SET checked_at=CURRENT_TIMESTAMP, error=?
                    WHERE provider=? AND credential=?
                """, (str(error), provider, row[0]))
            raise
        with self.state.connect() as db:
            db.execute("""
                UPDATE connections SET account=?, checked_at=CURRENT_TIMESTAMP, error=''
                WHERE provider=? AND credential=?
            """, (account, provider, row[0]))

    def set_slack(self, provider: str, enabled: bool) -> None:
        with self.state.connect() as db:
            if not db.execute("""
                UPDATE connections SET slack_enabled=? WHERE provider=? AND credential IS NOT NULL
            """, (enabled, provider)).rowcount:
                raise SourceUnavailable("Connect this app first.")

    def disconnect(self, provider: str) -> None:
        with self.state.connect() as db:
            db.execute("""
                UPDATE connections SET credential=NULL, slack_enabled=0, account='', checked_at='', error=''
                WHERE provider=?
            """, (provider,))
