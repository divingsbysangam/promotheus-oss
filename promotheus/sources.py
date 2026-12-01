from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from .config import Settings


CALENDAR_SCOPES = ("https://www.googleapis.com/auth/calendar.events.readonly",)
HTTP_TIMEOUT = 15


class SourceUnavailable(Exception):
    """An explanation safe to show in a private brief or in logs."""


@dataclass(frozen=True)
class CalendarEvent:
    title: str
    url: str
    start: datetime | None
    end: datetime | None


@dataclass(frozen=True)
class Task:
    title: str
    url: str
    due_date: date
    due_time: time | None
    priority: int


def authorize_calendar(client_file: Path, token_file: Path, *, open_browser: bool = True) -> None:
    flow = InstalledAppFlow.from_client_secrets_file(str(client_file), scopes=CALENDAR_SCOPES)
    # The OAuth library logs the loopback callback URL, which includes the authorization code.
    logging.getLogger("google_auth_oauthlib.flow").setLevel(logging.WARNING)
    credentials = flow.run_local_server(
        host="127.0.0.1", port=0, prompt="consent", open_browser=open_browser, timeout_seconds=600
    )
    if not credentials.refresh_token:
        raise SourceUnavailable("Google did not return a refresh token. Reauthorize Calendar.")

    token_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with NamedTemporaryFile(dir=token_file.parent, mode="w", encoding="utf-8", delete=False) as temp:
        temp_path = Path(temp.name)
        try:
            temp.write(credentials.to_json())
            temp.close()
            os.replace(temp_path, token_file)
        finally:
            temp_path.unlink(missing_ok=True)


def _event_time(value: dict, timezone: ZoneInfo) -> datetime | None:
    timestamp = value.get("dateTime")
    if not timestamp:
        return None
    parsed = datetime.fromisoformat(timestamp)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(value.get("timeZone") or timezone.key))
    return parsed.astimezone(timezone)


def load_events(settings: Settings, day: date, *, credential: str | None = None) -> list[CalendarEvent]:
    if credential is None and not settings.google_token_file.is_file():
        raise SourceUnavailable("Connect Google Calendar with authorize-calendar.")

    start = datetime.combine(day, time.min, settings.timezone)
    end = datetime.combine(day + timedelta(days=1), time.min, settings.timezone)
    calendar_id = quote(settings.calendar_id, safe="")
    url = f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events"
    params = {
        "timeMin": start.isoformat(),
        "timeMax": end.isoformat(),
        "timeZone": settings.timezone.key,
        "singleEvents": "true",
        "orderBy": "startTime",
        "fields": "nextPageToken,items(summary,htmlLink,start,end,status)",
    }
    try:
        if credential is None:
            credentials = Credentials.from_authorized_user_file(
                str(settings.google_token_file), scopes=CALENDAR_SCOPES
            )
        else:
            credentials = Credentials.from_authorized_user_info(json.loads(credential), scopes=CALENDAR_SCOPES)
        with AuthorizedSession(credentials, refresh_timeout=HTTP_TIMEOUT) as session:
            return [
                CalendarEvent(
                    title=item.get("summary") or "Untitled event",
                    url=item.get("htmlLink") or "",
                    start=_event_time(item["start"], settings.timezone),
                    end=_event_time(item["end"], settings.timezone),
                )
                for item in _items(session, url, params, "items", "nextPageToken", "pageToken")
                if item.get("status") != "cancelled"
                and (
                    "date" not in item["start"]
                    or item["start"]["date"] <= day.isoformat() < item["end"]["date"]
                )
            ]
    except (requests.RequestException, GoogleAuthError, OSError, KeyError, ValueError):
        raise SourceUnavailable("Could not read Google Calendar. Check the connection.") from None


def _task(item: dict, timezone: ZoneInfo) -> Task | None:
    due = item.get("due")
    if not due or not due.get("date") or item.get("checked") or item.get("is_deleted"):
        return None
    timestamp = due["date"]
    due_time = None
    if "T" in timestamp:
        parsed = datetime.fromisoformat(timestamp)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone)
        due_date, due_time = parsed.date(), parsed.time()
    else:
        due_date = date.fromisoformat(timestamp)
    task_id = quote(item["id"], safe="")
    return Task(
        title=item["content"],
        url=f"https://app.todoist.com/app/task/{task_id}",
        due_date=due_date,
        due_time=due_time,
        priority=item["priority"],
    )


def load_tasks(settings: Settings, day: date, *, credential: str | None = None) -> list[Task]:
    token = settings.todoist_token if credential is None else credential
    if not token:
        raise SourceUnavailable("Set TODOIST_API_TOKEN to connect Todoist.")

    try:
        with requests.Session() as session:
            session.headers["Authorization"] = f"Bearer {token}"
            items = _items(session, "https://api.todoist.com/api/v1/tasks", {"limit": 200},
                           "results", "next_cursor", "cursor")
            tasks = [
                task for item in items
                if (task := _task(item, settings.timezone)) is not None and task.due_date <= day
            ]
    except (requests.RequestException, KeyError, ValueError):
        raise SourceUnavailable("Could not read Todoist. Check the connection.") from None
    return sorted(tasks, key=lambda task: (-task.priority, task.due_date, task.due_time or time.max))


def _items(session, url, params, items_key, next_key, cursor_key):
    params = params.copy()
    seen = set()
    while True:
        response = session.get(url, params=params, timeout=HTTP_TIMEOUT)
        response.raise_for_status()
        page = response.json()
        # Calendar can omit "items" on empty pages. Todoist requires "results".
        rows = page.get(items_key, []) if items_key == "items" else page[items_key]
        yield from rows
        cursor = page.get(next_key)
        if not cursor:
            return
        if cursor in seen:
            raise ValueError("The API repeated a pagination cursor.")
        seen.add(cursor)
        params[cursor_key] = cursor
