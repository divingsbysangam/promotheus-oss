from datetime import datetime, timedelta
import logging
import re
from threading import Event, Thread

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from .agent import AgentReply, SlackAgent
from .brief import build_brief
from .config import Settings
from .connections import ConnectionStore, notion_search
from .research import research_answer
from .routines import MORNING_BRIEF
from .slack_text import escape_text
from .sources import SourceUnavailable
from .state import State


LOGGER = logging.getLogger(__name__)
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


def post_agent_reply(client: WebClient, channel: str, thread: str, reply: AgentReply):
    return _post_message(client, channel=channel, thread_ts=thread, **_agent_message(reply))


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
            text = item.get("text", "").strip()
            if text and item.get("ts", "") < timestamp and (item.get("bot_id") or item.get("user") == event["user"]):
                earlier.append({"role": "assistant" if item.get("bot_id") else "user", "content": text[:2000]})
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    return earlier[-6:]


def _post_reserved(
    client: WebClient, state: State, kind: str, delivery_key: str, **message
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
        LOGGER.info("%s delivered", kind)
        return "sent"


def handle_dm(
    event: dict, client: WebClient, settings: Settings, state: State,
    connections: ConnectionStore | None = None, dashboard_url: str = "", agent: SlackAgent | None = None,
) -> None:
    if (
        event.get("channel_type") != "im"
        or event.get("user") != settings.slack_user_id
        or event.get("bot_id")
        or event.get("subtype")
    ):
        return
    message = event.get("text", "")
    if not message.strip():
        return
    channel, timestamp = event["channel"], event["ts"]
    key = f"{channel}:{timestamp}"
    if not state.reserve("dm", key):
        return

    thread = event.get("thread_ts") or timestamp
    if agent is not None and agent.connections.enabled():
        try:
            try:
                history = _thread_history(client, event)
            except (SlackApiError, OSError) as error:
                LOGGER.warning("Could not read Slack thread (%s)", type(error).__name__)
                history = []
            reply = agent.answer(message, history, channel, thread)
        except SourceUnavailable as error:
            reply = AgentReply(escape_text(str(error)))
        except Exception as error:
            LOGGER.warning("Agent DM failed (%s)", type(error).__name__)
            reply = AgentReply("I couldn’t finish this request. Try again or check your connections.")
        _post_reserved(client, state, "dm", key, channel=channel, thread_ts=thread, **_agent_message(reply))
        return

    words = message.split(maxsplit=1)
    command = words[0].lower()
    topic = words[1].strip() if len(words) == 2 else ""
    try:
        request = re.sub(r"\s+", " ", message.lower().strip().rstrip("!?."))
        if request in BRIEF_REQUESTS:
            answer = MORNING_BRIEF.render(settings, datetime.now(settings.timezone).date(), connections)
        elif command == "research" and topic:
            answer = research_answer(settings, topic)
        elif command == "notion" and topic and connections is not None:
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
        text = MORNING_BRIEF.render(settings, day, connections)
    except Exception as error:
        state.finish(kind, request_id, "failed")
        LOGGER.warning("Could not prepare manual brief (%s)", type(error).__name__)
        return "failed"
    return _post_reserved(client, state, kind, request_id, channel=channel, text=text)


def create_app(
    client: WebClient, settings: Settings, state: State,
    connections: ConnectionStore | None = None, dashboard_url: str = "", agent: SlackAgent | None = None,
) -> App:
    app = App(client=client)

    @app.event("message")
    def on_message(event: dict) -> None:
        handle_dm(event, client, settings, state, connections, dashboard_url, agent)

    @app.action(re.compile(r"^agent_(approve|decline)$"))
    def on_approval(ack, body, action):
        ack()
        if agent is None or body.get("user", {}).get("id") != settings.slack_user_id:
            return
        approval = action.get("value", "")
        try:
            channel, thread, reply = agent.decide(approval, approved=action["action_id"] == "agent_approve")
            post_agent_reply(client, channel, thread, reply)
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

    try:
        handler.connect()
        LOGGER.info("Slack bot started. Brief scheduled for %s (%s).",
                    settings.brief_time.strftime("%H:%M"), settings.timezone.key)
        Thread(target=schedule, name="daily-brief", daemon=True).start()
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
