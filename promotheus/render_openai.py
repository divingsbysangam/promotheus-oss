"""Use Render's rotating subject token to obtain short-lived OpenAI credentials."""

from pathlib import Path
import re
from threading import Lock
from time import time

import requests

from .config import Settings
from .sources import SourceUnavailable


TOKEN_ENDPOINT = "https://auth.openai.com/oauth/token"
JWT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
BEARER = re.compile(r"[A-Za-z0-9._~+/=-]+")
MAX_SUBJECT_TOKEN_LENGTH = 32_768


class _WorkloadTokenCache:
    def __init__(self) -> None:
        self._lock = Lock()
        self._identity: tuple[str, str, Path] | None = None
        self._token = ""
        self._refresh_at = 0.0

    def get(self, provider_id: str, account_id: str, token_file: Path) -> str:
        identity = (provider_id, account_id, token_file)
        with self._lock:
            if self._identity == identity and time() < self._refresh_at:
                return self._token
            token, expiration, now = _exchange(*identity)
            self._identity = identity
            self._token = token
            self._refresh_at = expiration - min(60.0, (expiration - now) / 10)
            return token


def _exchange(provider_id: str, account_id: str, token_file: Path) -> tuple[str, int, float]:
    try:
        with token_file.open(encoding="ascii") as source:
            raw = source.read(MAX_SUBJECT_TOKEN_LENGTH + 1)
    except (OSError, UnicodeError):
        raise SourceUnavailable("Promotheus could not read the Render identity token.") from None
    subject = raw.strip()
    if len(raw) > MAX_SUBJECT_TOKEN_LENGTH or not JWT.fullmatch(subject):
        raise SourceUnavailable("Render did not supply a valid OpenAI identity token.")

    try:
        response = requests.post(
            TOKEN_ENDPOINT,
            json={
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
                "subject_token": subject,
                "identity_provider_id": provider_id,
                "service_account_id": account_id,
            },
            allow_redirects=False,
            timeout=(4, 10),
        )
        if response.status_code != 200:
            raise SourceUnavailable(f"OpenAI rejected the Render identity exchange (HTTP {response.status_code}).")
        result = response.json()
    except (requests.RequestException, ValueError):
        raise SourceUnavailable("Could not exchange the Render identity token with OpenAI.") from None

    now = time()
    if isinstance(result, dict):
        token, expiration, token_type = result.get("access_token"), result.get("expires_at"), result.get("token_type")
        if (isinstance(token, str) and BEARER.fullmatch(token) and type(expiration) is int
                and expiration > now and isinstance(token_type, str) and token_type.lower() == "bearer"):
            return token, expiration, now
    raise SourceUnavailable("OpenAI did not return a usable workload access token.")


_workload_tokens = _WorkloadTokenCache()


def openai_bearer(settings: Settings) -> str:
    if settings.openai_auth_mode == "api_key":
        if not settings.openai_api_key:
            raise SourceUnavailable("Set OPENAI_API_KEY to use this feature.")
        return settings.openai_api_key
    if settings.openai_auth_mode == "render_oidc" and settings.openai_identity_token_file is not None:
        return _workload_tokens.get(settings.openai_identity_provider_id, settings.openai_service_account_id,
                                    settings.openai_identity_token_file)
    raise SourceUnavailable("OpenAI authentication is incomplete in Promotheus’s server settings.")
