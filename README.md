# Promotheus

Promotheus is a self-hosted personal agent for Slack. It can send you a calendar
and Todoist brief, research questions on demand, and use tools from accounts you
connect. The private dashboard manages connections and the Morning brief schedule.

- **Slack** is where you chat, review proposed changes, and receive briefs.
- **Connections** is where you authorize providers and enable their tools in Slack.
- **Automations** shows the Morning brief schedule and delivery history, with
  controls to run it now, pause it, or resume it.

## Run the dashboard locally

Install [Git](https://git-scm.com/downloads) and
[uv](https://docs.astral.sh/uv/getting-started/installation/). The commands below
use a macOS or Linux shell.

```sh
git clone https://github.com/divingsbysangam/promotheus-oss.git
cd promotheus-oss
uv sync --locked --python 3.12
cp .env.example .env
chmod 600 .env
```

Run `openssl rand -hex 32` twice and put the two independent values in your local
`.env` as `DASHBOARD_PASSWORD` and `CONNECTIONS_KEY`. Keep the second value with
your SQLite database backups. It encrypts provider credentials and signs
dashboard sessions.

```sh
uv run --locked --python 3.12 python -m promotheus serve --web-only
```

Open [Connections on localhost](http://127.0.0.1:10000/connections) and enter your
dashboard password. This mode lets you explore the dashboard before setting up
Slack and external accounts.

## Connect your Slack workspace

1. Open [Slack API Apps](https://api.slack.com/apps), create an app **From a
   manifest** in your workspace, paste [slack-manifest.yaml](slack-manifest.yaml),
   and install it. You need permission to install apps in that workspace.
2. In **OAuth & Permissions**, copy the bot user OAuth token into
   `SLACK_BOT_TOKEN`. In **Basic Information → App-Level Tokens**, create an
   app-level token with `connections:write` and set `SLACK_APP_TOKEN`.
3. Copy your Slack member ID from your Slack profile and set `SLACK_USER_ID`.
   Optionally set `SLACK_WORKSPACE_URL` to your workspace homepage to personalize
   the **Open in Slack** link.
4. Start the dashboard, Slack listener, and scheduler together.

```sh
uv run --locked --python 3.12 python -m promotheus serve
```

Open Promotheus in Slack and DM it `brief`. The manifest enables Slack’s Agent
messaging experience. If you update an existing app, reauthorize it in
the workspace to apply the `assistant:write` scope. You can upload the
[Promotheus icon](promotheus/static/promotheus-icon.png) under **Basic Information →
Display Information**. [Slack Agent setup](https://docs.slack.dev/ai/developing-agents/) ·
[Slack Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/)

## Set up the Morning brief

- **Google Calendar.** Enable the Calendar API and create a **Desktop app** OAuth
  client in your Google Cloud project. If the app is in External Testing, add
  your Google account as a test user. Save the client JSON in `.local/`, then run
  the command below to authorize read access. Google applies expiry rules to
  refresh tokens for apps in testing. [Google Calendar OAuth quickstart](https://developers.google.com/workspace/calendar/api/quickstart/python)
- **Todoist.** Save your developer token in `TODOIST_API_TOKEN`. The brief
  reads active tasks that are due today or overdue. [Todoist API documentation](https://developer.todoist.com/api/v1/)
- **OpenAI.** Set `OPENAI_API_KEY` to add the focus note and enable AI-powered
  research and connected-tool requests. The brief sends selected titles,
  times, due dates, and priorities to generate the focus note. Calendar
  descriptions and attendees are excluded from that request. OpenAI and other
  providers can have their own usage charges.

```sh
mkdir -p -m 700 .local
uv run --locked --python 3.12 python -m promotheus authorize-calendar .local/google-client.json
uv run --locked --python 3.12 python -m promotheus preview
```

The default schedule is 9:00 a.m. UTC every day. Set `BRIEF_TIMEZONE` to your IANA
timezone, `BRIEF_TIME` to your desired 24-hour time, and `BRIEF_DAYS` to the days
you want. Set `BRIEF_CATCHUP_MINUTES` to bound how late a missed brief can be sent.
Restart the process after editing these values. [Sample configuration](.env.example)

With the Slack agent enabled, ask “Run my morning brief now” to request the same
report on demand. To send a labeled test to your own DM, run the following
after configuring Calendar, Todoist, Slack, and OpenAI:

```sh
uv run --locked --python 3.12 python -m promotheus test-delivery
```

The `preview` command prints the brief locally. The `test-delivery` command
sends one Slack message. **Automations** and the `history` command show delivery
status.

## Connect apps for the agent

Set `DASHBOARD_URL` to your own public HTTPS origin for OAuth. Render can supply
its HTTPS origin automatically. The Dashboard **Discover** tab shows each
provider’s sign-in or API-key flow. Under **Manage**, enable just the providers
you want the Slack agent to use. OpenAI processes the current request, recent
replies in that Slack thread, and relevant records returned by tools you enable.
Promotheus uses a review step for tool writes.

Google Workspace tools use a separate, agent-enabled OAuth **web application**
client. Register the redirect URI shown in Connections. Choose **Set up Google
sign-in** from an authenticated dashboard session to link your Google account
for future dashboard logins. [Google Workspace MCP setup](https://developers.google.com/workspace/guides/configure-mcp-servers)

Cora uses its official CLI through a private MCP bridge. Install the Cora CLI
if running locally. Google Photos uses Composio for app-created albums and media.
Some providers require additional project configuration, a preview enrollment,
or a provider subscription. Their setup screens link to the relevant guidance.
[Cora CLI](https://help.cora.computer/en/articles/16194141-using-the-cora-cli) ·
[Google Photos on Composio](https://docs.composio.dev/toolkits/googlephotos)

In **Connections → Spotify**, import a PKCE token JSON file with `client_id`, `refresh_token`, and
`scope`, or add the displayed redirect URI to your Spotify developer app and sign in with its client ID.
Enable Spotify for Slack after connecting. The agent can verify connectivity and propose adding exact
Spotify track or episode links to a playlist. Playlist changes require approval. The connection keeps
Spotify response content outside the model. [Spotify OAuth setup](https://developer.spotify.com/documentation/web-api/tutorials/code-pkce-flow)

## Use the OpenAI managed runtime

Set `OPENAI_AGENT_RUNTIME=managed` with an OpenAI project credential authorized to use the
[Agents API](https://developers.openai.com/api/docs/guides/agents-api/overview).
Private Slack threads use durable sessions. Promotheus discovers enabled MCP tools as needed and
carries out approved calls with your connections. Chat and saved routines use the same worker.

Open **Memory** to add, correct, or forget durable preferences. Ask about earlier work in a fresh
private DM to find relevant Slack threads. **Usage → Managed runs** shows recent requests and
routine deliveries. The application stores queued messages and saved results in its encrypted
SQLite state. Keep one service instance on its persistent disk.

Set `SCHEDULED_AUTOMATION_WRITES=true` to let managed scheduled routines carry out writes described
in their saved instructions, using their enabled connections. Private previews remain read-only.
An automation can also have a separate timed link post, which sends one Slack message per scheduled
day and can check which report sections appeared on that day's publication page.

To reuse a compatible static briefs hub generator, set `BRIEFS_HUB_SEED` to a
private directory with `hub.py`, its static files and dependencies, `inbox/`,
and `state/notion_urls.json`. Add a `promotheus.json` object with `routine`
(the saved routine ID), `account` (the Cloudflare account ID), `project`, and
`branch` (the project's production branch). The generator must accept
`drop -` and `--slim DATE --out DIRECTORY --base-url URL`. Promotheus copies
the seed to persistent storage beside `STATE_DB` and uses the scheduled
routine's enabled Cloudflare OAuth connection to publish the whole build.
Keep provider credentials and personal brief archives out of public source.

## Deploy on Render

Fork this repo and point a Render Blueprint at [render.yaml](render.yaml).
The Blueprint runs one Python web service with a persistent disk. Enter your own
values in Render’s environment settings, including the contents of the Calendar
token JSON in `GOOGLE_CALENDAR_TOKEN_JSON` if you configured that source. Keep
one instance for the SQLite database and Slack Socket Mode listener.

For a custom domain, add it to your service and register its OAuth callback
where required. Configure `DASHBOARD_CUSTOM_URL` if you serve the dashboard at
an additional trusted HTTPS origin. Add your workspace URL and scheduling
preferences in the service’s environment settings. A Render service and disk
can incur charges. [Render Blueprint documentation](https://render.com/docs/infrastructure-as-code) ·
[Custom domains](https://render.com/docs/custom-domains)

## Development

```sh
uv run --locked --python 3.12 python -m unittest discover -s tests -v
```

See [Contributing](CONTRIBUTING.md). Promotheus is licensed under the
[MIT License](LICENSE).
