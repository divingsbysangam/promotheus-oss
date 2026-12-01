from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, time, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from slack_bolt.request import BoltRequest
from slack_sdk import WebClient
from slack_sdk.web.slack_response import SlackResponse

from promotheus.bot import create_app, handle_dm, scheduled_tick, send_test_brief
from promotheus.brief import build_brief
from promotheus.config import Settings
from promotheus.research import research_answer
from promotheus.sources import CalendarEvent, SourceUnavailable, Task, load_events, load_tasks
from promotheus.state import State


class BriefTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.settings = Settings(
            timezone=ZoneInfo("Asia/Kolkata"),
            brief_time=time(9),
            brief_days=frozenset(range(5)),
            calendar_id="primary",
            google_token_file=folder / "google.json",
            todoist_token="test-token",
            state_db=folder / "state.sqlite3",
            slack_bot_token="xoxb-example",
            slack_app_token="xapp-example",
            slack_user_id="UOWNER",
        )
        self.state = State(self.settings.state_db)
        self.day = date(2026, 12, 1)

    def test_calendar_uses_local_day_and_reads_later_pages(self):
        self.settings.google_token_file.touch()
        timed_event = {
            "summary": "Morning meeting",
            "htmlLink": "https://calendar.google.com/calendar/event?eid=abc",
            "start": {"dateTime": "2026-12-01T04:30:00Z"},
            "end": {"dateTime": "2026-12-01T05:00:00Z"},
        }
        all_day_event = {
            "summary": "Offsite",
            "start": {"date": "2026-12-01"},
            "end": {"date": "2026-12-02"},
        }
        with (
            patch("promotheus.sources.Credentials.from_authorized_user_file"),
            patch("promotheus.sources.AuthorizedSession") as authorized_session,
        ):
            session = authorized_session.return_value.__enter__.return_value
            session.get.side_effect = [
                Mock(**{"json.return_value": {"nextPageToken": "page2", "items": [timed_event]}}),
                Mock(**{"json.return_value": {"items": [{"status": "cancelled"}, all_day_event]}}),
            ]
            events = load_events(self.settings, self.day)
            first = session.get.call_args_list[0].kwargs["params"]
            last = session.get.call_args_list[1].kwargs["params"]

        self.assertEqual(first["timeMin"], "2026-12-01T00:00:00+05:30")
        self.assertEqual(first["timeMax"], "2026-12-02T00:00:00+05:30")
        self.assertEqual(last["pageToken"], "page2")
        self.assertEqual([event.title for event in events], ["Morning meeting", "Offsite"])
        self.assertEqual(events[0].start.hour, 10)
        self.assertIsNone(events[1].start)

    def test_todoist_filters_and_orders_all_pages_using_local_due_dates(self):
        def task(identifier, due_date, priority):
            return {
                "id": identifier, "content": identifier, "priority": priority,
                "due": {"date": due_date} if due_date else None,
            }

        with patch("promotheus.sources.requests.Session") as todoist_session:
            session = todoist_session.return_value.__enter__.return_value
            session.get.side_effect = [
                Mock(**{"json.return_value": {
                    "results": [task("overdue", "2026-11-30", 1), task("later", "2026-12-02", 4)],
                    "next_cursor": "more",
                }}),
                Mock(**{"json.return_value": {
                    "results": [
                        task("urgent", "2026-11-30T20:00:00Z", 4),
                        task("floating", "2026-12-01T17:00:00", 2),
                        task("undated", None, 4),
                    ],
                    "next_cursor": None,
                }}),
            ]
            tasks = load_tasks(self.settings, self.day)
            self.assertEqual(session.get.call_args.kwargs["params"]["cursor"], "more")

        self.assertEqual([task.title for task in tasks], ["urgent", "floating", "overdue"])
        self.assertEqual(tasks[0].due_date, self.day)
        self.assertEqual(tasks[0].due_time, time(1, 30))
        self.assertEqual(tasks[1].due_time, time(17))

    def test_brief_reports_missing_calendar_and_still_renders_todoist(self):
        with patch("promotheus.brief.load_tasks", return_value=[]) as tasks:
            text = build_brief(self.settings, self.day)
        tasks.assert_called_once_with(self.settings, self.day)
        self.assertIn("Connect Google Calendar", text)
        self.assertIn("No tasks due today.", text)

    def test_focus_sends_only_selected_brief_fields(self):
        settings = replace(self.settings, openai_api_key="test-key")
        with (
            patch("promotheus.brief.load_events", return_value=[
                CalendarEvent("Planning", "https://calendar.google.com/event?eid=private", None, None),
            ]),
            patch("promotheus.brief.load_tasks", return_value=[
                Task("Submit draft", "https://app.todoist.com/app/task/private", self.day, None, 4),
            ]),
            patch("promotheus.openai_api.requests.post") as post,
        ):
            post.return_value.json.return_value = {
                "status": "completed",
                "output": [{"type": "message", "content": [
                    {"type": "output_text", "text": "Submit the draft first. <!channel>"},
                ]}],
            }
            text = build_brief(settings, self.day, require_all=True)

        self.assertIn("Submit the draft first. &lt;!channel&gt;", text)
        payload = post.call_args.kwargs["json"]
        self.assertFalse(payload["store"])
        self.assertNotIn("private", payload["input"])
        self.assertEqual(json.loads(payload["input"])["tasks"][0]["priority"], "P1")

    def test_live_test_never_posts_when_a_source_is_unavailable(self):
        with patch("promotheus.bot._slack_client") as client:
            with self.assertRaisesRegex(SourceUnavailable, "Connect Google Calendar"):
                send_test_brief(self.settings)
            client.assert_not_called()

    def test_research_returns_clickable_citations_and_escapes_slack_mentions(self):
        settings = replace(self.settings, openai_api_key="test-key")
        snippet = "Public fact & context. <!channel>"
        url = "https://example.com/source"
        with patch("promotheus.openai_api.requests.post") as post:
            post.return_value.json.return_value = {
                "status": "completed",
                "output": [
                    {"type": "web_search_call"},
                    {"type": "message", "content": [{
                        "type": "output_text", "text": snippet, "annotations": [
                            {"type": "url_citation", "start_index": 0, "end_index": 12, "url": url},
                            {"type": "url_citation", "start_index": 0, "end_index": 15,
                             "url": "https://example.com|<!channel>"},
                        ],
                    }]},
                ],
            }
            reply = research_answer(settings, "Find a public source.")

        self.assertIn(f"<{url}|[1]>", reply)
        self.assertIn("&amp; context. &lt;!channel&gt;", reply)
        self.assertNotIn("https://example.com|", reply)
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["input"], "Find a public source.")
        self.assertEqual(payload["tools"][0]["type"], "web_search")
        self.assertEqual(payload["max_tool_calls"], 2)
        self.assertFalse(payload["store"])

    def test_research_dm_replies_in_thread_and_deduplicates_retry(self):
        client = Mock(spec=WebClient)
        client.chat_postMessage.return_value = {"ts": "10.2"}
        event = {
            "channel_type": "im", "channel": "DTEST", "user": "UOWNER",
            "ts": "10.1", "thread_ts": "10.0", "text": "Research\nWhat is a Git worktree?",
        }
        with patch("promotheus.bot.research_answer", return_value="A sourced answer") as research:
            handle_dm(event, client, self.settings, self.state)
            handle_dm(event, client, self.settings, self.state)
        research.assert_called_once_with(self.settings, "What is a Git worktree?")
        client.chat_postMessage.assert_called_once()
        self.assertEqual(client.chat_postMessage.call_args.kwargs["thread_ts"], "10.0")

    def test_slack_event_dispatch_replies_in_thread_once_and_ignores_other_users(self):
        client = WebClient(token="xoxb-example")
        authorization = SlackResponse(
            client=client, http_verb="POST", api_url="https://slack.com/api/auth.test",
            req_args={}, data={"ok": True, "team_id": "TTEST", "user_id": "UBOT", "bot_id": "BBOT"},
            headers={}, status_code=200,
        )
        with patch.object(client, "auth_test", return_value=authorization):
            app = create_app(client, self.settings, self.state)
        executor = app._listener_runner.listener_executor
        self.addCleanup(executor.shutdown, wait=True)

        def dispatch(user, timestamp, **fields):
            return app.dispatch(BoltRequest(mode="socket_mode", body={
                "type": "event_callback",
                "team_id": "TTEST",
                "event_id": f"Ev{timestamp}",
                "event": {
                    "type": "message", "channel_type": "im", "channel": "DTEST",
                    "user": user, "ts": timestamp, "text": "What should I focus on today?",
                    **fields,
                },
            }))

        with (
            patch("promotheus.brief.load_events", return_value=[
                CalendarEvent("Planning & review", "https://calendar.google.com/event?eid=abc", None, None)
            ]),
            patch("promotheus.brief.load_tasks", return_value=[
                Task("Submit draft", "https://app.todoist.com/app/task/abc", date(2000, 1, 1), None, 4)
            ]),
            patch.object(client, "chat_postMessage", return_value={"ts": "10.2"}) as post,
        ):
            self.assertEqual(dispatch("UOWNER", "10.1", thread_ts="10.0").status, 200)
            self.assertEqual(dispatch("UOWNER", "10.1", thread_ts="10.0").status, 200)
            self.assertEqual(dispatch("UOTHER", "10.3").status, 200)
            self.assertEqual(dispatch("UOWNER", "10.4", channel_type="channel").status, 200)
            executor.shutdown(wait=True)

        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["channel"], "DTEST")
        self.assertEqual(post.call_args.kwargs["thread_ts"], "10.0")
        self.assertIn("<https://calendar.google.com/event?eid=abc|Planning &amp; review>", post.call_args.kwargs["text"])
        self.assertIn("<https://app.todoist.com/app/task/abc|Submit draft> (P1", post.call_args.kwargs["text"])

    def test_scheduled_brief_uses_local_cutoff_and_persists_across_restart(self):
        client = Mock(spec=WebClient)
        client.conversations_open.return_value = {"channel": {"id": "DTEST"}}
        client.chat_postMessage.return_value = {"ts": "11.1"}
        with patch("promotheus.routines.build_brief", return_value="Today's report") as build:
            scheduled_tick(client, self.settings, self.state, datetime(2026, 12, 1, 3, 29, tzinfo=timezone.utc))
            client.chat_postMessage.assert_not_called()
            scheduled_tick(client, self.settings, self.state, datetime(2026, 12, 1, 3, 30, tzinfo=timezone.utc))
            restarted = State(self.settings.state_db)
            scheduled_tick(client, self.settings, restarted, datetime(2026, 12, 1, 8, tzinfo=timezone.utc))
            scheduled_tick(client, self.settings, restarted, datetime(2026, 12, 5, 8, tzinfo=timezone.utc))

        build.assert_called_once_with(self.settings, self.day, connections=None)
        client.conversations_open.assert_called_once_with(users="UOWNER")
        client.chat_postMessage.assert_called_once()
        self.assertEqual(client.chat_postMessage.call_args.kwargs["channel"], "DTEST")
        self.assertNotIn("thread_ts", client.chat_postMessage.call_args.kwargs)
        self.assertEqual(restarted.brief_history()[0][:2], ("2026-12-01", "sent"))

    def test_simultaneous_schedules_only_attempt_one_slack_post(self):
        client = Mock(spec=WebClient)
        client.conversations_open.return_value = {"channel": {"id": "DTEST"}}
        client.chat_postMessage.return_value = {"ts": "11.1"}
        now = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
        with (
            patch("promotheus.routines.build_brief", return_value="Today's report"),
            ThreadPoolExecutor(max_workers=4) as pool,
        ):
            runs = [pool.submit(scheduled_tick, client, self.settings, self.state, now) for _ in range(4)]
            for run in runs:
                run.result()
        client.chat_postMessage.assert_called_once()

    def test_worker_skips_today_when_started_after_its_catchup_window(self):
        client = Mock(spec=WebClient)
        settings = replace(self.settings, brief_catchup_minutes=60)
        now = datetime(2026, 12, 1, 4, 30, tzinfo=timezone.utc)

        scheduled_tick(client, settings, self.state, now)

        client.conversations_open.assert_not_called()
        self.assertEqual(self.state.brief_history(), [])

    def test_unknown_slack_delivery_is_recorded_without_automatic_repost(self):
        client = Mock(spec=WebClient)
        client.conversations_open.return_value = {"channel": {"id": "DTEST"}}
        client.chat_postMessage.side_effect = TimeoutError
        now = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
        no_sources = replace(self.settings, todoist_token="")
        with self.assertLogs("promotheus.bot", level="WARNING"):
            scheduled_tick(client, no_sources, self.state, now)
        scheduled_tick(client, no_sources, self.state, now)
        client.chat_postMessage.assert_called_once()
        self.assertEqual(self.state.brief_history()[0][:2], ("2026-12-01", "unknown"))
