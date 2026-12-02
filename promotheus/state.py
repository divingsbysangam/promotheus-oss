from contextlib import contextmanager
from pathlib import Path
import sqlite3


class State:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS deliveries (
                    kind TEXT NOT NULL,
                    delivery_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    slack_ts TEXT,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (kind, delivery_key)
                );
                CREATE TABLE IF NOT EXISTS paused_automations (routine TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS managed_pilot (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    channel TEXT NOT NULL, thread TEXT NOT NULL, session_id TEXT
                );
                CREATE TABLE IF NOT EXISTS agent_routines (
                    id TEXT PRIMARY KEY, revision TEXT NOT NULL, definition BLOB NOT NULL,
                    paused INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS deliveries_usage_time ON deliveries(updated_at);
                CREATE TABLE IF NOT EXISTS usage_coverage (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                INSERT OR IGNORE INTO usage_coverage (id) VALUES (1);
                CREATE TABLE IF NOT EXISTS usage_openai (
                    id INTEGER PRIMARY KEY,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    category TEXT NOT NULL,
                    model TEXT NOT NULL,
                    input_tokens INTEGER,
                    cached_tokens INTEGER,
                    output_tokens INTEGER,
                    search_calls INTEGER NOT NULL,
                    cost_nanos INTEGER
                );
                CREATE INDEX IF NOT EXISTS usage_openai_time ON usage_openai(created_at);
                CREATE TABLE IF NOT EXISTS usage_connections (
                    id INTEGER PRIMARY KEY,
                    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    provider TEXT NOT NULL,
                    action TEXT NOT NULL,
                    category TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'started'
                );
                CREATE INDEX IF NOT EXISTS usage_connections_time ON usage_connections(started_at);
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path)
        try:
            with db:
                yield db
        finally:
            db.close()

    def contains(self, kind: str, delivery_key: str) -> bool:
        with self.connect() as db:
            row = db.execute(
                "SELECT 1 FROM deliveries WHERE kind = ? AND delivery_key = ?", (kind, delivery_key)
            ).fetchone()
        return row is not None

    def managed_pilot(self) -> tuple[str, str, str | None] | None:
        with self.connect() as db:
            return db.execute('SELECT channel, thread, session_id FROM managed_pilot WHERE id = 1').fetchone()

    def reserve_managed_pilot(self, channel: str, thread: str) -> bool:
        with self.connect() as db:
            return db.execute('INSERT OR IGNORE INTO managed_pilot VALUES (1, ?, ?, NULL)',
                              (channel, thread)).rowcount == 1

    def save_managed_session(self, channel: str, thread: str, session: str) -> None:
        with self.connect() as db:
            db.execute('UPDATE managed_pilot SET session_id = ? WHERE channel = ? AND thread = ?',
                       (session, channel, thread))

    def clear_managed_pilot(self, channel: str, thread: str) -> None:
        with self.connect() as db:
            db.execute('DELETE FROM managed_pilot WHERE channel = ? AND thread = ?', (channel, thread))

    def reserve(self, kind: str, delivery_key: str) -> bool:
        with self.connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO deliveries (kind, delivery_key, status) VALUES (?, ?, 'in_flight')",
                (kind, delivery_key),
            ).rowcount
        return inserted == 1

    def delivery_status(self, kind: str, delivery_key: str) -> str | None:
        with self.connect() as db:
            row = db.execute('SELECT status FROM deliveries WHERE kind=? AND delivery_key=?',
                             (kind, delivery_key)).fetchone()
        return row[0] if row else None

    def brief_paused(self) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM paused_automations WHERE routine = 'morning_brief'").fetchone() is not None

    def set_brief_paused(self, paused: bool) -> None:
        with self.connect() as db:
            if paused:
                db.execute("INSERT OR IGNORE INTO paused_automations (routine) VALUES ('morning_brief')")
            else:
                db.execute("DELETE FROM paused_automations WHERE routine = 'morning_brief'")

    def reserve_scheduled_brief(self, delivery_key: str) -> bool:
        # Check the persisted pause flag in the same write that claims the delivery.
        with self.connect() as db:
            inserted = db.execute("""
                INSERT OR IGNORE INTO deliveries (kind, delivery_key, status)
                SELECT 'brief', ?, 'in_flight'
                WHERE NOT EXISTS (SELECT 1 FROM paused_automations WHERE routine = 'morning_brief')
            """, (delivery_key,)).rowcount
        return inserted == 1

    def finish(self, kind: str, delivery_key: str, status: str, slack_ts: str | None = None) -> None:
        with self.connect() as db:
            db.execute("""
                UPDATE deliveries SET status = ?, slack_ts = ?, updated_at = CURRENT_TIMESTAMP
                WHERE kind = ? AND delivery_key = ?
            """, (status, slack_ts, kind, delivery_key))

    def brief_history(self) -> list[tuple[str, str, str]]:
        with self.connect() as db:
            return db.execute("""
                SELECT delivery_key, status, updated_at FROM deliveries
                WHERE kind = 'brief' ORDER BY delivery_key DESC LIMIT 14
            """).fetchall()

    def automation_history(self, limit: int = 25) -> list[tuple[str, str, str, str | None]]:
        with self.connect() as db:
            return db.execute("""
                SELECT kind, status, updated_at, slack_ts FROM deliveries
                WHERE kind IN ('brief', 'brief_manual')
                ORDER BY updated_at DESC, rowid DESC LIMIT ?
            """, (limit,)).fetchall()

    def automation_usage(self) -> tuple[int, int]:
        with self.connect() as db:
            return db.execute("""
                SELECT COUNT(CASE WHEN status = 'sent' THEN 1 END), COUNT(*)
                FROM deliveries WHERE kind IN ('brief', 'brief_manual')
            """).fetchone()
