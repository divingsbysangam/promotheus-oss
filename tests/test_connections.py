from datetime import date, time
from io import BytesIO
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from slack_sdk import WebClient

from promotheus.bot import handle_dm
from promotheus.brief import build_brief
from promotheus.config import Settings
from promotheus.connections import ConnectionStore
from promotheus.dashboard import create_dashboard
from promotheus.sources import SourceUnavailable
from promotheus.state import State


class ConnectionsTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.settings = Settings(
            ZoneInfo("Asia/Kolkata"), time(9), frozenset(range(7)), "primary",
            folder / "google.json", "existing-todoist-credential", folder / "state.sqlite3",
            "xoxb-test", "xapp-test", "UOWNER",
        )
        self.state = State(self.settings.state_db)
        self.store = ConnectionStore(self.state, "test-encryption-key")
        self.store.seed(self.settings)
        self.password = "test-owner-dash-password-key"
        self.client = create_dashboard(self.settings, self.store, self.password, secure=False).test_client()

    def csrf(self, path="/connections"):
        page = self.client.get(path)
        return re.search(rb'name="csrf" value="([^"]+)"', page.data).group(1).decode()

    def login(self):
        return self.client.post("/login", data={
            "csrf": self.csrf("/login"),
            "password": self.password,
        })

    def test_connections_are_private_and_credential_is_encrypted(self):
        response = self.client.get("/connections")
        self.assertTrue(response.location.endswith("/login"))
        self.assertEqual(self.login().status_code, 303)
        response = self.client.get("/connections")
        self.assertIn(b"Google Calendar", response.data)
        self.assertIn(b"Todoist", response.data)
        self.assertIn(b"Notion", response.data)
        self.assertNotIn(self.settings.todoist_token.encode(), response.data)
        self.assertNotIn(self.settings.todoist_token.encode(), self.state.path.read_bytes())
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_actions_require_csrf_and_disconnect_stays_disconnected_after_restart(self):
        self.login()
        self.assertEqual(self.client.post("/connections/todoist/disconnect").status_code, 400)
        response = self.client.post("/connections/todoist/disconnect", data={"csrf": self.csrf()})
        self.assertEqual(response.status_code, 303)
        self.store.seed(self.settings)
        self.assertFalse(self.store.status("todoist").connected)
        with self.assertRaisesRegex(SourceUnavailable, "Connect Todoist"):
            self.store.for_slack("todoist")

    def test_pause_is_enforced_when_building_the_slack_brief(self):
        self.login()
        self.client.post("/connections/todoist/pause", data={"csrf": self.csrf()})
        with patch("promotheus.brief.load_tasks") as tasks:
            message = build_brief(self.settings, date(2026, 12, 1), connections=self.store)
        tasks.assert_not_called()
        self.assertIn("Slack access to Todoist is paused", message)

    def test_google_upload_imports_refresh_credentials_and_enables_access_explicitly(self):
        self.login()
        with patch("promotheus.connections.check_connection", return_value="Calendar account") as check:
            self.client.post("/connections/calendar/connect", data={
                "csrf": self.csrf(),
                "credential": (BytesIO(
                    b'{"client_id":"id","client_secret":"test-secret","refresh_token":"refresh","token":"old"}'
                ), "google-token.json"),
            })
        self.assertNotIn("old", check.call_args.args[1])
        self.assertTrue(self.store.status("calendar").connected)
        self.assertFalse(self.store.status("calendar").slack_enabled)
        self.client.post("/connections/calendar/allow", data={"csrf": self.csrf()})
        self.assertIn("refresh", self.store.for_slack("calendar"))

    def test_notion_lookup_requires_grant_and_stays_in_owner_dm_thread(self):
        with patch("promotheus.connections.check_connection", return_value="Notion workspace"):
            self.store.save("notion", "test-notion-token", self.settings)
        client = Mock(spec=WebClient)
        client.chat_postMessage.return_value = {"ts": "1.2"}
        event = {
            "channel_type": "im", "channel": "DTEST", "user": "UOWNER",
            "ts": "1.1", "thread_ts": "1.0", "text": "notion editorial tracker",
        }
        with patch("promotheus.bot.notion_search", return_value="shared title") as search:
            handle_dm(event, client, self.settings, self.state, self.store)
            search.assert_not_called()
            self.store.set_slack("notion", True)
            handle_dm({**event, "ts": "1.3"}, client, self.settings, self.state, self.store)
            search.assert_called_once_with("test-notion-token", "editorial tracker")
        self.assertEqual(client.chat_postMessage.call_args.kwargs["thread_ts"], "1.0")
