"""Record private usage metadata and build the dashboard's date range reports."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
import logging
import re
import sqlite3
from zoneinfo import ZoneInfo

from .state import State


LOGGER = logging.getLogger(__name__)
LEDGER: ContextVar[tuple[State, str] | None] = ContextVar("usage_ledger", default=None)
PERIODS = (7, 30, 90)
CONNECTION_PAGE_SIZE = 10
ACTIVITY_LABELS = ("Slack replies sent", "Scheduled brief runs", "Manual brief runs")
CATEGORY_LABELS = {"chat": "Chats", "automation": "Automations"}

# Standard USD rates checked on 2026-12-02. One nanodollar = $0.000000001.
# https://developers.openai.com/api/docs/models/gpt-5.4-mini
# https://developers.openai.com/api/docs/models/gpt-4.1-mini
# https://developers.openai.com/api/docs/pricing#tools
TOKEN_RATES = {
    "gpt-5.4-mini": (750, 75, 4500),
    "gpt-5.4-mini-2026-03-17": (750, 75, 4500),
    "gpt-4.1-mini": (400, 100, 1600),
    "gpt-4.1-mini-2025-04-14": (400, 100, 1600),
}
SEARCH_RATE = 10_000_000


@contextmanager
def meter_usage(state: State, category: str):
    token = LEDGER.set((state, category))
    try:
        yield
    finally:
        LEDGER.reset(token)


def _write(state: State, sql: str, parameters: tuple) -> int | None:
    try:
        with state.connect() as db:
            return db.execute(sql, parameters).lastrowid
    except sqlite3.Error as error:
        LOGGER.warning("Could not write usage metadata (%s)", type(error).__name__)
        return None


def _token_count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 1_000_000_000 else None


def record_openai(model: str, usage: dict | None, search_calls: int = 0) -> None:
    context = LEDGER.get()
    if context is None:
        return
    state, category = context
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("input_tokens_details")
    input_tokens = _token_count(usage.get("input_tokens"))
    cached = _token_count(details.get("cached_tokens")) if isinstance(details, dict) else None
    output = _token_count(usage.get("output_tokens"))
    cache_write = _token_count(details.get("cache_write_tokens", 0)) if isinstance(details, dict) else None
    model = model if isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,120}", model) else "Unknown model"
    rates = TOKEN_RATES.get(model)
    cost = None
    # GPT-4.1 mini web search charges for a fixed search-content block whose inclusion in
    # the reported input count cannot be distinguished here. Leave those calls unpriced.
    if (rates and input_tokens is not None and cached is not None and cached <= input_tokens
            and output is not None and cache_write == 0 and not (search_calls and model.startswith("gpt-4.1-mini"))):
        regular_rate, cached_rate, output_rate = rates
        cost = ((input_tokens - cached) * regular_rate + cached * cached_rate
                + output * output_rate + search_calls * SEARCH_RATE)
    _write(state, """INSERT INTO usage_openai
           (category, model, input_tokens, cached_tokens, output_tokens, search_calls, cost_nanos)
           VALUES (?, ?, ?, ?, ?, ?, ?)""", (category, model, input_tokens, cached, output, search_calls, cost))


@dataclass
class ConnectionCall:
    status: str = "completed"


@contextmanager
def track_connection(state: State | None, provider: str, action: str):
    context = LEDGER.get()
    if context is not None:
        state, category = context
    else:
        category = "chat"
    if not isinstance(action, str) or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,120}", action):
        action = "tool_call"
    call = ConnectionCall()
    call_id = _write(state, "INSERT INTO usage_connections (provider, action, category) VALUES (?, ?, ?)",
                     (provider, action, category)) if state is not None else None
    try:
        yield call
    except Exception:
        call.status = "failed"
        raise
    except BaseException:
        call.status = "unconfirmed"
        raise
    finally:
        if state is not None and call_id is not None:
            _write(state, "UPDATE usage_connections SET status = ? WHERE id = ?", (call.status, call_id))


def _utc_midnight(day: date, zone: ZoneInfo) -> str:
    return datetime.combine(day, time.min, zone).astimezone(UTC).replace(tzinfo=None).isoformat(sep=" ")


def _local_timestamp(value: str, zone: ZoneInfo) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=UTC).astimezone(zone)


def _dollars(nanos: int | None) -> str:
    if nanos is None:
        return "—"
    if 0 < nanos < 1_000_000:
        return "<$0.001"
    return f"${Decimal(nanos) / 1_000_000_000:,.3f}"


def usage_report(state: State, zone: ZoneInfo, now: datetime, days: int, page: int, *, activity: bool) -> dict:
    today = now.astimezone(zone).date()
    first_day = today - timedelta(days=days - 1)
    start, stop = (_utc_midnight(day, zone) for day in (first_day, today + timedelta(days=1)))
    utc_args = (start, stop)
    report = {"first": first_day, "today": today, "days": days}
    with state.connect() as db:
        coverage = db.execute("SELECT started_at FROM usage_coverage WHERE id = 1").fetchone()[0]
        report["coverage"] = _local_timestamp(coverage, zone)
        if activity:
            entries = db.execute("""SELECT kind, status, updated_at FROM deliveries
                WHERE updated_at >= ? AND updated_at < ? AND kind IN ('dm', 'brief', 'brief_manual')""",
                utc_args).fetchall()
            count = db.execute("SELECT COUNT(*) FROM usage_connections WHERE started_at >= ? AND started_at < ?",
                               utc_args).fetchone()[0]
            last_page = max(1, (count + CONNECTION_PAGE_SIZE - 1) // CONNECTION_PAGE_SIZE)
            page = min(last_page, page)
            connections = db.execute("""SELECT provider, action, category, status, started_at
                FROM usage_connections WHERE started_at >= ? AND started_at < ?
                ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?""",
                (*utc_args, CONNECTION_PAGE_SIZE, (page - 1) * CONNECTION_PAGE_SIZE)).fetchall()
        else:
            costs = db.execute("""SELECT category, model, COUNT(*), COUNT(cost_nanos), SUM(cost_nanos),
                SUM(input_tokens), SUM(cached_tokens), SUM(output_tokens), SUM(search_calls)
                FROM usage_openai WHERE created_at >= ? AND created_at < ? GROUP BY category, model
                ORDER BY SUM(cost_nanos) IS NULL, SUM(cost_nanos) DESC, model, category""", utc_args).fetchall()
    if activity:
        dates = [first_day + timedelta(days=offset) for offset in range(days)]
        daily = {day: [0, 0, 0] for day in dates}
        for kind, status, stamp in entries:
            if kind != "dm" or status == "sent":
                index = {"dm": 0, "brief": 1, "brief_manual": 2}[kind]
                daily[_local_timestamp(stamp, zone).date()][index] += 1
        report.update(
            metrics=list(zip(ACTIVITY_LABELS, map(sum, zip(*daily.values())))),
            daily=list(daily.items()),
            chart_max=max(1, *(max(counts) for counts in daily.values())),
            connections=[(provider, action, CATEGORY_LABELS.get(category, category), status,
                          _local_timestamp(stamp, zone)) for provider, action, category, status, stamp in connections],
            count=count, page=page, last_page=last_page, page_size=CONNECTION_PAGE_SIZE,
        )
    else:
        category_cards = []
        for category in (None, "automation", "chat"):
            estimates = [row[4] for row in costs if row[2] and row[4] is not None
                         and (category is None or row[0] == category)]
            category_cards.append((CATEGORY_LABELS.get(category, "Total estimated"), _dollars(sum(estimates) if estimates else None)))
        report.update(
            cost_cards=category_cards,
            measurements=sum(row[2] for row in costs),
            unpriced=sum(row[2] - row[3] for row in costs),
            models=[(CATEGORY_LABELS.get(row[0], row[0]), row[1], row[2], row[3], _dollars(row[4]), *row[5:])
                    for row in costs],
        )
    return report
