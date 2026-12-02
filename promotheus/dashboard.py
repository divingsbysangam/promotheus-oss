from dataclasses import replace
from datetime import UTC, datetime, timedelta
import logging
import os
import re
import secrets
import signal
from threading import Event, Thread
from urllib.parse import urlencode, urlsplit

from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for
from waitress import serve

from . import github_oauth, mcp_registry, mcp_registry_oauth
from .agent import SlackAgent
from .bot import _slack_client, post_agent_reply, run_bot, run_manual_brief
from .managed_runtime import enqueue_routine
from .catalog import CATALOG, PROVIDER_LOGOS
from .composio_photos import finish_google_photos, start_google_photos
from .config import ConfigError, Settings
from .connections import PROVIDERS, ConnectionStore
from .google_login import GoogleLogin
from .mcp_connections import ACCOUNTS, SERVICES, MCPConnections
from .routines import AgentRoutine, MORNING_BRIEF, SAVED_ROUTINES
from .sources import SourceUnavailable
from .spotify_mcp import MAX_CREDENTIAL_BYTES
from .state import State
from .usage import PERIODS, usage_report


LOGGER = logging.getLogger(__name__)


def create_dashboard(
    settings: Settings, connections: ConnectionStore, password: str, *, secure: bool = True,
    mcp: MCPConnections | None = None, dashboard_url: str = "", agent: SlackAgent | None = None,
    dashboard_alias: str = "",
) -> Flask:
    app = Flask(__name__)
    app.jinja_env.globals["provider_logos"] = PROVIDER_LOGOS
    google_login = GoogleLogin(mcp) if mcp else None
    origins = {urlsplit(origin).netloc.lower(): origin for origin in (dashboard_url, dashboard_alias) if origin}
    app.config.update(
        SECRET_KEY=connections.session_key,
        SESSION_COOKIE_SECURE=secure,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(days=7),
        MAX_CONTENT_LENGTH=32 * 1024,
    )

    @app.before_request
    def protect():
        if request.endpoint in {"static", "health"}:
            return None
        if request.endpoint == "spotify_import":
            request.max_content_length = MAX_CREDENTIAL_BYTES + 4096
        g.google_subject = google_login.subject() if google_login else None
        g.owner = bool(session.get("owner")) and (
            g.google_subject is None or session.get("owner_subject") == g.google_subject
        )
        g.dashboard_origin = origins.get(request.host.lower(), dashboard_url if not secure else "")
        if request.method == "POST" and not secrets.compare_digest(
            request.form.get("csrf", "").encode(), session.get("csrf", "-").encode()
        ):
            abort(400)
        if request.endpoint not in {"login", "google_sign_in", "google_callback", "mcp_callback"} and not g.owner:
            if request.endpoint == "web_approval" and request.method == "GET":
                approval = request.view_args["approval"]
                if len(approval) == 43:
                    session["approval_login"] = approval
            return redirect(url_for("login"))
        return None

    @app.after_request
    def response_headers(response):
        if request.endpoint in {"github_register", "github_registered", "github_install",
                                "github_installed", "github_sign_in", "github_callback"}:
            LOGGER.info("GitHub setup %s returned HTTP %s (owner session: %s)",
                        request.endpoint, response.status_code, g.get("owner", False))
        form_action = "'self' https://github.com" if getattr(g, "github_registration_form", False) else "'self'"
        response.headers["Content-Security-Policy"] = (
            f"default-src 'self'; frame-ancestors 'none'; form-action {form_action}; base-uri 'none'"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.context_processor
    def template_csrf():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return {"csrf": session["csrf"], "memory_available": mcp is not None, "slack_workspace_url": settings.slack_workspace_url,
                "managed_runtime": settings.openai_agent_runtime == 'managed'}

    @app.template_filter("local_time")
    def local_time(value):
        if not value:
            return "Not checked yet"
        timestamp = datetime.fromisoformat(value).replace(tzinfo=UTC).astimezone(settings.timezone)
        return timestamp.strftime("%d %b, %H:%M %Z")

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.owner:
            return redirect(url_for("index"))
        if request.method == "POST":
            if g.google_subject:
                abort(405)
            if secrets.compare_digest(request.form.get("password", "").encode(), password.encode()):
                return sign_in_owner()
            return render_template("login.html", error="That access key didn’t match.")
        return render_template("login.html")

    def sign_in_owner(subject: str | None = None):
        approval = session.get("approval_login")
        session.clear()
        session["owner"] = True
        if subject:
            session["owner_subject"] = subject
        session.permanent = True
        target = url_for("web_approval", approval=approval) if approval else url_for("index")
        return redirect(target, code=303)

    @app.post("/login/google")
    def google_sign_in():
        if not google_login or not g.dashboard_origin:
            abort(404)
        enroll = g.google_subject is None
        if enroll and not g.owner:
            abort(403)
        redirect_uri = dashboard_url + url_for("mcp_callback", account="google")
        try:
            target, state = google_login.start(redirect_uri, g.dashboard_origin + url_for("google_callback"),
                                               enroll=enroll)
        except SourceUnavailable as error:
            flash(str(error), "error")
            return redirect(url_for("index" if enroll else "login"), code=303)
        session["google_login_state"] = state
        return render_template("oauth_continue.html", provider="Google", target=target, google_identity=True)

    @app.get("/login/google/callback")
    def google_callback():
        if not google_login or not g.dashboard_origin:
            abort(404)
        state = request.args.get("state", "")
        expected = session.get("google_login_state", "")
        if not expected or not secrets.compare_digest(expected.encode(), state.encode()):
            abort(400)
        session.pop("google_login_state", None)
        try:
            subject = google_login.finish(state, request.args.get("ticket", ""),
                                          g.dashboard_origin + url_for("google_callback"), can_enroll=g.owner)
        except SourceUnavailable as error:
            flash(str(error), "error")
            return redirect(url_for("index" if g.owner else "login"), code=303)
        return sign_in_owner(subject)

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"), code=303)

    @app.get("/")
    @app.get("/connections")
    def index():
        selected = request.args.get("edit")
        if selected is not None and selected not in PROVIDERS:
            abort(404)
        selected_account = request.args.get("account")
        view = request.args.get("tab", "manage" if selected_account or selected else "discover")
        if view not in {"discover", "manage"} or selected_account and selected_account not in CATALOG:
            abort(404)
        rows = [
            (key, provider, connections.status(key)) for key, provider in PROVIDERS.items()
        ]
        connected = mcp.connected() if mcp else None
        access = mcp.snapshot() if mcp else {}
        slack_enabled = mcp.enabled() if mcp else False
        github = mcp.github_overview() if mcp else None
        scope_current = {key: mcp.scope_current(key) for key in SERVICES} if mcp else {}
        cards = []
        for entry in CATALOG.values():
            account = entry.setup_account or entry.key
            ready = account in ACCOUNTS and (entry.key in SERVICES or entry.key in ACCOUNTS)
            authorized = bool(connected is not None and account in connected and scope_current.get(entry.key, True))
            paused = authorized and entry.key in SERVICES and entry.key not in access
            status = ("Connected · paused" if paused else "Connected") if authorized else (
                "Available" if ready else "Setup required"
            )
            if entry.key == "github" and github and not authorized:
                status = github["stage"] or ("App registered" if github["registered"] else status)
            cards.append({**vars(entry), "connected": authorized, "status": status, "unavailable": not ready})
        if mcp:
            for key, remote in mcp.custom_remotes().items():
                cards.append({
                    "key": key, "name": remote["title"], "category": "Custom MCP",
                    "description": remote["description"], "search": remote["name"], "connected": True,
                    "status": "Connected" if key in access else "Connected · paused",
                    "href": url_for("custom_mcp_manage", key=key),
                    "endpoint": remote["url"],
                })
        priorities = {"github": 0, "calendar": 1, "todoist": 2, "notion": 3, "google": 4}
        cards.sort(key=lambda card: (priorities.get(card["key"], 5), not card["connected"]))
        account_info = CATALOG.get(selected_account)
        github_attention = bool(github and not github["login"] and github["stage"] in {
            "Action needed", "Awaiting GitHub authorization",
        })
        return render_template(
            "connections.html", rows=rows, selected=selected, providers=PROVIDERS, accounts=ACCOUNTS,
            services=SERVICES, mcp_enabled=slack_enabled,
            mcp_connected=connected, mcp_access=access, mcp_scope_current=scope_current,
            catalog=cards, view=view, selected_account=selected_account,
            selected_setup_account=(account_info.setup_account or account_info.key) if account_info else None,
            callback_uri=(g.dashboard_origin + url_for("mcp_callback", account="google")) if g.dashboard_origin else "",
            spotify_callback_uri=(g.dashboard_origin + url_for("mcp_callback", account="spotify"))
            if g.dashboard_origin and selected_account == "spotify" else "",
            google_setup=connected is not None and "google" in connected and not g.google_subject and g.dashboard_origin,
            github=github,
            github_attention=github_attention,
            approval=mcp.latest_approval() if mcp and agent and slack_enabled and not selected_account and not selected else None,
            slack_configured=bool(settings.slack_bot_token and settings.slack_app_token and settings.slack_user_id),
            github_origin=(dashboard_alias or dashboard_url) if selected_account == "github" else "",
        )

    def catalog_return(account: str):
        selected = request.form.get("catalog_account")
        card = CATALOG.get(selected)
        if card and (card.setup_account or card.key) == account:
            return selected
        return account

    def manage(account: str):
        return redirect(url_for("index", tab="manage", account=account), code=303)

    @app.post("/agent/github/register")
    def github_register():
        if mcp is None:
            abort(404)
        if mcp.github_app():
            return manage("github")
        origin = dashboard_alias or dashboard_url
        if not origin or g.dashboard_origin != origin:
            flash("Open GitHub setup on the public Connections address.", "error")
            return manage("github")
        organization = request.form.get("organization", "").strip()
        if organization and not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", organization):
            flash("Enter a valid GitHub organization name.", "error")
            return manage("github")
        state = mcp.stash("github:manifest", {"origin": origin}, lifetime=3600)
        mcp.set_github_setup("Awaiting app registration")
        session["github_manifest_state"] = state
        manifest = github_oauth.app_manifest(origin, origin + url_for("github_registered"),
                                            origin + url_for("github_callback"), origin + url_for("github_installed"))
        prefix = f"/organizations/{organization}" if organization else ""
        action = f"{github_oauth.WEB}{prefix}/settings/apps/new?" + urlencode({"state": state})
        g.github_registration_form = True
        return render_template("github_register.html", action=action, manifest=manifest)

    def github_pending(session_key: str, purpose: str):
        if mcp is None:
            abort(404)
        state = request.args.get("state", "")
        saved = session.get(session_key, "")
        if len(state) != 43 or not secrets.compare_digest(state.encode(), saved.encode()):
            LOGGER.warning("GitHub %s callback state did not match this browser", purpose)
            return None
        pending = mcp.pending(purpose, state)
        if not pending or pending["origin"] != g.dashboard_origin:
            LOGGER.warning("GitHub %s callback expired or used a different dashboard origin", purpose)
            return None
        session.pop(session_key, None)
        return mcp.pending(purpose, state, consume=True)

    def github_expired():
        return render_template("github_setup_error.html"), 400

    def github_failure(error: SourceUnavailable):
        mcp.set_github_setup("Action needed", str(error))
        LOGGER.warning("GitHub setup needs attention: %s", error)
        flash(str(error), "error")
        return manage("github")

    @app.get("/agent/github/registered")
    def github_registered():
        pending = github_pending("github_manifest_state", "github:manifest")
        if pending is None:
            return github_expired()
        try:
            app_config = mcp.github_app()
            if not app_config:
                app_config = github_oauth.register_app(request.args.get("code", ""), pending["origin"])
                mcp.save_github_app(app_config)
            return begin_github_install(app_config)
        except SourceUnavailable as error:
            return github_failure(error)

    def begin_github_install(config: dict):
        if config["origin"] != g.dashboard_origin:
            flash("Open GitHub setup on the registered Connections address.", "error")
            return manage("github")
        state = mcp.stash("github:install", {"origin": g.dashboard_origin, "app_id": config["id"]}, lifetime=3600)
        mcp.set_github_setup("Awaiting GitHub installation")
        session["github_install_state"] = state
        target = f'{github_oauth.WEB}/apps/{config["slug"]}/installations/new?' + urlencode({"state": state})
        return render_template("github_install.html", target=target)

    @app.post("/agent/github/install")
    def github_install():
        if mcp is None:
            abort(404)
        config = mcp.github_app()
        if not config:
            return manage("github")
        return begin_github_install(config)

    @app.get("/agent/github/installed")
    def github_installed():
        if not mcp:
            abort(404)
        if not request.args.get("state"):
            # GitHub can return without state when the app is managed directly on GitHub.
            # Offer a fresh owner-initiated OAuth flow; never trust the installation ID.
            return redirect(url_for("index", tab="manage", account="github", github_finish=1), code=303)
        pending = github_pending("github_install_state", "github:install")
        if pending is None:
            return github_expired()
        config = mcp.github_app()
        if not config or config["id"] != pending["app_id"]:
            abort(400)
        if request.args.get("setup_action") == "request":
            return github_failure(SourceUnavailable(
                "GitHub requires an organization owner to approve the installation. Sign in after approval."
            ))
        # Installation redirect fields are untrusted. OAuth validates the actual repositories through GitHub REST.
        return begin_github_sign_in(config)

    @app.post("/agent/github/sign-in")
    def github_sign_in():
        if not mcp:
            abort(404)
        app_config = mcp.github_app()
        if not app_config or app_config["origin"] != g.dashboard_origin:
            flash("Open GitHub sign-in on the registered Connections address.", "error")
            return manage("github")
        return begin_github_sign_in(app_config)

    def begin_github_sign_in(config: dict):
        redirect_uri = g.dashboard_origin + url_for("github_callback")
        # Bind the redirect to this browser and keep the verifier in encrypted server-side storage.
        verifier = secrets.token_urlsafe(48)
        state = mcp.stash("github:oauth", {"origin": g.dashboard_origin, "app_id": config["id"],
                                            "verifier": verifier, "redirect_uri": redirect_uri})
        try:
            target = github_oauth.authorize(config, redirect_uri, state, verifier)
        except SourceUnavailable as error:
            mcp.pending("github:oauth", state, consume=True)
            return github_failure(error)
        session["github_oauth_state"] = state
        mcp.set_github_setup("Awaiting GitHub authorization")
        return render_template("oauth_continue.html", provider="GitHub", target=target)

    @app.get("/agent/github/oauth/callback")
    def github_callback():
        pending = github_pending("github_oauth_state", "github:oauth")
        if pending is None:
            return github_expired()
        try:
            config = mcp.github_app()
            code = request.args.get("code", "")
            if request.args.get("error") or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", code):
                raise SourceUnavailable("GitHub sign-in ended or expired. Start again from Connections.")
            if not config or config["id"] != pending["app_id"]:
                raise SourceUnavailable("The GitHub App changed. Sign in again.")
            mcp.set_github_setup("Verifying repository access")
            mcp.finish_github(config, code, pending["verifier"], pending["redirect_uri"])
            mcp.set_github_setup("Connected")
            flash("GitHub connected. Review repository access and enable GitHub for Slack.", "success")
        except SourceUnavailable as error:
            return github_failure(error)
        return manage("github")

    @app.post("/agent/github/repositories")
    def github_repositories():
        if mcp is None:
            abort(404)
        try:
            mcp.refresh_github_repositories()
            flash("Repository access updated from GitHub.", "success")
        except SourceUnavailable as error:
            flash(str(error), "error")
        return manage("github")

    @app.get("/connections/custom")
    def custom_mcp():
        if mcp is None:
            abort(404)
        query = request.args.get("q", "").strip()
        entries, next_cursor = [], ""
        searched = False
        if query:
            try:
                entries, next_cursor = mcp_registry.search(query, request.args.get("cursor", ""))
                searched = True
            except SourceUnavailable as error:
                flash(str(error), "error")
        return render_template("custom_mcp.html", view="search", query=query, entries=entries,
                               next_cursor=next_cursor, searched=searched)

    @app.get("/connections/custom/setup")
    def custom_mcp_setup():
        if mcp is None:
            abort(404)
        try:
            remote = mcp_registry.select(request.args.get("server", ""), request.args.get("remote", -1, type=int))
        except SourceUnavailable as error:
            flash(str(error), "error")
            return redirect(url_for("custom_mcp"), code=303)
        callback = g.dashboard_origin + url_for("custom_mcp_callback") if g.dashboard_origin else ""
        return render_template("custom_mcp.html", view="setup", remote=remote, callback=callback,
                               selection=mcp.stash("custom-mcp:selection", remote))

    @app.post("/connections/custom/connect")
    def custom_mcp_connect():
        if mcp is None:
            abort(404)
        remote = mcp.pending("custom-mcp:selection", request.form.get("selection", ""))
        if not remote:
            flash("The server selection expired. Search for it again.", "error")
            return redirect(url_for("custom_mcp"), code=303)
        try:
            method = request.form.get("method")
            if method == "api_key":
                token = mcp_registry.validate_token(request.form.get("api_key", "").strip())
                mcp.connect_custom(remote, {"access_token": token, "expires": None})
                flash("MCP server connected. Enable it to start using its tools in Slack.", "success")
                return redirect(url_for("custom_mcp_manage", key=remote["key"]), code=303)
            if method != "oauth":
                abort(400)
            if not g.dashboard_origin:
                raise SourceUnavailable("OAuth needs the dashboard’s public URL.")
            state = secrets.token_urlsafe(32)
            callback = g.dashboard_origin + url_for("custom_mcp_callback")
            target, oauth = mcp_registry_oauth.start(
                remote, callback, state, request.form.get("client_id", "").strip(),
                request.form.get("client_secret", "").strip(),
            )
            session["custom_mcp_oauth"] = {"state": state, "key": mcp.stash("custom-mcp:oauth", {
                "remote": remote, "oauth": oauth,
            })}
            return render_template("oauth_continue.html", provider=remote["title"], target=target)
        except SourceUnavailable as error:
            flash(str(error), "error")
            return redirect(url_for("custom_mcp_setup", server=remote["name"], remote=remote["index"]), code=303)

    @app.get("/connections/custom/oauth/callback")
    def custom_mcp_callback():
        if mcp is None:
            abort(404)
        browser = session.get("custom_mcp_oauth")
        received_state = request.args.get("state", "")
        if not browser or not secrets.compare_digest(received_state.encode(), browser["state"].encode()):
            abort(400)
        session.pop("custom_mcp_oauth")
        pending = mcp.pending("custom-mcp:oauth", browser["key"], consume=True)
        if not pending or pending["oauth"]["callback"] != g.dashboard_origin + url_for("custom_mcp_callback"):
            abort(400)
        remote = pending["remote"]
        try:
            code = request.args.get("code", "")
            issuer = request.args.get("iss")
            expected_issuer = pending["oauth"].get("provider", {}).get("issuer")
            if request.args.get("error") or not code or len(code) > 8192 or (issuer and issuer != expected_issuer):
                raise SourceUnavailable("OAuth authorization was declined or expired.")
            mcp.connect_custom(remote, mcp_registry_oauth.exchange(pending["oauth"], code=code))
        except SourceUnavailable as error:
            flash(str(error), "error")
            return redirect(url_for("custom_mcp_setup", server=remote["name"], remote=remote["index"]), code=303)
        flash("MCP server connected. Enable it to start using its tools in Slack.", "success")
        return redirect(url_for("custom_mcp_manage", key=remote["key"]), code=303)

    @app.get("/connections/custom/manage/<key>")
    def custom_mcp_manage(key):
        remote = mcp.custom_remote(key) if mcp else None
        if not remote:
            abort(404)
        return render_template("custom_mcp.html", view="manage", remote=remote, enabled=key in mcp.snapshot())

    @app.post("/connections/custom/manage/<key>/<action>")
    def custom_mcp_access(key, action):
        if not mcp or not mcp.custom_remote(key) or action not in {"allow", "pause", "disconnect"}:
            abort(404)
        if action == "disconnect":
            mcp.disconnect(key)
            flash("Custom MCP server disconnected.", "success")
            return redirect(url_for("index", tab="manage"), code=303)
        try:
            mcp.set_access(key, action == "allow")
        except SourceUnavailable as error:
            flash(str(error), "error")
        return redirect(url_for("custom_mcp_manage", key=key), code=303)

    @app.route('/memory', methods=['GET', 'POST'])
    def personal_memory():
        if mcp is None:
            abort(404)
        if request.method == 'POST':
            try:
                mcp.memory.set_preference(request.form.get('name', ''),
                    '' if request.form.get('action') == 'forget' else request.form.get('value', ''))
                flash('Saved preferences updated.', 'success')
            except SourceUnavailable as error:
                flash(str(error), 'error')
            return redirect(url_for('personal_memory'), code=303)
        return render_template('memory.html', preferences=mcp.memory.preferences())

    @app.get('/managed-runs')
    def managed_runs():
        if mcp is None:
            abort(404)
        names = {routine.id: routine.name for routine in mcp.routines.list()}
        names['morning_brief'] = MORNING_BRIEF.name
        return render_template('managed_runs.html', history=[
            ('Slack conversation' if scope.startswith('dm:') else names.get(scope[8:], 'Saved routine'), current, updated)
            for scope, current, updated in mcp.managed.history()
        ])

    @app.get("/usage")
    def usage_dashboard():
        view = request.args.get("view", "activity")
        days = request.args.get("days", 30, type=int)
        page = request.args.get("page", 1, type=int)
        if view not in {"activity", "costs"} or days not in PERIODS or page < 1:
            abort(400)
        report = usage_report(connections.state, settings.timezone, datetime.now(UTC), days, page,
                              activity=view == "activity")
        return render_template(
            "usage.html", view=view, report=report, periods=PERIODS, timezone=settings.timezone.key,
            provider_names={**{key: service.name for key, service in SERVICES.items()},
                            **{key: remote["title"] for key, remote in (mcp.custom_remotes().items() if mcp else ())}},
        )

    @app.get("/automations")
    @app.get("/automations/<routine>")
    def automations(routine: str | None = None):
        custom = mcp.routines.list() if mcp else []
        selected = next((item for item in custom if item.id == routine), None)
        if routine and routine not in SAVED_ROUTINES and selected is None:
            abort(404)
        saved = SAVED_ROUTINES["morning_brief"]
        state = connections.state
        history = [
            {"kind": "Scheduled" if kind == "brief" else "Run now", "date": local_time(timestamp),
             "status": {"sent": "Delivered", "failed": "Failed", "unknown": "Unconfirmed",
                        "in_flight": "In progress"}.get(status, status)}
            for kind, status, timestamp, _slack_ts in state.automation_history()
        ]
        delivered, _attempts = state.automation_usage()
        paused = state.brief_paused()
        weekdays = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
        if settings.brief_days == frozenset(range(7)):
            frequency = "Every day"
        elif settings.brief_days == frozenset(range(5)):
            frequency = "Every weekday"
        else:
            frequency = ", ".join(weekdays[day] for day in sorted(settings.brief_days))
        clock = settings.brief_time.strftime("%-I:%M %p").replace("AM", "a.m.").replace("PM", "p.m.")
        zone = settings.timezone.key
        zone_label = "IST" if zone in {"Asia/Kolkata", "Asia/Calcutta"} else zone
        automation = {
            "id": "morning_brief", "name": saved.name, "description": saved.description,
            "schedule": f"{frequency} at {clock} {zone_label}", "timezone": zone,
            "destination": "Your Slack DM", "owner": "You", "status": "Paused" if paused else "Active",
            "paused": paused, "usage": delivered, "last_run": history[0]["date"] if history else "Never",
        }
        automations = [automation]
        for item in custom:
            runs = mcp.routines.history(item.id)
            entry = {
                "id": item.id, "name": item.name, "description": "Agent routine",
                "schedule": item.schedule(), "destination": item.target(), "owner": "You",
                "status": "Paused" if item.paused else "Active", "paused": item.paused,
                "usage": sum(status == "sent" for _, status, _ in runs),
                "last_run": local_time(runs[0][2]) if runs else "Never",
            }
            automations.append(entry)
            if item.id == routine:
                automation = entry
                history = [{"kind": "Private preview" if key.startswith("preview:") else
                            "Timed link post" if key.startswith("delivery:") else "Scheduled",
                            "date": local_time(stamp), "status": status} for key, status, stamp in runs]
        return render_template("automations.html", automation=automation, automations=automations, history=history,
                               selected_routine=bool(routine), definition=selected, can_create=mcp is not None,
                               run_id=secrets.token_urlsafe(18))

    @app.route("/automations/edit", defaults={"routine": ""}, methods=["GET", "POST"])
    @app.route("/automations/edit/<routine>", methods=["GET", "POST"])
    def edit_routine(routine):
        if not mcp:
            abort(404)
        current = mcp.routines.get(routine) if routine else None
        if routine and not current:
            abort(404)
        if request.method == "POST":
            try:
                if current and request.form.get("revision") != current.revision:
                    raise SourceUnavailable("This routine changed. Review its current settings before saving.")
                delivery = None
                if (at := request.form.get('delivery_time')) is not None:
                    previous = current.delivery if current and current.delivery else {}
                    weekly = request.form.get('delivery_weekly_url', '').strip()
                    weekly_links = dict(previous.get('weekly_links', {}))
                    if weekly_links:
                        weekly_links.pop(min(weekly_links))
                    if weekly:
                        weekly_links[request.form.get('delivery_weekly_day', '2')] = weekly
                    delivery = {'at': at, 'url': request.form.get('delivery_url', '').strip(),
                                'weekly_links': weekly_links,
                                'sections': previous.get('sections', {})} if at else {}
                definition = AgentRoutine.draft(
                    name=request.form.get("name", ""), instructions=request.form.get("instructions", ""),
                    days=[int(day) for day in request.form.getlist("days") if day in "0123456" and len(day) == 1],
                    start=request.form.get("start", ""), deadline=request.form.get("deadline", ""),
                    timezone=request.form.get("timezone", ""), destination=request.form.get("destination", ""),
                    current=current, delivery=delivery,
                )
                definition = replace(definition, connections=tuple(sorted(mcp.snapshot())))
                mcp.routines.save(definition, current.revision if current else None)
            except SourceUnavailable as error:
                flash(str(error), "error")
            else:
                flash("Routine saved.", "success")
                return redirect(url_for("automations", routine=definition.id), code=303)
        return render_template("routine_form.html", routine=current, timezone=settings.timezone.key)

    @app.post("/automations/<routine>/<action>")
    def automation_action(routine: str, action: str):
        if action not in {"run", "pause", "resume"}:
            abort(404)
        if routine not in SAVED_ROUTINES:
            custom = mcp.routines.get(routine) if mcp else None
            if not custom:
                abort(404)
            if action == "run":
                run_id = request.form.get("run_id", "")
                if not re.fullmatch(r"[A-Za-z0-9_-]{24}", run_id):
                    abort(400)
                if agent and mcp.enabled() and (enqueue_routine(agent, routine, run_id)
                        if settings.openai_agent_runtime == 'managed' else mcp.routines.enqueue(custom, run_id)):
                    flash("A private preview was queued for your Slack DM.", "success")
                else:
                    flash("Could not queue a new preview. Check that the Slack agent is enabled.", "error")
            else:
                mcp.routines.pause(routine, action == "pause")
                flash("Routine paused." if action == "pause" else "Routine resumed.", "success")
            return redirect(url_for("automations", routine=routine), code=303)
        state = connections.state
        if action == "run":
            run_id = request.form.get("run_id", "")
            if not re.fullmatch(r"[A-Za-z0-9_-]{24}", run_id):
                abort(400)
            if settings.openai_agent_runtime == 'managed':
                if agent and mcp and enqueue_routine(agent, routine, run_id):
                    flash('Morning brief queued for your Slack DM.', 'success')
                else:
                    flash('This run could not be queued. Check the Slack agent and run history.', 'error')
                return redirect(url_for('automations', routine=routine), code=303)
            try:
                settings.require_slack()
                result = run_manual_brief(_slack_client(settings), settings, state, connections, run_id)
            except ConfigError:
                flash("Slack delivery is unavailable on this deployment.", "error")
            else:
                message, category = {
                    "sent": ("Morning brief sent to your Slack DM.", "success"),
                    "failed": ("The Morning brief could not be sent.", "error"),
                    "unknown": ("Slack did not confirm delivery. Check your DM before running again.", "error"),
                    "already_requested": ("This run was already requested.", "success"),
                }[result]
                flash(message, category)
        else:
            paused = action == "pause"
            state.set_brief_paused(paused)
            flash("Morning brief schedule paused." if paused else "Morning brief schedule resumed.", "success")
        return redirect(url_for("automations", routine=routine), code=303)

    @app.post("/agent/<action>")
    def agent_access(action):
        if mcp is None or action not in {"enable", "pause"}:
            abort(404)
        if action == "enable" and request.form.get("consent") != "yes":
            abort(400)
        mcp.set_enabled(action == "enable")
        flash("Slack agent enabled." if action == "enable" else "Slack agent paused.", "success")
        return redirect(url_for("index", tab="manage", _anchor="agent"), code=303)

    @app.post("/agent/services/<service>/<action>")
    def mcp_access(service, action):
        if mcp is None or service not in SERVICES or action not in {"allow", "pause"}:
            abort(404)
        try:
            mcp.set_access(service, action == "allow")
        except SourceUnavailable as error:
            flash(str(error), "error")
        if request.form.get("return_to") == "connections":
            return redirect(url_for("index"), code=303)
        selected = catalog_return(SERVICES[service].account)
        return manage(service if selected == SERVICES[service].account and service in CATALOG else selected)

    @app.post("/agent/accounts/<account>/<action>")
    def mcp_update(account, action):
        if mcp is None or account not in ACCOUNTS or action not in {"connect", "disconnect"}:
            abort(404)
        selected_account = catalog_return(account)
        try:
            if action == "disconnect":
                mcp.disconnect(account)
                session.pop("mcp_oauth_" + account, None)
                if account == "github":
                    session.pop("github_oauth_state", None)
                    session.pop("github_install_state", None)
                    mcp.set_github_setup("")
                flash(f"{ACCOUNTS[account].name} disconnected from the agent.", "success")
            elif account == "github":
                raise SourceUnavailable("Use Sign in with GitHub on the Connections page.")
            elif account == "googlephotos":
                if not g.dashboard_origin:
                    raise SourceUnavailable("Configure the public dashboard URL before connecting an account.")
                nonce = secrets.token_urlsafe(32)
                callback = g.dashboard_origin + url_for("google_photos_callback", state=nonce)
                target, pending = start_google_photos(request.form.get("api_token", "").strip(), callback)
                session["google_photos"] = {"state": nonce, "key": mcp.stash("composio:photos", pending)}
                return render_template("oauth_continue.html", provider="Composio", target=target)
            elif ACCOUNTS[account].api_token_url:
                mcp.connect_api_token(account, request.form.get("api_token", "").strip())
                flash(f"{ACCOUNTS[account].name} connected. Enable it to use it in Slack.", "success")
            else:
                if not g.dashboard_origin:
                    raise SourceUnavailable("Configure the public dashboard URL before connecting an account.")
                callback = g.dashboard_origin + url_for("mcp_callback", account=account)
                target, nonce = mcp.start(account, callback, request.form.get("client_id", "").strip(),
                                          request.form.get("client_secret", "").strip(),
                                          service=request.form.get("service", ""))
                session["mcp_oauth_" + account] = nonce
                session["mcp_return_" + account] = selected_account
                # Keep the form submission local. Some browsers apply form-action
                # to redirects, which blocks the provider's authorization page.
                return render_template("oauth_continue.html", provider=ACCOUNTS[account].name, target=target)
        except SourceUnavailable as error:
            flash(str(error), "error")
        return manage(selected_account)

    @app.get("/agent/composio/googlephotos/callback")
    def google_photos_callback():
        if mcp is None:
            abort(404)
        browser = session.get("google_photos", {})
        nonce = request.args.get("state", "")
        if not browser or not secrets.compare_digest(nonce.encode(), browser["state"].encode()):
            abort(400)
        session.pop("google_photos", None)
        pending = mcp.pending("composio:photos", browser["key"], consume=True)
        if not pending:
            flash("This Google Photos sign-in expired. Start again.", "error")
            return manage("googlephotos")
        try:
            credential = finish_google_photos(pending, request.args.get("session_uri"))
            mcp.save_composio_photos(credential)
            flash("Google Photos connected. Enable it to use it in Slack.", "success")
        except SourceUnavailable as error:
            flash(str(error), "error")
        return manage("googlephotos")

    @app.post("/agent/accounts/spotify/import")
    def spotify_import():
        if mcp is None:
            abort(404)
        credential_file = request.files.get("spotify_token")
        try:
            if not credential_file or not credential_file.filename:
                raise SourceUnavailable("Choose your Spotify token JSON file.")
            mcp.import_spotify(credential_file.stream.read(MAX_CREDENTIAL_BYTES + 1))
            flash("Spotify connected. Enable it to use it in Slack.", "success")
        except SourceUnavailable as error:
            flash(str(error), "error")
        return manage("spotify")

    @app.get("/agent/oauth/<account>/callback")
    def mcp_callback(account):
        if mcp is None or account == "github" or account not in ACCOUNTS or ACCOUNTS[account].api_token_url:
            abort(404)
        nonce = request.args.get("state", "")
        if account == "google" and google_login and g.dashboard_origin == dashboard_url and len(nonce) == 43:
            target = google_login.relay(nonce, request.args.get("code", ""))
            if target:
                return redirect(target, code=303)
        if not g.owner:
            return redirect(url_for("login"))
        saved = session.get("mcp_oauth_" + account)
        if not saved or not secrets.compare_digest(nonce.encode(), saved.encode()):
            abort(400)
        session.pop("mcp_oauth_" + account, None)
        selected_account = session.pop("mcp_return_" + account, account)
        try:
            mcp.finish(account, nonce, request.args.get("code", ""))
            flash(f"{ACCOUNTS[account].name} connected. Choose the apps to enable in Slack.", "success")
        except SourceUnavailable as error:
            flash(str(error), "error")
        return manage(selected_account)

    @app.route("/agent/approvals/<approval>", methods=["GET", "POST"])
    def web_approval(approval):
        if mcp is None or agent is None:
            abort(404)
        if request.method == "GET":
            record = mcp.pending("approval", approval)
            if not record or not mcp.enabled():
                return render_template("approval.html", result="This approval expired or was already used."), 410
            return render_template("approval.html", record=record)

        decision = request.form.get("decision")
        if decision not in {"approve", "decline"}:
            abort(400)
        try:
            channel, thread, reply = agent.decide(approval, approved=decision == "approve")
        except SourceUnavailable as error:
            return render_template("approval.html", result=str(error)), 410
        try:
            post_agent_reply(_slack_client(settings), channel, thread, reply, agent=agent)
        except Exception as error:
            LOGGER.warning("Web approval result could not be posted to Slack (%s)", type(error).__name__)
        return render_template("approval.html", result=reply.text, next_review=reply.review_url)

    @app.post("/connections/<provider>/<action>")
    def update(provider, action):
        if provider not in PROVIDERS:
            abort(404)
        name = PROVIDERS[provider].name
        try:
            if action == "connect":
                if provider == "calendar":
                    upload = request.files.get("credential")
                    if upload is None or not upload.filename:
                        raise SourceUnavailable("Choose the authorized Google token JSON file.")
                    try:
                        value = upload.read().decode("utf-8")
                    except UnicodeDecodeError:
                        raise SourceUnavailable("Choose the authorized Google token JSON file.") from None
                else:
                    value = request.form.get("credential", "")
                connections.save(provider, value, settings)
                flash(f"{name} connected.", "success")
            elif action == "test":
                connections.test(provider, settings)
                flash(f"{name} passed its connection check.", "success")
            elif action in {"allow", "pause"}:
                connections.set_slack(provider, action == "allow")
                flash(f"Slack access to {name} {'enabled' if action == 'allow' else 'paused'}.", "success")
            elif action == "disconnect":
                connections.disconnect(provider)
                flash(f"{name} disconnected.", "success")
            else:
                abort(404)
        except SourceUnavailable as error:
            flash(str(error), "error")
            if action == "connect":
                return redirect(url_for("index", edit=provider), code=303)
        return redirect(url_for("index"), code=303)

    return app


def serve_dashboard(settings: Settings, host: str, port: int, *, with_slack: bool = True) -> None:
    password = os.getenv("DASHBOARD_PASSWORD", "")
    encryption_key = os.getenv("CONNECTIONS_KEY", "")
    if len(encryption_key) < 32:
        raise ConfigError("Set CONNECTIONS_KEY to a strong random value.")

    dashboard_url = (os.getenv("DASHBOARD_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
    dashboard_alias = os.getenv("DASHBOARD_CUSTOM_URL", "").rstrip("/")
    secure = bool(os.getenv("RENDER")) or dashboard_url.startswith("https://")
    for name, origin in (("DASHBOARD_URL", dashboard_url), ("DASHBOARD_CUSTOM_URL", dashboard_alias)):
        if origin:
            url = urlsplit(origin)
            if (url.scheme != "https" or not url.hostname or url.username is not None or url.path
                    or url.query or url.fragment or any(char.isspace() for char in origin)):
                raise ConfigError(f"{name} must be a public HTTPS origin.")

    state = State(settings.state_db)
    connections = ConnectionStore(state, encryption_key)
    mcp = MCPConnections(connections)
    if (len(password) < 24 or password == encryption_key) and not GoogleLogin(mcp).subject():
        raise ConfigError("Set DASHBOARD_PASSWORD to a separate strong random value for initial sign-in.")
    connections.seed(settings, os.getenv("GOOGLE_CALENDAR_TOKEN_JSON", ""))
    dashboard_links = dashboard_alias or dashboard_url
    agent = SlackAgent(settings, mcp, dashboard_links, brief_connections=connections)
    app = create_dashboard(settings, connections, password, secure=secure, mcp=mcp, dashboard_url=dashboard_url,
                           agent=agent if with_slack else None, dashboard_alias=dashboard_alias)
    stop = Event()

    if with_slack:
        settings.require_slack()

        def supervise():
            while not stop.is_set():
                try:
                    run_bot(settings, state, connections, dashboard_links, stop, agent)
                except Exception as error:
                    LOGGER.warning("Slack listener restart (%s)", type(error).__name__)
                if not stop.is_set():
                    stop.wait(15)

        Thread(target=supervise, name="slack", daemon=True).start()

    def terminate(_signal, _frame):
        stop.set()
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    try:
        serve(app, host=host, port=port, threads=4, max_request_body_size=32 * 1024)
    finally:
        stop.set()
