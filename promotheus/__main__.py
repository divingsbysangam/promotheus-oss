import argparse
from datetime import datetime
import logging
import os
from pathlib import Path
import sys

from slack_sdk.errors import SlackApiError, SlackClientError

from .bot import run_bot, send_test_brief
from .brief import build_brief
from .config import ConfigError, Settings
from .render_openai import openai_bearer
from .sources import SourceUnavailable, authorize_calendar
from .state import State


def main() -> int:
    parser = argparse.ArgumentParser(description="Personal Slack brief")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="Start the Slack DM bot and scheduler")
    web = commands.add_parser("serve", help="Run the Connections page, Slack bot, and scheduler")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int)
    web.add_argument("--web-only", action="store_true", help="Start the settings page without Slack")
    commands.add_parser("preview", help="Read Calendar and Todoist and print today's brief")
    commands.add_parser("history", help="Show recent scheduled deliveries")
    commands.add_parser("test-delivery", help="Verify all sources and send one test brief to your Slack DM")
    commands.add_parser("check-openai-identity", help="Check the Render workload identity exchange")
    auth = commands.add_parser("authorize-calendar", help="Connect the Google Calendar account")
    auth.add_argument("client_file", type=Path, help="Google Desktop OAuth client JSON")
    auth.add_argument("--no-browser", action="store_true", help="Print the consent URL for manual opening")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    try:
        settings = Settings.load()
        if args.command == "authorize-calendar":
            try:
                authorize_calendar(
                    args.client_file, settings.google_token_file, open_browser=not args.no_browser
                )
            except SourceUnavailable:
                raise
            except Exception as error:
                raise ConfigError(f"Calendar authorization failed ({type(error).__name__}).") from None
            print(f"Calendar connected. Credentials saved to {settings.google_token_file}.")
        elif args.command == "preview":
            print(build_brief(settings, datetime.now(settings.timezone).date()))
        elif args.command == "test-delivery":
            permalink = send_test_brief(settings)
            print(f"Slack confirmed the test DM. {permalink}".rstrip())
        elif args.command == "check-openai-identity":
            if settings.openai_auth_mode != "render_oidc":
                raise ConfigError("Set OPENAI_AUTH_MODE=render_oidc to check the workload identity exchange.")
            openai_bearer(settings)
            print("OpenAI accepted the Render workload identity.")
        elif args.command == "history":
            rows = State(settings.state_db).brief_history()
            print("Brief date   Delivery      Updated (UTC)")
            for day, status, updated in rows:
                print(f"{day:12} {status:13} {updated}")
            if not rows:
                print("No scheduled deliveries yet.")
        elif args.command == "serve":
            from .dashboard import serve_dashboard

            serve_dashboard(settings, args.host, args.port or int(os.getenv("PORT", "10000")),
                            with_slack=not args.web_only)
        else:
            settings.require_slack()
            run_bot(settings, State(settings.state_db))
    except (ConfigError, SourceUnavailable) as error:
        print(error, file=sys.stderr)
        return 1
    except SlackApiError as error:
        print(f"Slack request failed ({error.response.get('error', 'Slack API error')}).", file=sys.stderr)
        return 1
    except (SlackClientError, OSError) as error:
        print(f"Slack request failed ({type(error).__name__}).", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
