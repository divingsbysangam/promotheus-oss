from __future__ import annotations

from calendar import day_abbr
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
import re
import secrets
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .brief import build_brief
from .config import Settings
from .connections import ConnectionStore
from .routine_delivery import normalize_delivery
from .sources import SourceUnavailable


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


@dataclass(frozen=True)
class AgentRoutine:
    id: str
    revision: str
    name: str
    instructions: str
    days: tuple[int, ...]
    start: str
    deadline: str
    timezone: str
    destination: str
    paused: bool = False
    connections: tuple[str, ...] = ()
    delivery: dict | None = None

    def window(self, now: datetime) -> tuple[date, bool]:
        zone = ZoneInfo(self.timezone)
        local = now.astimezone(zone)
        day = local.date()
        start = datetime.combine(day, time.fromisoformat(self.start), zone)
        stop = (datetime.combine(day, time.fromisoformat(self.deadline), zone) if self.deadline
                else start + timedelta(hours=1))
        return day, day.weekday() in self.days and start <= local < stop

    @classmethod
    def draft(cls, *, name: str, instructions: str, days: list[int], start: str, deadline: str,
              timezone: str, destination: str, current: AgentRoutine | None = None,
              delivery: dict | None = None) -> AgentRoutine:
        name, instructions, destination = name.strip(), instructions.strip(), destination.strip()
        try:
            ZoneInfo(timezone)
            if not re.fullmatch(r'[0-2][0-9]:[0-5][0-9]', start):
                raise ValueError
            starts = time.fromisoformat(start)
            if deadline and (not re.fullmatch(r'[0-2][0-9]:[0-5][0-9]', deadline)
                             or time.fromisoformat(deadline) <= starts):
                raise ValueError
        except (ValueError, ZoneInfoNotFoundError):
            raise SourceUnavailable('Use a valid timezone and 24-hour start time. A deadline must be later that day.') from None
        if not name or len(name) > 100 or not instructions or len(instructions) > 18000:
            raise SourceUnavailable('Supply a routine name and instructions of up to 18,000 characters.')
        if not days or any(day not in range(7) for day in days):
            raise SourceUnavailable('Supply at least one day. Monday is 0 and Sunday is 6.')
        if destination != 'dm' and not re.fullmatch(r'[CG][A-Z0-9]{6,31}', destination):
            raise SourceUnavailable('Choose your DM or provide the Slack channel ID, such as C0123456789.')
        delivery = current.delivery if delivery is None and current else delivery
        timed_post = normalize_delivery(delivery, start, deadline) if delivery else None
        return cls(current.id if current else secrets.token_hex(12), secrets.token_hex(12),
                   name, instructions, tuple(sorted(set(days))), start, deadline,
                   timezone, destination, current.paused if current else False, delivery=timed_post)

    def schedule(self) -> str:
        days = 'Every day' if self.days == tuple(range(7)) else ', '.join(day_abbr[day] for day in self.days)
        window = f'{self.start}–{self.deadline}' if self.deadline else self.start
        return f'{days} at {window} ({self.timezone})'

    def target(self) -> str:
        return 'Your Slack DM' if self.destination == 'dm' else self.destination


class RoutineStore:
    def __init__(self, state, pack, unpack):
        self.state, self.pack, self.unpack = state, pack, unpack

    def list(self) -> list[AgentRoutine]:
        with self.state.connect() as db:
            rows = db.execute('SELECT definition, paused FROM agent_routines ORDER BY rowid').fetchall()
        return [self._read(row) for row in rows]

    def get(self, routine_id: str) -> AgentRoutine | None:
        with self.state.connect() as db:
            row = db.execute('SELECT definition, paused FROM agent_routines WHERE id=?', (routine_id,)).fetchone()
        return self._read(row) if row else None

    def _read(self, row) -> AgentRoutine:
        data = self.unpack(row[0])
        data['days'] = tuple(data['days'])
        data['connections'] = tuple(data.get('connections', ()))
        return AgentRoutine(**data, paused=bool(row[1]))

    def save(self, routine: AgentRoutine, expected: str | None) -> None:
        metadata = asdict(routine)
        metadata.pop('paused')
        with self.state.connect() as db:
            if expected:
                changed = db.execute('UPDATE agent_routines SET revision=?, definition=? WHERE id=? AND revision=?',
                                     (routine.revision, self.pack(metadata), routine.id, expected)).rowcount
            else:
                changed = db.execute('INSERT OR IGNORE INTO agent_routines VALUES (?, ?, ?, 0)',
                                     (routine.id, routine.revision, self.pack(metadata))).rowcount
            if not changed:
                raise SourceUnavailable('This routine changed. Open its current version and try again.')

    def pause(self, routine_id: str, paused: bool) -> None:
        with self.state.connect() as db:
            if not db.execute('UPDATE agent_routines SET paused=? WHERE id=?', (paused, routine_id)).rowcount:
                raise SourceUnavailable('This routine could not be found.')

    def claim(self, routine: AgentRoutine, key: str, *, scheduled: bool) -> bool:
        kind = 'agent_routine:' + routine.id
        with self.state.connect() as db:
            if not scheduled:
                return db.execute('''UPDATE deliveries SET status='in_flight', updated_at=CURRENT_TIMESTAMP
                    WHERE kind=? AND delivery_key=? AND status='queued' AND EXISTS
                        (SELECT 1 FROM agent_routines WHERE id=? AND revision=?)''',
                    (kind, key, routine.id, routine.revision)).rowcount == 1
            return db.execute('''INSERT OR IGNORE INTO deliveries (kind, delivery_key, status)
                SELECT ?, ?, 'in_flight' FROM agent_routines
                WHERE id=? AND revision=? AND paused=0''',
                (kind, key, routine.id, routine.revision)).rowcount == 1

    def enqueue(self, routine: AgentRoutine, request_id: str) -> bool:
        key = f'preview:{routine.revision}:{request_id}'
        with self.state.connect() as db:
            return db.execute('''INSERT OR IGNORE INTO deliveries (kind, delivery_key, status)
                SELECT ?, ?, 'queued' FROM agent_routines WHERE id=? AND revision=?''',
                ('agent_routine:' + routine.id, key, routine.id, routine.revision)).rowcount == 1

    def preview_queue(self, routine: AgentRoutine) -> list[str]:
        kind = 'agent_routine:' + routine.id
        prefix = f'preview:{routine.revision}:'
        with self.state.connect() as db:
            db.execute('''UPDATE deliveries SET status='canceled', updated_at=CURRENT_TIMESTAMP
                WHERE kind=? AND status='queued' AND substr(delivery_key, 1, ?) != ?''',
                (kind, len(prefix), prefix))
            return [row[0] for row in db.execute('''SELECT delivery_key FROM deliveries
                WHERE kind=? AND status='queued' AND substr(delivery_key, 1, ?) = ?
                ORDER BY rowid LIMIT 1''', (kind, len(prefix), prefix))]

    def history(self, routine_id: str) -> list[tuple]:
        with self.state.connect() as db:
            return db.execute('''SELECT delivery_key, status, updated_at FROM deliveries
                WHERE kind=? ORDER BY updated_at DESC, rowid DESC LIMIT 25''',
                ('agent_routine:' + routine_id,)).fetchall()
