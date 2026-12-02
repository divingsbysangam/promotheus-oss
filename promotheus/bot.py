from dataclasses import asdict
from contextlib import nullcontext
from datetime import datetime, time, timedelta
import logging
import re
from threading import Event, Lock, Thread
from time import monotonic
from zoneinfo import ZoneInfo

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_bolt.response import BoltResponse
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from .agent import AgentReply, SlackAgent
from .brief import build_brief
from .config import Settings
from .connections import ConnectionStore, notion_search
from .managed_pilot import PREFIX, answer_managed_pilot
from .managed_runtime import advance_run, enqueue_chat, enqueue_routine
from .progress import slack_progress
from .research import research_answer
from .routine_delivery import link_post
from .routines import MORNING_BRIEF
from .slack_text import escape_text
from .sources import SourceUnavailable
from .state import State
from .usage import meter_usage, track_connection


LOGGER = logging.getLogger(__name__)
_THREAD_LOCKS = tuple(Lock() for _ in range(32))
HELP = (
    "Send `brief` for today’s calendar and tasks, or `research <question>` "
    "for a web research answer with sources."
)
BRIEF_REQUESTS = {
    "brief",
    "daily brief",
    "show my brief",
    "show me my brief",
    "give me my daily brief",
    "what should i focus on today",
    "what is on my calendar today",
    "what's on my calendar today",
}


def _slack_client(settings: Settings) -> WebClient:
    # A connection retry could repeat a Slack post after an ambiguous timeout.
    return WebClient(token=settings.slack_bot_token, timeout=15, retry_handlers=[])


def _post_message(client: WebClient, **message):
    return client.chat_postMessage(
        **message, parse="none", unfurl_links=False, unfurl_media=False
    )


def _agent_message(reply: AgentReply) -> dict:
    text = reply.text
    if reply.review_url:
        text += f"\n<{reply.review_url}|Review in browser>"
    if not reply.approval:
        return {"text": text}
    return {"text": text, "blocks": [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {"type": "actions", "elements": [
            {"type": "button", "action_id": "agent_approve", "value": reply.approval,
             "text": {"type": "plain_text", "text": "Approve"}, "style": "primary"},
            {"type": "button", "action_id": "agent_decline", "value": reply.approval,
             "text": {"type": "plain_text", "text": "Decline"}},
        ]},
    ]}


def _remember_message(agent: SlackAgent, channel: str, thread: str, ts: str, role: str, text: str) -> None:
    try:
        agent.connections.remember_thread_message(channel, thread, ts, role, text)
    except Exception as error:
        LOGGER.warning("Could not save Slack thread context (%s)", type(error).__name__)


def post_agent_reply(client: WebClient, channel: str, thread: str, reply: AgentReply, *, agent: SlackAgent):
    result = _post_message(client, channel=channel, thread_ts=thread, **_agent_message(reply))
    _remember_message(agent, channel, thread, result["ts"], "assistant", reply.text)
    return result


def _message_text(item: dict) -> str:
    text = item.get("text", "").strip()
    shared = [attachment.get("text", "").strip() for attachment in item.get("attachments", [])
              if attachment.get("is_msg_unfurl") or attachment.get("is_share")]
    return "\n\n".join(part for part in (text, *shared) if part)


def _owner_dm(event: dict, settings: Settings) -> bool:
    return (event.get('channel_type') == 'im' and event.get('user') == settings.slack_user_id
            and not event.get('bot_id') and not event.get('subtype') and bool(event.get('channel') and event.get('ts')))


def _uses_managed_queue(agent: SlackAgent | None, settings: Settings, event: dict, message: str) -> bool:
    if settings.openai_agent_runtime != 'managed' or agent is None or not agent.connections.enabled():
        return False
    pilot = agent.connections.state.managed_pilot()
    target = (event['channel'], event.get('thread_ts') or event['ts'])
    return not (message.casefold().startswith(PREFIX) or pilot and pilot[:2] == target)


def _thread_history(client: WebClient, event: dict) -> list[dict]:
    root, timestamp = event.get("thread_ts"), event["ts"]
    if not root or root == timestamp:
        return []
    earlier = []
    cursor = None
    for _ in range(3):
        page = client.conversations_replies(channel=event["channel"], ts=root, latest=timestamp,
                                            limit=100, cursor=cursor)
        for item in page.get("messages", []):
            text = _message_text(item)
            if text and item.get("ts", "") < timestamp and (item.get("bot_id") or item.get("user") == event["user"]):
                earlier.append({"role": "assistant" if item.get("bot_id") else "user", "content": text[:18000]})
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    if not earlier:
        return []
    recent = []
    remaining = 42000
    for item in reversed(earlier[1:]):
        if len(recent) >= 24 or len(item["content"]) > remaining:
            break
        recent.append(item)
        remaining -= len(item["content"])
    return [earlier[0], *reversed(recent)]


def _post_reserved(
    client: WebClient, state: State, kind: str, delivery_key: str, *, agent: SlackAgent | None = None, **message
) -> str:
    try:
        result = _post_message(client, **message)
        slack_ts = result["ts"]
    except SlackApiError as error:
        # Slack itself may be unsure about writes that encountered a server error.
        reason = error.response.get("error", "Slack API error")
        uncertain = error.response.status_code >= 500 or reason in {"internal_error", "fatal_error"}
        status = "unknown" if uncertain else "failed"
        state.finish(kind, delivery_key, status)
        LOGGER.warning("%s delivery %s (%s)", kind, status, reason)
        return status
    except Exception as error:
        state.finish(kind, delivery_key, "unknown")
        LOGGER.warning("%s delivery unknown (%s)", kind, type(error).__name__)
        return "unknown"
    else:
        state.finish(kind, delivery_key, "sent", slack_ts)
        if agent is not None:
            _remember_message(agent, message["channel"], message["thread_ts"], slack_ts, "assistant", message["text"])
        LOGGER.info("%s delivered", kind)
        return "sent"


def handle_dm(
    event: dict, client: WebClient, settings: Settings, state: State,
    connections: ConnectionStore | None = None, dashboard_url: str = "", agent: SlackAgent | None = None,
) -> None:
    if not _owner_dm(event, settings):
        return
    message = _message_text(event)
    if not message.strip():
        return
    if _uses_managed_queue(agent, settings, event, message):
        enqueue_chat(agent, event, message)
        return
    channel, timestamp = event["channel"], event["ts"]
    key = f"{channel}:{timestamp}"
    if not state.reserve("dm", key):
        return

    thread = event.get("thread_ts") or timestamp
    if agent is not None and agent.connections.enabled():
        lock = _THREAD_LOCKS[hash((channel, thread)) % len(_THREAD_LOCKS)]
        with lock, slack_progress(client, channel, thread) as status:
            _remember_message(agent, channel, thread, timestamp, "user", message)
            try:
                reply = answer_managed_pilot(agent, message, channel, thread, timestamp)
                if reply is None:
                    try:
                        history = _thread_history(client, event)
                    except (SlackApiError, OSError) as error:
                        LOGGER.warning("Using saved Slack thread context (%s)", type(error).__name__)
                        history = agent.connections.remembered_thread(channel, thread, timestamp)
                    reply = agent.answer(message, history, channel, thread)
            except SourceUnavailable as error:
                reply = AgentReply(escape_text(str(error)))
            except Exception as error:
                LOGGER.warning("Agent DM failed (%s)", type(error).__name__)
                reply = AgentReply("I couldn’t finish this request. Try again or check your connections.")
            status.waiting = reply.waiting or bool(reply.approval or reply.review_url)
            _post_reserved(client, state, "dm", key, agent=agent, channel=channel, thread_ts=thread, **_agent_message(reply))
        return

    words = message.split(maxsplit=1)
    command = words[0].lower()
    topic = words[1].strip() if len(words) == 2 else ""
    try:
        request = re.sub(r"\s+", " ", message.lower().strip().rstrip("!?."))
        if request in BRIEF_REQUESTS:
            with meter_usage(state, "automation"):
                answer = MORNING_BRIEF.render(settings, datetime.now(settings.timezone).date(), connections)
        elif command == "research" and topic:
            with meter_usage(state, "chat"):
                answer = research_answer(settings, topic)
        elif command == "notion" and topic and connections is not None:
            with track_connection(state, "notion", "search_pages"):
                answer = notion_search(connections.for_slack("notion"), topic)
        elif request == "connections" and dashboard_url:
            answer = f"<{dashboard_url}/connections|Manage connections>"
        else:
            answer = HELP
            if dashboard_url:
                answer += " Send `connections` for settings."
            if connections is not None:
                answer += " Send `notion <title>` to find shared pages."
    except SourceUnavailable as error:
        answer = escape_text(str(error))
    except Exception as error:
        LOGGER.warning("Could not answer DM (%s)", type(error).__name__)
        answer = "Promotheus couldn’t answer that request. Try again in a moment."

    _post_reserved(client, state, "dm", key, channel=channel,
                   thread_ts=event.get("thread_ts") or timestamp, text=answer)


def scheduled_tick(
    client: WebClient, settings: Settings, state: State, now: datetime,
    connections: ConnectionStore | None = None,
) -> None:
    local_now = now.astimezone(settings.timezone)
    day = local_now.date()
    scheduled_at = datetime.combine(day, settings.brief_time, settings.timezone)
    if local_now.weekday() not in settings.brief_days or local_now < scheduled_at:
        return
    if (
        settings.brief_catchup_minutes is not None
        and local_now >= scheduled_at + timedelta(minutes=settings.brief_catchup_minutes)
    ):
        return
    key = day.isoformat()
    if state.brief_paused() or state.contains("brief", key):
        return

    channel = client.conversations_open(users=settings.slack_user_id)["channel"]["id"]
    with meter_usage(state, "automation"):
        text = MORNING_BRIEF.render(settings, day, connections)
    if state.reserve_scheduled_brief(key):
        _post_reserved(client, state, "brief", key, channel=channel, text=text)


def run_manual_brief(
    client: WebClient, settings: Settings, state: State, connections: ConnectionStore | None, request_id: str,
) -> str:
    """Send the same Morning brief as a one-off owner DM, independent of its schedule."""
    kind = "brief_manual"
    if not request_id:
        return "failed"
    if not state.reserve(kind, request_id):
        return "already_requested"
    try:
        settings.require_slack()
        channel = client.conversations_open(users=settings.slack_user_id)["channel"]["id"]
        day = datetime.now(settings.timezone).date()
        with meter_usage(state, "automation"):
            text = MORNING_BRIEF.render(settings, day, connections)
    except Exception as error:
        state.finish(kind, request_id, "failed")
        LOGGER.warning("Could not prepare manual brief (%s)", type(error).__name__)
        return "failed"
    return _post_reserved(client, state, kind, request_id, channel=channel, text=text)


def agent_routines_tick(client: WebClient, settings: Settings, state: State,
                        agent: SlackAgent, now: datetime) -> None:
    if not agent.connections.enabled():
        return
    store = agent.connections.routines
    for routine in store.list():
        day, due = routine.window(now)
        queued = store.preview_queue(routine)
        candidates = ([day.isoformat()] if due and not routine.paused else []) + queued
        for key in candidates:
            preview = key.startswith('preview:')
            if not store.claim(routine, key, scheduled=not preview):
                continue
            kind = 'agent_routine:' + routine.id
            started = monotonic()
            try:
                reply = agent.run_routine(routine, preview=preview)
                current = store.get(routine.id)
                if (not current or current.revision != routine.revision or
                        (not preview and (current.paused or not agent.connections.enabled()))):
                    state.finish(kind, key, 'canceled')
                    continue
                if reply.skipped and not preview:
                    state.finish(kind, key, 'skipped')
                    continue
                if not preview and not routine.window(now + timedelta(seconds=monotonic() - started))[1]:
                    state.finish(kind, key, 'missed_deadline')
                    continue
                if reply.waiting or reply.approval or reply.review_url:
                    raise SourceUnavailable('The routine could not complete its read-only run.')
                target = routine.destination
                if preview or target == 'dm':
                    target = client.conversations_open(users=settings.slack_user_id)['channel']['id']
                title = escape_text(routine.name)
                text = f'*Private preview · {title}*\n\n{reply.text}' if preview else reply.text
                _post_reserved(client, state, kind, key, channel=target, text=text)
            except Exception as error:
                state.finish(kind, key, 'failed')
                LOGGER.warning('Saved routine failed (%s)', type(error).__name__)
            return


def enqueue_managed_schedules(agent: SlackAgent, now: datetime) -> None:
    settings, connections = agent.settings, agent.connections
    local = now.astimezone(settings.timezone)
    day = local.date()
    start = datetime.combine(day, settings.brief_time, settings.timezone)
    if (day.weekday() in settings.brief_days and local >= start and not connections.state.brief_paused()
            and (settings.brief_catchup_minutes is None
                 or local < start + timedelta(minutes=settings.brief_catchup_minutes))):
        enqueue_routine(agent, 'morning_brief', day.isoformat(), scheduled=True, day=day.isoformat())
    if not connections.enabled():
        return
    for routine in connections.routines.list():
        local_day, due = routine.window(now)
        if due and not routine.paused:
            enqueue_routine(agent, routine.id, local_day.isoformat(), scheduled=True, day=local_day.isoformat())


def post_timed_routine_links(client: WebClient, agent: SlackAgent, now: datetime) -> None:
    connections = agent.connections
    if not connections.enabled():
        return
    for routine in connections.routines.list():
        config = routine.delivery
        if routine.paused or not config:
            continue
        local = now.astimezone(ZoneInfo(routine.timezone))
        day = local.date()
        due = datetime.combine(day, time.fromisoformat(config['at']), local.tzinfo)
        key = f'delivery:{day.isoformat()}'
        kind = f'agent_routine:{routine.id}'
        if (day.weekday() not in routine.days or not due <= local < due + timedelta(minutes=1)
                or connections.state.contains(kind, key)):
            continue
        channel = routine.destination
        if channel == 'dm':
            channel = client.conversations_open(users=agent.settings.slack_user_id)['channel']['id']
        text = link_post(config, day)
        if connections.enabled() and connections.routines.claim(routine, key, scheduled=True):
            _post_reserved(client, connections.state, kind, key, channel=channel, text=text)


def _scheduled_run_valid(agent: SlackAgent, data: dict) -> bool:
    definition = data.get('routine')
    routine = agent.connections.routines.get(definition['id']) if definition else None
    if definition and (routine is None or routine.revision != definition['revision']):
        return False
    if not data.get('scheduled'):
        return True
    if data['kind'] == 'brief':
        settings = agent.settings
        now = datetime.now(settings.timezone)
        start = datetime.combine(now.date(), settings.brief_time, settings.timezone)
        return (not agent.connections.state.brief_paused() and data['day'] == now.date().isoformat()
                and (settings.brief_catchup_minutes is None
                     or now < start + timedelta(minutes=settings.brief_catchup_minutes)))
    if not routine or routine.paused or not agent.connections.enabled():
        return False
    day, due = routine.window(datetime.now(agent.settings.timezone))
    return due and day.isoformat() == data['day']


def managed_tick(client: WebClient, agent: SlackAgent, *, exclude: str = '') -> str:
    store, state = agent.connections.managed, agent.connections.state
    store.release_expired_reviews()
    run = store.next(exclude=exclude)
    if not run:
        return ''
    data = run.payload
    if not _scheduled_run_valid(agent, data):
        store.finish(run.id, 'canceled')
        return run.id
    channel, thread = data['channel'], data['thread']
    if not channel:
        routine = data.get('routine')
        if data.get('scheduled') and routine and routine['destination'] != 'dm':
            channel = routine['destination']
        else:
            channel = client.conversations_open(users=agent.settings.slack_user_id)['channel']['id']
    if data['kind'] == 'dm':
        _remember_message(agent, channel, thread, data['ts'], 'user', data['prompt'])
    with (slack_progress(client, channel, thread) if thread else nullcontext()) as status:
        if run.status in {'ready', 'posting'}:
            reply = AgentReply(**run.output)
        else:
            try:
                reply = advance_run(agent, run)
            except SourceUnavailable as error:
                if data['kind'] != 'dm':
                    store.finish(run.id, 'failed', {'text': str(error)})
                    return run.id
                reply = AgentReply(escape_text(str(error)))
            if reply is None:
                return run.id
            store.finish(run.id, 'ready', asdict(reply))
        review = reply.approval or reply.review_url.rsplit('/', 1)[-1]
        kind = 'managed_review' if review else data['kind']
        delivery = f'{run.id}:{review}' if review else data['delivery_key']
        if reply.skipped:
            store.finish(run.id, 'skipped')
            return run.id
        if not _scheduled_run_valid(agent, data):
            store.finish(run.id, 'canceled')
            return run.id
        if data.get('scheduled') and (definition := data.get('routine')) and definition.get('delivery'):
            routine = agent.connections.routines.get(definition['id'])
            if routine and agent.connections.routines.claim(routine, data['delivery_key'], scheduled=True):
                state.finish(kind, delivery, 'completed')
            store.finish(run.id, 'completed')
            return run.id
        store.finish(run.id, 'posting')
        existing = state.delivery_status(kind, delivery)
        if existing is None:
            reserved = state.reserve_scheduled_brief(delivery) if kind == 'brief' else state.reserve(kind, delivery)
            if reserved:
                target = {'channel': channel, **({'thread_ts': thread} if thread else {})}
                existing = _post_reserved(client, state, kind, delivery,
                                          agent=agent if thread else None, **target, **_agent_message(reply))
            else:
                existing = state.delivery_status(kind, delivery) or 'canceled'
        if existing == 'in_flight':
            state.finish(kind, delivery, 'unknown')
            existing = 'unknown'
        waiting = bool(review and existing in {'sent', 'unknown'})
        if status is not None:
            status.waiting = waiting or reply.waiting
        store.finish(run.id, 'approval' if waiting else existing, expected='posting')
    return run.id


def create_app(
    client: WebClient, settings: Settings, state: State,
    connections: ConnectionStore | None = None, dashboard_url: str = "", agent: SlackAgent | None = None,
) -> App:
    app = App(client=client)

    @app.middleware
    def persist_managed_dm(body, next):
        event = body.get('event') or {}
        if event.get('type') == 'message' and _owner_dm(event, settings):
            message = _message_text(event)
            if message and _uses_managed_queue(agent, settings, event, message):
                enqueue_chat(agent, event, message)
                return BoltResponse(status=200, body='')
        return next()

    @app.event("message")
    def on_message(event: dict) -> None:
        handle_dm(event, client, settings, state, connections, dashboard_url, agent)

    @app.action(re.compile(r"^agent_(approve|decline)$"))
    def on_approval(ack, body, action):
        ack()
        if agent is None or body.get("user", {}).get("id") != settings.slack_user_id:
            return
        approval = action.get("value", "")
        channel = body.get("channel", {}).get("id", "")
        thread = body.get("message", {}).get("thread_ts")
        try:
            if channel.startswith("D") and thread:
                lock = _THREAD_LOCKS[hash((channel, thread)) % len(_THREAD_LOCKS)]
                with lock, slack_progress(client, channel, thread) as status:
                    channel, thread, reply = agent.decide(approval, approved=action["action_id"] == "agent_approve")
                    status.waiting = reply.waiting or bool(reply.approval or reply.review_url)
                    post_agent_reply(client, channel, thread, reply, agent=agent)
        except SourceUnavailable as error:
            channel = body.get("channel", {}).get("id", "")
            thread = body.get("message", {}).get("thread_ts")
            if channel.startswith("D") and thread:
                _post_message(client, channel=channel, thread_ts=thread, text=escape_text(str(error)))
        except Exception as error:
            LOGGER.warning("Slack approval could not be delivered (%s)", type(error).__name__)

    return app


def run_bot(
    settings: Settings, state: State, connections: ConnectionStore | None = None,
    dashboard_url: str = "", stop: Event | None = None, agent: SlackAgent | None = None,
) -> None:
    client = _slack_client(settings)
    app = create_app(client, settings, state, connections, dashboard_url, agent)
    handler = SocketModeHandler(app, settings.slack_app_token)
    owns_stop = stop is None
    stop = stop or Event()

    def schedule() -> None:
        while not stop.is_set():
            try:
                scheduled_tick(client, settings, state, datetime.now(settings.timezone), connections)
            except Exception as error:
                LOGGER.warning("Could not prepare scheduled brief (%s)", type(error).__name__)
            stop.wait(30)

    def schedule_routines() -> None:
        while not stop.is_set():
            try:
                agent_routines_tick(client, settings, state, agent, datetime.now(settings.timezone))
            except Exception as error:
                LOGGER.warning('Could not check saved routines (%s)', type(error).__name__)
            stop.wait(15)

    def managed_schedules() -> None:
        while not stop.is_set():
            try:
                now = datetime.now(settings.timezone)
                enqueue_managed_schedules(agent, now)
                post_timed_routine_links(client, agent, now)
            except Exception as error:
                LOGGER.warning('Could not queue managed schedules (%s)', type(error).__name__)
            stop.wait(15)

    def managed_worker() -> None:
        previous = ''
        while not stop.is_set():
            try:
                previous = managed_tick(client, agent, exclude=previous)
            except Exception as error:
                LOGGER.warning('Could not advance managed work (%s)', type(error).__name__)
                stop.wait(5)
            stop.wait(1)

    try:
        handler.connect()
        LOGGER.info("Slack bot started. Brief scheduled for %s (%s).",
                    settings.brief_time.strftime("%H:%M"), settings.timezone.key)
        if agent is not None and settings.openai_agent_runtime == 'managed':
            Thread(target=managed_schedules, name='managed-schedules', daemon=True).start()
            Thread(target=managed_worker, name='managed-worker', daemon=True).start()
        else:
            Thread(target=schedule, name="daily-brief", daemon=True).start()
            if agent is not None:
                Thread(target=schedule_routines, name="agent-routines", daemon=True).start()
        while not stop.wait(60):
            pass
    finally:
        if owns_stop:
            stop.set()
        handler.close()


def send_test_brief(settings: Settings) -> str:
    settings.require_slack()
    day = datetime.now(settings.timezone).date()
    brief = build_brief(settings, day, require_all=True)
    client = _slack_client(settings)
    channel = client.conversations_open(users=settings.slack_user_id)["channel"]["id"]
    posted = _post_message(client, channel=channel, text=f"*Test delivery*\n\n{brief}")
    try:
        return client.chat_getPermalink(channel=channel, message_ts=posted["ts"])["permalink"]
    except (SlackApiError, OSError, KeyError):
        LOGGER.warning("Slack accepted the test brief. Could not retrieve the message link.")
        return ""
