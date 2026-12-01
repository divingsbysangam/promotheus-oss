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

    def reserve(self, kind: str, delivery_key: str) -> bool:
        with self.connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO deliveries (kind, delivery_key, status) VALUES (?, ?, 'in_flight')",
                (kind, delivery_key),
            ).rowcount
        return inserted == 1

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
