from dataclasses import dataclass
from datetime import time
import os
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv


WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    timezone: ZoneInfo
    brief_time: time
    brief_days: frozenset[int]
    calendar_id: str
    google_token_file: Path
    todoist_token: str
    state_db: Path
    slack_bot_token: str
    slack_app_token: str
    slack_user_id: str
    openai_api_key: str = ""
    openai_model: str = "gpt-4.1-mini"
    openai_research_model: str = "gpt-5.4-mini"
    brief_catchup_minutes: int | None = None
    openai_auth_mode: str = "api_key"
    openai_identity_provider_id: str = ""
    openai_service_account_id: str = ""
    openai_identity_token_file: Path | None = None
    slack_workspace_url: str = "https://app.slack.com/client"
    openai_agent_runtime: str = 'sdk'
    openai_managed_model: str = 'gpt-6-astra'
    scheduled_automation_writes: bool = False

    @classmethod
    def load(cls) -> "Settings":
        load_dotenv(".env")
        try:
            timezone = ZoneInfo(os.getenv("BRIEF_TIMEZONE", "UTC"))
        except (ValueError, ZoneInfoNotFoundError):
            raise ConfigError("BRIEF_TIMEZONE must be an IANA timezone such as UTC or America/New_York.") from None
        try:
            hour, minute = map(int, os.getenv("BRIEF_TIME", "09:00").split(":"))
            brief_time = time(hour, minute)
        except ValueError:
            raise ConfigError("BRIEF_TIME must be a 24-hour time such as 09:00.") from None
        try:
            brief_days = frozenset(
                WEEKDAYS.index(day.strip().lower())
                for day in os.getenv("BRIEF_DAYS", ",".join(WEEKDAYS)).split(",")
            )
        except ValueError:
            raise ConfigError("BRIEF_DAYS must be a comma-separated list of weekday abbreviations.") from None
        catchup = os.getenv("BRIEF_CATCHUP_MINUTES", "").strip()
        try:
            catchup_minutes = int(catchup) if catchup else None
            if catchup_minutes is not None and catchup_minutes < 1:
                raise ValueError
        except ValueError:
            raise ConfigError("BRIEF_CATCHUP_MINUTES must be a positive number of minutes.") from None
        openai_auth_mode = os.getenv("OPENAI_AUTH_MODE", "api_key").strip().lower()
        if openai_auth_mode not in {"api_key", "render_oidc"}:
            raise ConfigError("OPENAI_AUTH_MODE must be api_key or render_oidc.")
        runtime = os.getenv('OPENAI_AGENT_RUNTIME', 'sdk').strip().lower()
        if runtime not in {'sdk', 'managed'}:
            raise ConfigError('OPENAI_AGENT_RUNTIME must be sdk or managed.')
        automation_writes = os.getenv('SCHEDULED_AUTOMATION_WRITES', 'false').strip().lower()
        if automation_writes not in {'true', 'false'}:
            raise ConfigError('SCHEDULED_AUTOMATION_WRITES must be true or false.')
        identity_provider_id = os.getenv("OPENAI_IDENTITY_PROVIDER_ID", "").strip()
        service_account_id = os.getenv("OPENAI_SERVICE_ACCOUNT_ID", "").strip()
        identity_path = os.getenv("OPENAI_IDENTITY_TOKEN_FILE", "").strip()
        token_file = Path(identity_path) if identity_path else None
        if openai_auth_mode == "render_oidc" and (
            not identity_provider_id or not service_account_id or token_file is None or not token_file.is_absolute()
        ):
            raise ConfigError("Configure the OpenAI identity provider and service account on Render, then redeploy "
                              "so Render can supply the identity token file.")
        workspace_url = (os.getenv("SLACK_WORKSPACE_URL", "").strip() or "https://app.slack.com/client").rstrip("/")
        try:
            workspace = urlsplit(workspace_url)
            hostname = workspace.hostname or ""
            if (workspace.scheme != "https" or not hostname.endswith((".slack.com", ".slack-gov.com"))
                    or workspace.username is not None or workspace.port not in (None, 443)
                    or workspace.query or workspace.fragment or any(char.isspace() for char in workspace_url)):
                raise ValueError
        except ValueError:
            raise ConfigError("SLACK_WORKSPACE_URL must be an HTTPS Slack workspace URL.") from None
        return cls(
            timezone=timezone,
            brief_time=brief_time,
            brief_days=brief_days,
            calendar_id=os.getenv("GOOGLE_CALENDAR_ID", "primary"),
            google_token_file=Path(os.getenv("GOOGLE_TOKEN_FILE", ".local/google-token.json")).expanduser(),
            todoist_token=os.getenv("TODOIST_API_TOKEN", "").strip(),
            state_db=Path(os.getenv("STATE_DB", ".local/state.sqlite3")).expanduser(),
            slack_bot_token=os.getenv("SLACK_BOT_TOKEN", "").strip(),
            slack_app_token=os.getenv("SLACK_APP_TOKEN", "").strip(),
            slack_user_id=os.getenv("SLACK_USER_ID", "").strip(),
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
            openai_model=os.getenv("OPENAI_MODEL", "gpt-4.1-mini").strip(),
            openai_research_model=os.getenv("OPENAI_RESEARCH_MODEL", "gpt-5.4-mini").strip(),
            brief_catchup_minutes=catchup_minutes,
            openai_auth_mode=openai_auth_mode,
            openai_identity_provider_id=identity_provider_id,
            openai_service_account_id=service_account_id,
            openai_identity_token_file=token_file,
            slack_workspace_url=workspace_url,
            openai_agent_runtime=runtime,
            openai_managed_model=os.getenv('OPENAI_MANAGED_MODEL', 'gpt-6-astra').strip(),
            scheduled_automation_writes=automation_writes == 'true',
        )

    @property
    def openai_configured(self) -> bool:
        return bool(self.openai_api_key) or self.openai_auth_mode == "render_oidc"

    def require_slack(self) -> None:
        if not self.slack_bot_token.startswith("xoxb-"):
            raise ConfigError("Set SLACK_BOT_TOKEN to your Slack bot token (xoxb-…).")
        if not self.slack_app_token.startswith("xapp-"):
            raise ConfigError("Set SLACK_APP_TOKEN to your Slack app token (xapp-…).")
        if not self.slack_user_id.startswith(("U", "W")) or not self.slack_user_id.isalnum():
            raise ConfigError("Set SLACK_USER_ID to your own Slack member ID.")
