"""Private, encrypted recall for the configured Slack owner."""

from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
import logging
import re

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from .sources import SourceUnavailable


WORDS = re.compile(r'[\w-]+')
COMMON = frozenset('the what which when where about did does with we you our from this that last week ago please'.split())
SLACK_ID = re.compile(r'D[A-Z0-9]+')
SLACK_TS = re.compile(r'\d+\.\d+')
LOGGER = logging.getLogger(__name__)


def _date_bounds(after: str, before: str, zone) -> tuple[float, float]:
    try:
        return (datetime.combine(date.fromisoformat(after), time(), zone).timestamp() if after else 0,
                datetime.combine(date.fromisoformat(before) + timedelta(days=1), time(), zone).timestamp() if before else 1e12)
    except ValueError:
        raise SourceUnavailable('Use YYYY-MM-DD for memory search dates.') from None


def _words(text: str) -> set[str]:
    return set(WORDS.findall(text.casefold())) - COMMON


def normalize_preference(name: str, value: str) -> tuple[str, str]:
    name, value = ' '.join(name.replace('_', ' ').lower().split()), value.strip()
    if not re.fullmatch(r'[a-z0-9][a-z0-9 -]{0,79}', name) or len(value) > 1000:
        raise SourceUnavailable('Use a short preference name and a value of at most 1,000 characters.')
    return name, value


def recall_past_work(settings, connections, channel: str, thread: str, query: str,
                     after: str = '', before: str = '') -> list[dict]:
    memory, zone = connections.memory, settings.timezone
    matches = memory.search(channel, thread, query, after, before, zone=zone)
    if matches or not SLACK_ID.fullmatch(channel) or not settings.slack_bot_token:
        return matches
    lower, upper = _date_bounds(after, before, zone)
    terms = _words(query)
    if not terms and not after and not before:
        return []
    slack = WebClient(token=settings.slack_bot_token, timeout=8, retry_handlers=[])
    try:
        roots = slack.conversations_history(channel=channel, limit=40, oldest=str(lower),
            **({'latest': str(upper)} if before else {})).get('messages', [])
        roots = [row for row in roots if SLACK_TS.fullmatch(row.get('ts', '')) and row['ts'] != thread
                 and row.get('user') == settings.slack_user_id and not row.get('bot_id')]
        roots.sort(key=lambda row: len(terms.intersection(_words(row.get('text', '')))), reverse=True)
        for root in roots[:4]:
            items = [root]
            if root.get('reply_count'):
                items = slack.conversations_replies(channel=channel, ts=root['ts'], limit=24).get('messages', [])
            for item in items:
                if (item.get('text') and SLACK_TS.fullmatch(item.get('ts', ''))
                        and (item.get('user') == settings.slack_user_id or item.get('bot_id'))):
                    connections.remember_thread_message(channel, root['ts'], item['ts'],
                        'assistant' if item.get('bot_id') else 'user', item['text'])
    except (SlackApiError, OSError) as error:
        LOGGER.info('Could not backfill Slack memory (%s)', type(error).__name__)
    return memory.search(channel, thread, query, after, before, zone=zone)


class PersonalMemory:
    def __init__(self, state, pack, unpack):
        self.state, self.pack, self.unpack = state, pack, unpack

    def preferences(self) -> list[dict]:
        with self.state.connect() as db:
            rows = db.execute('SELECT data FROM personal_preferences ORDER BY updated_at DESC LIMIT 50').fetchall()
        return [self.unpack(row[0]) for row in rows]

    def set_preference(self, key: str, value: str) -> None:
        key, value = normalize_preference(key, value)
        with self.state.connect() as db:
            identifier = sha256(key.encode()).hexdigest()
            if value:
                db.execute('''INSERT INTO personal_preferences VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(name) DO UPDATE SET data=excluded.data, updated_at=CURRENT_TIMESTAMP''',
                           (identifier, self.pack({'name': key, 'value': value})))
            else:
                db.execute('DELETE FROM personal_preferences WHERE name=?', (identifier,))

    def search(self, channel: str, thread: str, query: str, after: str = '', before: str = '',
               *, zone=timezone.utc) -> list[dict]:
        if not SLACK_ID.fullmatch(channel):
            return []
        lower, upper = _date_bounds(after, before, zone)
        terms = _words(query)
        if not terms and not after and not before:
            return []
        with self.state.connect() as db:
            rows = db.execute('''SELECT thread, ts, message FROM agent_thread_messages WHERE channel=? AND thread<>?
                AND CAST(ts AS REAL)>=? AND CAST(ts AS REAL)<? ORDER BY CAST(ts AS REAL) DESC LIMIT 3000''',
                              (channel, thread, lower, upper)).fetchall()
        candidates = {}
        for root, ts, blob in rows:
            if not SLACK_TS.fullmatch(root) or not SLACK_TS.fullmatch(ts):
                continue
            item = self.unpack(blob)
            content = item['content']
            overlap = terms.intersection(_words(content))
            if terms and not overlap:
                continue
            score = (len(overlap), item['role'] == 'user', float(ts))
            records = candidates.setdefault(root, [])
            records.append((score, item, ts))
        ranked = sorted(candidates.items(), key=lambda pair: max(row[0] for row in pair[1]), reverse=True)[:4]
        return [{'source': f'https://app.slack.com/archives/{channel}/p{root.replace(".", "")}',
                 'date': datetime.fromtimestamp(float(root), zone).date().isoformat(),
                 'excerpts': [{'role': msg['role'], 'text': msg['content'][:1600]} for _, msg, _ in
                              sorted(rows, key=lambda row: row[0], reverse=True)[:3]]} for root, rows in ranked]
