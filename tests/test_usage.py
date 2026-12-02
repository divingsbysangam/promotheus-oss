import asyncio
from datetime import UTC, datetime, time
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from agents import ModelSettings, ModelTracing
from openai import AsyncOpenAI
from openai.types.responses import Response

from promotheus.agent import MeteredResponsesModel
from promotheus.config import Settings
from promotheus.connections import ConnectionStore
from promotheus.dashboard import create_dashboard
from promotheus.openai_api import create_response
from promotheus.sources import SourceUnavailable
from promotheus.state import State
from promotheus.usage import meter_usage, record_openai, track_connection, usage_report


class UsageTests(TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.directory = Path(work.name)
        self.state = State(self.directory / "state.sqlite3")
        self.zone = ZoneInfo("Asia/Kolkata")

    def test_activity_reports_local_dates_and_paginated_calls_without_provider_details(self):
        self.state.reserve("dm", "example")
        self.state.finish("dm", "example", "sent")
        self.state.reserve("brief", "example")
        self.state.finish("brief", "example", "failed")
        self.state.reserve("dm", "ignored")
        self.state.finish("dm", "ignored", "unknown")
        with meter_usage(self.state, "chat"):
            for _ in range(10):
                with track_connection(None, "notion", "notion-fetch"):
                    pass
            with self.assertRaises(SourceUnavailable):
                with track_connection(None, "notion", "unsafe name with a private query"):
                    raise SourceUnavailable("sensitive message body")
        with self.state.connect() as db:
            db.execute("UPDATE deliveries SET updated_at = '2026-12-01 20:00:00'")
            db.execute("UPDATE usage_connections SET started_at = '2026-12-01 20:00:00'")
        at = datetime(2026, 12, 2, 2, tzinfo=UTC)
        results = usage_report(self.state, self.zone, at, 7, 1, activity=True)
        self.assertEqual([count for _, count in results["metrics"]], [1, 1, 0])
        self.assertEqual(results["daily"][-1][1], [1, 1, 0])
        self.assertEqual(results["daily"][-2][1], [0, 0, 0])
        self.assertEqual(results["connections"][0][:4], ("notion", "tool_call", "Chats", "failed"))
        self.assertEqual(len(results["connections"]), 10)
        next_page = usage_report(self.state, self.zone, at, 7, 2, activity=True)
        self.assertEqual(len(next_page["connections"]), 1)
        self.assertNotIn(b"sensitive message body", self.state.path.read_bytes())
        self.assertNotIn(b"private query", self.state.path.read_bytes())

    def test_costs_capture_metered_search_and_mark_missing_or_unknown_usage_unpriced(self):
        response = Mock()
        response.json.return_value = {
            "status": "completed", "model": "gpt-5.4-mini-2026-03-17",
            "usage": {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 20}, "output_tokens": 30},
            "output": [{"type": "web_search_call", "sensitive": "private search query"}],
        }
        with meter_usage(self.state, "chat"), patch("promotheus.openai_api.requests.post", return_value=response):
            create_response("test-key", {"model": "gpt-5.4-mini", "input": "private prompt"}, timeout=15)
        with meter_usage(self.state, "automation"):
            record_openai("future-model", {"input_tokens": 100, "output_tokens": 2})
            record_openai("gpt-5.4-mini", None)
        results = usage_report(self.state, self.zone, datetime.now(UTC), 30, 1, activity=False)
        self.assertEqual(results["measurements"], 3)
        self.assertEqual(results["unpriced"], 2)
        self.assertEqual(dict(results["cost_cards"]), {
            "Total estimated": "$0.010", "Automations": "—", "Chats": "$0.010",
        })
        with self.state.connect() as db:
            self.assertEqual(db.execute("SELECT cost_nanos FROM usage_openai WHERE category = 'chat'").fetchone(),
                             (10_196_500,))
        data = self.state.path.read_bytes()
        self.assertNotIn(b"private search query", data)
        self.assertNotIn(b"private prompt", data)
        self.assertNotIn(b"test-key", data)

    def test_dashboard_views_remain_private_and_show_empty_data(self):
        settings = Settings(self.zone, time(9), frozenset(range(7)), "primary",
                            self.directory / "google.json", "", self.state.path, "", "", "")
        connections = ConnectionStore(self.state, "usage-test-encryption-key")
        password = "usage-test-dashboard-password"
        client = create_dashboard(settings, connections, password, secure=False).test_client()
        self.assertEqual(client.get("/usage").location, "/login")
        login = client.get("/login")
        csrf = re.search(rb'name="csrf" value="([^"]+)"', login.data)[1].decode()
        self.assertEqual(client.post("/login", data={"csrf": csrf, "password": password}).status_code, 303)
        activity = client.get("/usage?view=activity&days=7")
        self.assertEqual(activity.status_code, 200)
        self.assertEqual(activity.headers["Cache-Control"], "no-store")
        self.assertIn(b"View daily counts", activity.data)
        self.assertIn(b"No connection calls recorded", activity.data)
        costs = client.get("/usage?view=costs&days=90")
        self.assertEqual(costs.status_code, 200)
        self.assertIn(b"No OpenAI requests recorded", costs.data)
        self.assertIn(b"OpenAI costs by model", costs.data)
        self.assertNotIn(b"$0.000", costs.data)
        self.assertEqual(client.get("/usage?days=8").status_code, 400)

    def test_agents_sdk_records_an_actual_response_shape_per_model_request(self):
        response = {
            "id": "resp-test", "object": "response", "created_at": 1, "status": "completed",
            "model": "gpt-5.4-mini-2026-03-17", "output": [], "parallel_tool_calls": False,
            "tool_choice": "auto", "tools": [],
            "usage": {
                "input_tokens": 10, "input_tokens_details": {"cached_tokens": 2, "cache_write_tokens": 0},
                "output_tokens": 4, "output_tokens_details": {"reasoning_tokens": 2}, "total_tokens": 14,
            },
        }

        async def run():
            async with AsyncOpenAI(api_key="fixture") as api:
                model = MeteredResponsesModel("gpt-5.4-mini", api)
                with patch.object(model, "_fetch_response", AsyncMock(return_value=Response.model_validate(response))):
                    await model.get_response(
                        None, "private content", ModelSettings(preserve_raw_usage=True), [], None, [],
                        ModelTracing.DISABLED,
                    )

        with meter_usage(self.state, "chat"):
            asyncio.run(run())
        with self.state.connect() as db:
            row = db.execute("SELECT input_tokens, cached_tokens, output_tokens, cost_nanos FROM usage_openai").fetchone()
        self.assertEqual(row, (10, 2, 4, 24_150))
