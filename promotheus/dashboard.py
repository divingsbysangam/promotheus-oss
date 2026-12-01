from datetime import UTC, datetime, timedelta
import logging
import os
import re
import secrets
import signal
from threading import Event, Thread
from urllib.parse import urlsplit

from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for
from waitress import serve

from .agent import SlackAgent
from .bot import _slack_client, post_agent_reply, run_bot, run_manual_brief
from .catalog import CATALOG
from .composio_photos import finish_google_photos, start_google_photos
from .config import ConfigError, Settings
from .connections import PROVIDERS, ConnectionStore
from .google_login import GoogleLogin
from .mcp_connections import ACCOUNTS, SERVICES, MCPConnections
from .routines import SAVED_ROUTINES
from .sources import SourceUnavailable
from .state import State


LOGGER = logging.getLogger(__name__)


def create_dashboard(
    settings: Settings, connections: ConnectionStore, password: str, *, secure: bool = True,
    mcp: MCPConnections | None = None, dashboard_url: str = "", agent: SlackAgent | None = None,
    dashboard_alias: str = "",
) -> Flask:
    app = Flask(__name__)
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
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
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
        return {"csrf": session["csrf"], "slack_workspace_url": settings.slack_workspace_url}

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
            cards.append({**vars(entry), "connected": authorized, "status": status, "unavailable": not ready})
        account_info = CATALOG.get(selected_account)
        return render_template(
            "connections.html", rows=rows, selected=selected, providers=PROVIDERS, accounts=ACCOUNTS,
            services=SERVICES, mcp_enabled=mcp.enabled() if mcp else False,
            mcp_connected=connected, mcp_access=access, mcp_scope_current=scope_current,
            catalog=cards, view=view, selected_account=selected_account,
            selected_setup_account=(account_info.setup_account or account_info.key) if account_info else None,
            callback_uri=(g.dashboard_origin + url_for("mcp_callback", account="google")) if g.dashboard_origin else "",
            google_setup=connected is not None and "google" in connected and not g.google_subject and g.dashboard_origin,
        )

    def catalog_return(account: str):
        selected = request.form.get("catalog_account")
        card = CATALOG.get(selected)
        if card and (card.setup_account or card.key) == account:
            return selected
        return account

    def manage(account: str):
        return redirect(url_for("index", tab="manage", account=account), code=303)

    @app.get("/automations")
    @app.get("/automations/<routine>")
    def automations(routine: str | None = None):
        if routine and routine not in SAVED_ROUTINES:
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
        zone_label = datetime.now(settings.timezone).tzname() or zone
        automation = {
            "id": "morning_brief", "name": saved.name, "description": saved.description,
            "schedule": f"{frequency} at {clock} {zone_label}", "timezone": zone,
            "destination": "Your Slack DM", "owner": "You", "status": "Paused" if paused else "Active",
            "paused": paused, "usage": delivered, "last_run": history[0]["date"] if history else "Never",
        }
        return render_template("automations.html", automation=automation, history=history,
                               selected_routine=bool(routine), run_id=secrets.token_urlsafe(18))

    @app.post("/automations/<routine>/<action>")
    def automation_action(routine: str, action: str):
        if routine not in SAVED_ROUTINES or action not in {"run", "pause", "resume"}:
            abort(404)
        state = connections.state
        if action == "run":
            run_id = request.form.get("run_id", "")
            if not re.fullmatch(r"[A-Za-z0-9_-]{24}", run_id):
                abort(400)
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
                flash(f"{ACCOUNTS[account].name} disconnected from the agent.", "success")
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

    @app.get("/agent/oauth/<account>/callback")
    def mcp_callback(account):
        if mcp is None or account not in ACCOUNTS or ACCOUNTS[account].api_token_url:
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
            post_agent_reply(_slack_client(settings), channel, thread, reply)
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
