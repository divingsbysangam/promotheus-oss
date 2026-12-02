from datetime import date, datetime
from urllib.parse import urlsplit

from .config import Settings
from .connections import ConnectionStore
from .focus import focus_summary
from .slack_text import escape_text
from .sources import CalendarEvent, SourceUnavailable, Task, load_events, load_tasks
from .usage import track_connection


MAX_ITEMS_PER_SECTION = 8


def _item_title(title: str, url: str) -> str:
    title = " ".join(title.split())
    if len(title) > 120:
        title = title[:119] + "…"
    label = escape_text(title)
    parsed_url = urlsplit(url)
    if (
        parsed_url.scheme == "https"
        and parsed_url.netloc in {"calendar.google.com", "www.google.com", "app.todoist.com"}
        and len(url) <= 1024
        and not any(char.isspace() or char in "<>|" for char in url)
    ):
        return f"<{url}|{label.replace('|', '¦')}>"
    return label


def _event_line(event: CalendarEvent, day: date) -> str:
    def format_time(value: datetime) -> str:
        format_string = "%H:%M" if value.date() == day else "%b %d %H:%M"
        return value.strftime(format_string)

    if event.start is None:
        when = "All day"
    else:
        when = format_time(event.start)
        if event.end:
            when += f"–{format_time(event.end)}"
    return f"• {when}  {_item_title(event.title, event.url)}"


def _task_line(task: Task, day: date) -> str:
    details = [f"P{5 - task.priority}"]
    if task.due_date < day:
        details.append(task.due_date.strftime("%b %d"))
    if task.due_time is not None:
        details.append(task.due_time.strftime("%H:%M"))
    return f"• {_item_title(task.title, task.url)} ({', '.join(details)})"


def _section(heading: str, lines: list[str], empty_text: str) -> str:
    shown = lines[:MAX_ITEMS_PER_SECTION] or [empty_text]
    omitted = len(lines) - MAX_ITEMS_PER_SECTION
    if omitted > 0:
        shown.append(f"… and {omitted} more")
    return "\n".join([f"*{heading}*", *shown])


def build_brief(
    settings: Settings, day: date, *, require_all: bool = False, connections: ConnectionStore | None = None
) -> str:
    events: list[CalendarEvent] | None = None
    tasks: list[Task] | None = None
    try:
        with track_connection(None, "calendar", "list_events"):
            events = (
                load_events(settings, day, credential=connections.for_slack("calendar"))
                if connections is not None else load_events(settings, day)
            )
        calendar = _section("Google Calendar", [_event_line(event, day) for event in events], "No events.")
    except SourceUnavailable as error:
        if require_all:
            raise
        calendar = f"*Google Calendar*\n{error}"

    try:
        with track_connection(None, "todoist", "list_tasks"):
            tasks = (
                load_tasks(settings, day, credential=connections.for_slack("todoist"))
                if connections is not None else load_tasks(settings, day)
            )
        today = [_task_line(task, day) for task in tasks if task.due_date == day]
        overdue = [_task_line(task, day) for task in tasks if task.due_date < day]
        todoist = "\n\n".join([
            _section("Todoist · Due today", today, "No tasks due today."),
            _section("Todoist · Overdue", overdue, "No overdue tasks."),
        ])
    except SourceUnavailable as error:
        if require_all:
            raise
        todoist = f"*Todoist*\n{error}"

    heading = f"*Daily brief · {day:%A, %b} {day.day}*  ({settings.timezone.key})"
    sections = [heading]
    if events is not None and tasks is not None and (settings.openai_configured or require_all):
        try:
            note = focus_summary(settings, day, events, tasks)
        except SourceUnavailable as error:
            if require_all:
                raise
            note = str(error)
        sections.append(f"*Focus*\n{escape_text(note)}")
    return "\n\n".join([*sections, calendar, todoist])
