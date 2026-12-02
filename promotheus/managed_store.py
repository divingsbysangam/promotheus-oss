"""Durable queue, session bindings and app-side tool call results."""

from dataclasses import dataclass
from time import time


@dataclass(frozen=True)
class Run:
    id: str
    scope: str
    status: str
    payload: dict
    session: str | None
    previous_turn: str | None
    turn: str | None
    output: dict | None


class ManagedStore:
    def __init__(self, state, pack, unpack):
        self.state, self.pack, self.unpack = state, pack, unpack

    def enqueue(self, key: str, scope: str, payload: dict) -> bool:
        with self.state.connect() as db:
            return db.execute('''INSERT OR IGNORE INTO managed_runs(id,scope,status,payload)
                VALUES (?,?,'queued',?)''', (key, scope, self.pack(payload))).rowcount == 1

    def get(self, key: str) -> Run | None:
        with self.state.connect() as db:
            row = db.execute('''SELECT id,scope,status,payload,session,previous_turn,turn,output
                FROM managed_runs WHERE id=?''', (key,)).fetchone()
        return Run(*row[:3], self.unpack(row[3]), *row[4:7], self.unpack(row[7]) if row[7] else None) if row else None

    def next(self, *, exclude: str = '') -> Run | None:
        with self.state.connect() as db:
            row = db.execute('''SELECT r.id FROM managed_runs r WHERE r.id<>? AND r.status IN
                ('queued','opening','running','ready','posting') AND NOT EXISTS (
                    SELECT 1 FROM managed_runs older WHERE older.scope=r.scope AND older.rowid<r.rowid
                    AND older.status IN ('queued','opening','running','ready','posting','approval'))
                ORDER BY r.updated_at,r.rowid LIMIT 1''', (exclude,)).fetchone()
        return self.get(row[0]) if row else None

    def session(self, scope: str) -> str | None:
        with self.state.connect() as db:
            row = db.execute('SELECT session FROM managed_sessions WHERE scope=?', (scope,)).fetchone()
        return row[0] if row else None

    def opening(self, run: Run, session: str | None, previous_turn: str | None) -> None:
        with self.state.connect() as db:
            db.execute('''UPDATE managed_runs SET status='opening',session=?,previous_turn=?,updated_at=CURRENT_TIMESTAMP
                WHERE id=?''', (session, previous_turn, run.id))

    def started(self, run: Run, session: str, *, remember: bool) -> None:
        with self.state.connect() as db:
            db.execute("UPDATE managed_runs SET session=?,status='running',updated_at=CURRENT_TIMESTAMP WHERE id=?",
                       (session, run.id))
            if remember:
                db.execute('INSERT OR REPLACE INTO managed_sessions VALUES (?,?)', (run.scope, session))

    def attach_turn(self, key: str, turn: str) -> None:
        with self.state.connect() as db:
            db.execute('UPDATE managed_runs SET turn=? WHERE id=?', (turn, key))

    def finish(self, key: str, status: str, output: dict | None = None, *, expected: str | None = None) -> bool:
        with self.state.connect() as db:
            return db.execute('''UPDATE managed_runs SET status=?,output=COALESCE(?, output),updated_at=CURRENT_TIMESTAMP
                WHERE id=? AND (? IS NULL OR status=?)''',
                (status, self.pack(output) if output is not None else None, key, expected, expected)).rowcount == 1

    def call(self, session: str, call: str) -> tuple[str, dict | None] | None:
        with self.state.connect() as db:
            row = db.execute('SELECT status,result FROM managed_calls WHERE session=? AND call=?', (session, call)).fetchone()
        return (row[0], self.unpack(row[1]) if row[1] else None) if row else None

    def claim_call(self, session: str, call: str) -> bool:
        with self.state.connect() as db:
            return db.execute('''INSERT INTO managed_calls VALUES (?,?,'started',NULL)
                ON CONFLICT(session,call) DO UPDATE SET status='started',result=NULL
                WHERE managed_calls.status='approved' ''', (session, call)).rowcount == 1

    def reviewed_call(self, run: Run) -> str | None:
        with self.state.connect() as db:
            row = db.execute('SELECT call FROM managed_run_reviews WHERE run=?', (run.id,)).fetchone()
        return row[0] if row else None

    def request_review(self, run: Run, call: str, token: str, reply: dict) -> None:
        with self.state.connect() as db:
            db.execute('''INSERT INTO managed_calls VALUES (?,?,'review',?) ON CONFLICT(session,call)
                DO UPDATE SET status='review',result=excluded.result''',
                       (run.session, call, self.pack({'token': token, 'reply': reply})))

    def approve_call(self, run: Run, call: str, token: str, details: dict, approved: bool) -> bool:
        with self.state.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            waiting = db.execute("SELECT status FROM managed_runs WHERE id=? AND status IN ('approval','posting')",
                                 (run.id,)).fetchone()
            review = db.execute("SELECT result FROM managed_calls WHERE session=? AND call=? AND status='review'",
                                (run.session, call)).fetchone()
            if not waiting or not review or self.unpack(review[0])['token'] != token:
                return False
            if not db.execute("DELETE FROM mcp_pending WHERE purpose='approval' AND key=? AND expires>?",
                              (token, time())).rowcount:
                return False
            db.execute('INSERT OR REPLACE INTO managed_run_reviews VALUES (?,?)', (run.id, call))
            db.execute("UPDATE managed_runs SET status='running',updated_at=CURRENT_TIMESTAMP WHERE id=?", (run.id,))
            status = 'approved' if approved else 'done'
            result = details if approved else {'error': 'The owner declined this action.'}
            db.execute('''INSERT INTO managed_calls VALUES (?,?,?,?) ON CONFLICT(session,call)
                DO UPDATE SET status=excluded.status,result=excluded.result''',
                       (run.session, call, status, self.pack(result)))
            return True

    def release_expired_reviews(self) -> None:
        with self.state.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute('''SELECT r.id,c.result FROM managed_runs r JOIN managed_calls c ON r.session=c.session
                WHERE r.status='approval' AND c.status='review' ''').fetchall()
            for key, review in rows:
                token = self.unpack(review)['token']
                if not db.execute("SELECT 1 FROM mcp_pending WHERE purpose='approval' AND key=? AND expires>?",
                                  (token, time())).fetchone():
                    db.execute("UPDATE managed_runs SET status='running',updated_at=CURRENT_TIMESTAMP WHERE id=?", (key,))

    def save_call(self, session: str, call: str, result: dict) -> None:
        with self.state.connect() as db:
            db.execute('''INSERT INTO managed_calls VALUES (?,?,'done',?)
                ON CONFLICT(session,call) DO UPDATE SET status='done',result=excluded.result''',
                       (session, call, self.pack(result)))

    def mark_call_submitted(self, session: str, call: str) -> None:
        with self.state.connect() as db:
            db.execute("UPDATE managed_calls SET status='submitted' WHERE session=? AND call=? AND status='done'",
                       (session, call))

    def history(self) -> list[tuple]:
        with self.state.connect() as db:
            return db.execute('''SELECT scope,status,updated_at FROM managed_runs
                ORDER BY updated_at DESC,rowid DESC LIMIT 30''').fetchall()
