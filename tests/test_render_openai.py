from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from promotheus.config import ConfigError, Settings
from promotheus.render_openai import TOKEN_ENDPOINT, _WorkloadTokenCache, openai_bearer
from promotheus.sources import SourceUnavailable


class RenderOpenAIAuthTests(TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.token_file = Path(directory.name) / "identity.jwt"
        self.token_file.write_text("test.header.signature\n")
        self.environment = {
            "OPENAI_API_KEY": "mock-static-api-key",
            "OPENAI_IDENTITY_PROVIDER_ID": "test-idp",
            "OPENAI_SERVICE_ACCOUNT_ID": "test-account",
            "OPENAI_IDENTITY_TOKEN_FILE": str(self.token_file),
        }

    def settings(self, **overrides: str) -> Settings:
        with patch.dict(os.environ, self.environment | overrides, clear=True), patch("promotheus.config.load_dotenv"):
            return Settings.load()

    def test_static_key_remains_default_until_mode_is_switched(self) -> None:
        settings = self.settings()
        self.assertTrue(settings.openai_configured)
        with patch("promotheus.render_openai.requests.post") as network:
            self.assertEqual(openai_bearer(settings), "mock-static-api-key")
        network.assert_not_called()

    def test_incomplete_oidc_configuration_is_rejected_with_static_key_present(self) -> None:
        for field in (
            "OPENAI_IDENTITY_PROVIDER_ID", "OPENAI_SERVICE_ACCOUNT_ID", "OPENAI_IDENTITY_TOKEN_FILE",
        ):
            with self.subTest(field=field), self.assertRaises(ConfigError):
                self.settings(OPENAI_AUTH_MODE="render_oidc", **{field: ""})

    def test_refresh_uses_absolute_expiration_and_reads_rotated_subject_file(self) -> None:
        settings = self.settings(OPENAI_AUTH_MODE="render_oidc", OPENAI_API_KEY="")
        self.assertTrue(settings.openai_configured)
        first = Mock(status_code=200)
        first.json.return_value = {"access_token": "first-short-lived-token", "expires_at": 1_150, "token_type": "Bearer"}
        second = Mock(status_code=200)
        second.json.return_value = {"access_token": "next-short-lived-token", "expires_at": 1_300, "token_type": "Bearer"}
        with (
            patch("promotheus.render_openai._workload_tokens", _WorkloadTokenCache()),
            patch("promotheus.render_openai.requests.post", side_effect=[first, second]) as network,
            patch("promotheus.render_openai.time", return_value=1_000) as clock,
        ):
            self.assertEqual(openai_bearer(settings), "first-short-lived-token")
            self.token_file.write_text("rotated.header.signature")
            clock.return_value = 1_130
            self.assertEqual(openai_bearer(settings), "first-short-lived-token")
            clock.return_value = 1_136
            self.assertEqual(openai_bearer(settings), "next-short-lived-token")
        self.assertEqual(network.call_count, 2)
        first_request, next_request = network.call_args_list
        self.assertEqual(first_request.args, (TOKEN_ENDPOINT,))
        self.assertFalse(first_request.kwargs["allow_redirects"])
        self.assertEqual(first_request.kwargs["json"]["subject_token"], "test.header.signature")
        self.assertEqual(next_request.kwargs["json"]["subject_token"], "rotated.header.signature")

    def test_failed_oidc_refuses_to_use_the_static_key(self) -> None:
        settings = self.settings(OPENAI_AUTH_MODE="render_oidc")
        response = Mock(status_code=401)
        response.json.return_value = {"internal_details": "something-sensitive"}
        with (
            patch("promotheus.render_openai._workload_tokens", _WorkloadTokenCache()),
            patch("promotheus.render_openai.requests.post", return_value=response),
            self.assertRaisesRegex(SourceUnavailable, "HTTP 401") as error,
        ):
            openai_bearer(settings)
        self.assertNotIn("something-sensitive", str(error.exception))
        self.assertEqual(openai_bearer(replace(settings, openai_auth_mode="api_key")), "mock-static-api-key")

    def test_invalid_subject_is_rejected_before_network(self) -> None:
        settings = self.settings(OPENAI_AUTH_MODE="render_oidc")
        self.token_file.write_text("not a JWT")
        with (
            patch("promotheus.render_openai._workload_tokens", _WorkloadTokenCache()),
            patch("promotheus.render_openai.requests.post") as network,
            self.assertRaisesRegex(SourceUnavailable, "valid OpenAI identity token"),
        ):
            openai_bearer(settings)
        network.assert_not_called()
