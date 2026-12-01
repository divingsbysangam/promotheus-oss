from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from .brief import build_brief
from .config import Settings
from .connections import ConnectionStore


@dataclass(frozen=True)
class SavedRoutine:
    name: str
    description: str
    render: Callable[[Settings, date, ConnectionStore | None], str]


def _render_morning_brief(settings: Settings, day: date, connections: ConnectionStore | None) -> str:
    return build_brief(settings, day, connections=connections)


MORNING_BRIEF = SavedRoutine(
    name="Morning brief",
    description="The daily Focus note, Google Calendar, Todoist tasks due today, and overdue tasks.",
    render=_render_morning_brief,
)
SAVED_ROUTINES = {"morning_brief": MORNING_BRIEF}
