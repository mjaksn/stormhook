"""The UI's pages.

Every page but the first-time setup and the login needs a session, except in the Home
Assistant app, where Home Assistant has signed people in already. Every form that
changes anything carries a CSRF token, checked against its cookie, and is refused if
the browser says it came from another site. The pages read the configuration from
disk on each request, so what they show is what is saved.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from collections.abc import Mapping
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request as StarletteRequest
from starlette.types import Message

from stormhook import __version__, config, mqtt
from stormhook.config import Settings, Target
from stormhook.history import History
from stormhook.home_assistant import SHOWN_UNDER, BrokerUnknownError
from stormhook.ui import UiContext, auth, events, forms
from stormhook.ui.latest import latest_line, local_time

log = logging.getLogger("stormhook.ui")

router = APIRouter(include_in_schema=False)
# The setup page, the login and the password page: everywhere but in the Home Assistant app.
password_router = APIRouter(include_in_schema=False)
# What there is only in that app.
app_router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

# How long after a save's answer the server stops to start again.
RESTART_DELAY_SECONDS = 1.0
# The largest form any page posts is a few kilobytes. Anything bigger is refused before
# it is read, as the callback endpoint does, since the login and setup forms take
# posts from anyone who can reach the port.
FORM_LIMIT = 64 * 1024
FORM_FIELDS = 200

# Referrer-Policy is same-origin, not no-referrer: under no-referrer a browser posts
# every form with Origin: null, even to the page's own site, and _same_origin refuses
# that. same-origin still keeps the UI's addresses from every other site.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}
# Home Assistant shows the pages in a frame of its own, at the same address.
FRAMED_HEADERS = SECURITY_HEADERS | {
    "Content-Security-Policy": SECURITY_HEADERS["Content-Security-Policy"].replace(
        "frame-ancestors 'none'", "frame-ancestors 'self'"
    ),
    "X-Frame-Options": "SAMEORIGIN",
}


def _ui(request: Request) -> UiContext:
    ui: UiContext = request.app.state.ui
    return ui


def _who(request: Request) -> str:
    """Name the address a try came from: an IPv6 host by its /64, which it may fill."""
    host = request.client.host if request.client else "unknown"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is None:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return host


async def _password_matches(ui: UiContext, password: str, stored: str) -> bool:
    # scrypt takes a tenth of a second and 16 MiB; off the event loop, so polling goes
    # on, and two at a time, so a burst of tries cannot fill the Pi's memory.
    async with ui.checking:
        return await asyncio.to_thread(auth.check_password, password, stored)


async def _load(request: Request) -> Settings:
    """Read both files on a thread, so a slow disk holds up no poll or delivery.

    Two at a time at most: the threads are shared with the pollers' saves and their
    name lookups, and slow reads for a burst of pages must not take them all.
    """
    ui = _ui(request)
    try:
        async with ui.loading:
            return await asyncio.to_thread(config.load, ui.data_dir)
    except config.ConfigError as e:
        # The message names the file and the setting, never a value.
        raise HTTPException(500, f"The configuration cannot be read: {e}") from None


def _password_hash(settings: Settings) -> str | None:
    login = settings.secrets.ui
    return None if login is None else login.password_hash.get_secret_value()


def _signed_in(request: Request, settings: Settings) -> bool:
    if _ui(request).home_assistant is not None:
        # Home Assistant did that, and nobody but an administrator of it gets this far.
        return True
    stored = _password_hash(settings)
    value = request.cookies.get(auth.SESSION_COOKIE)
    return (
        stored is not None
        and value is not None
        and auth.check_session(_ui(request).key, stored, value)
    )


def _secure(request: Request) -> bool:
    # Never so in the Home Assistant app, whose proxy asks over http. Home Assistant is
    # often opened at one name both ways, and over http a browser would neither send a
    # Secure cookie nor let it be replaced, so no form could be saved there.
    return request.url.scheme == "https"


def _headers(request: Request) -> dict[str, str]:
    return SECURITY_HEADERS if _ui(request).home_assistant is None else FRAMED_HEADERS


def _root(request: Request) -> str:
    """Return the path the UI is served under, which starts every address on a page.

    It is empty but in the Home Assistant app. ASGI's own ``root_path`` does not tell: for
    a file under /static it is that of the static files.
    """
    root: str = request.scope.get(SHOWN_UNDER, "")
    return root


def _csrf_cookie(request: Request) -> str:
    return auth.CSRF_COOKIE if _ui(request).home_assistant is None else auth.APP_CSRF_COOKIE


def _page(
    request: Request,
    name: str,
    context: Mapping[str, Any] | None = None,
    *,
    status: int = 200,
) -> HTMLResponse:
    """Render a page, with a CSRF token for its forms and the UI's security headers."""
    csrf = request.cookies.get(_csrf_cookie(request)) or auth.new_csrf_token()
    response = templates.TemplateResponse(
        request,
        name,
        {
            "csrf": csrf,
            "version": __version__,
            "root": _root(request),
            "in_app": _ui(request).home_assistant is not None,
            **(context or {}),
        },
        status_code=status,
    )
    response.set_cookie(
        _csrf_cookie(request),
        csrf,
        path=_root(request) or "/",
        httponly=True,
        samesite="strict",
        secure=_secure(request),
    )
    response.headers.update(_headers(request))
    return response


def _redirect(request: Request, to: str) -> RedirectResponse:
    response = RedirectResponse(_root(request) + to, status_code=303)
    response.headers.update(_headers(request))
    return response


def _gate(request: Request, settings: Settings) -> RedirectResponse | None:
    """Send someone not signed in to the setup page or the login, or let them through."""
    if _signed_in(request, settings):
        return None
    return _redirect(request, "/setup" if _password_hash(settings) is None else "/login")


def _same_origin(request: Request) -> bool:
    site = request.headers.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        return False
    origin = request.headers.get("origin")
    if origin is None:
        return True
    hosts = [request.headers.get("host")]
    if _ui(request).home_assistant is not None:
        # Home Assistant puts no-referrer on every page it passes on, whatever the page
        # says itself, so a browser there posts each form with Origin: null. Then the
        # form's token is what tells, as where the browser itself vouches for the form.
        if origin == "null" or site == "same-origin":
            return True
        # The name a proxy in front of Home Assistant was asked by. No form can set it.
        hosts.append(request.headers.get("x-forwarded-host"))
    try:
        return urlsplit(origin).netloc in hosts
    except ValueError:
        return False


def _bounded(request: Request) -> StarletteRequest:
    """Return ``request`` reading at most :data:`FORM_LIMIT` bytes of its body.

    A declared length over it is refused at once, and a body that turns out longer than
    it is refused as it arrives, before it is all held in memory.
    """
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > FORM_LIMIT:
        raise HTTPException(413, "This form is too big.")
    received = 0

    async def receive() -> Message:
        nonlocal received
        message = await request.receive()
        if message["type"] == "http.request":
            received += len(message.get("body", b""))
            if received > FORM_LIMIT:
                raise HTTPException(413, "This form is too big.")
        return message

    return StarletteRequest(request.scope, receive)


async def _form(request: Request) -> dict[str, Any]:
    """Read a posted form, refusing one without its CSRF token or from another site."""
    if not _same_origin(request):
        raise HTTPException(403, "This form came from another site.")
    form = await _bounded(request).form(max_files=0, max_fields=FORM_FIELDS)
    data: dict[str, Any] = {k: v for k, v in form.multi_items() if isinstance(v, str)}
    # The one field with several values: a line for each ticked box, then the text box.
    if picked := [v for v in form.getlist("events") if isinstance(v, str)]:
        data["events"] = "\n".join(picked)
    if not auth.csrf_matches(request.cookies.get(_csrf_cookie(request)), data.get("csrf")):
        raise HTTPException(403, "This form has expired. Go back, reload the page and try again.")
    return data


def _signed_in_or_403(request: Request, settings: Settings) -> None:
    if not _signed_in(request, settings):
        raise HTTPException(403, "Sign in first.")


async def _save(request: Request, settings: Settings, *, restart: bool = True) -> HTMLResponse:
    """Write both files, then ask for a restart so polling uses them."""
    ui = _ui(request)
    try:
        await asyncio.to_thread(config.save, ui.data_dir, settings)
    except OSError as e:
        log.error("Could not save the configuration (%s)", type(e).__name__)
        return _page(
            request,
            "error.html",
            {"message": f"The settings could not be saved ({type(e).__name__})."},
            status=500,
        )
    log.info("Saved the configuration from the UI")
    # The page the form was on: /settings for /settings/email, /triggers for a trigger.
    back = f"{_root(request)}/{request.url.path.strip('/').split('/')[0]}"
    if restart and ui.restart is not None:
        # A moment's grace, so the browser can fetch the script that waits for the
        # restart before the server stops listening.
        asyncio.get_running_loop().call_later(RESTART_DELAY_SECONDS, ui.restart)
        return _page(request, "saved.html", {"boot": ui.boot, "next": back})
    return _page(request, "saved.html", {"boot": None, "next": back})


async def error_page(request: Request, exc: Exception) -> Response:
    """Show an HTTP error as a page, or as JSON to a client that is not a browser."""
    assert isinstance(exc, StarletteHTTPException)
    if "text/html" not in request.headers.get("accept", "") and "hx-request" not in request.headers:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    message = exc.detail if exc.status_code != 404 else "There is no such page."
    return _page(request, "error.html", {"message": message}, status=exc.status_code)


# Pages anyone may see


@router.get("/ui/boot")
async def boot(request: Request) -> JSONResponse:
    """Name this start, so a page waiting for a restart can tell it happened."""
    return JSONResponse({"boot": _ui(request).boot}, headers={"Cache-Control": "no-store"})


@password_router.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request) -> Response:
    """Set the first password, with the setup code from the log."""
    settings = await _load(request)
    if _password_hash(settings) is not None:
        return _redirect(request, "/login")
    return _page(request, "setup.html", {"problem": None})


@password_router.post("/setup", response_class=HTMLResponse)
async def setup_submit(request: Request) -> Response:
    """Check the setup code, set the password and sign in."""
    form = await _form(request)
    ui = _ui(request)
    who = _who(request)
    async with ui.saving:
        # Inside the lock, so tries waiting on it are held back once earlier ones fail.
        if (wait := ui.throttle.wait(who)) > 0:
            return _page(request, "setup.html", {"problem": _wait_message(wait)}, status=429)
        settings = await _load(request)
        if _password_hash(settings) is not None:
            return _redirect(request, "/login")
        code = ui.setup.code
        if code is None or not auth.setup_code_matches(code, form.get("code", "")):
            ui.throttle.failed(who)
            log.warning("A wrong UI setup code was entered")
            return _page(
                request,
                "setup.html",
                {"problem": "That is not the setup code. It is in stormhook's log."},
                status=400,
            )
        password, again = form.get("password", ""), form.get("again", "")
        if problem := auth.password_problem(password, again):
            return _page(request, "setup.html", {"problem": problem}, status=400)
        stored = await asyncio.to_thread(auth.hash_password, password)
        new = settings.secrets.model_copy(
            update={"ui": config.UiLogin(password_hash=stored)}  # type: ignore[arg-type]
        )
        try:
            await asyncio.to_thread(config.save, ui.data_dir, Settings(settings.config, new))
        except OSError as e:
            log.error("Could not save the UI password (%s)", type(e).__name__)
            return _page(
                request,
                "setup.html",
                {"problem": f"The password could not be saved ({type(e).__name__})."},
                status=500,
            )
        ui.setup.code = None
        ui.throttle.succeeded(who)
    log.info("The UI password was set")
    return _signed_in_response(request, stored, "/")


def _signed_in_response(request: Request, stored: str, to: str) -> RedirectResponse:
    response = _redirect(request, to)
    response.set_cookie(
        auth.SESSION_COOKIE,
        auth.make_session(_ui(request).key, stored),
        max_age=auth.SESSION_SECONDS,
        path=_root(request) or "/",
        httponly=True,
        samesite="strict",
        secure=_secure(request),
    )
    return response


def _wait_message(seconds: int) -> str:
    return f"Too many wrong tries. Wait {seconds} second{'s' if seconds != 1 else ''} first."


@password_router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request) -> Response:
    """Sign in."""
    settings = await _load(request)
    if _password_hash(settings) is None:
        return _redirect(request, "/setup")
    if _signed_in(request, settings):
        return _redirect(request, "/")
    return _page(request, "login.html", {"problem": None})


@password_router.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request) -> Response:
    """Check the password and sign in."""
    form = await _form(request)
    ui = _ui(request)
    who = _who(request)
    # Read before the wait is looked at: nothing is awaited between that and counting
    # the try, or tries sent together would all get past the wait before one counted.
    settings = await _load(request)
    if (wait := ui.throttle.wait(who)) > 0:
        return _page(request, "login.html", {"problem": _wait_message(wait)}, status=429)
    stored = _password_hash(settings)
    if stored is None:
        return _redirect(request, "/setup")
    # Counted before the check, so tries sent together are held back as they come.
    ui.throttle.failed(who)
    ok = await _password_matches(ui, form.get("password", ""), stored)
    if not ok:
        log.warning("A wrong UI password was entered")
        return _page(request, "login.html", {"problem": "That password is not right."}, status=400)
    ui.throttle.succeeded(who)
    return _signed_in_response(request, stored, "/")


@password_router.post("/logout")
async def logout(request: Request) -> Response:
    """Sign out."""
    await _form(request)
    response = _redirect(request, "/login")
    response.delete_cookie(auth.SESSION_COOKIE, path=_root(request) or "/")
    return response


# Pages behind the login


def _zone(ui: UiContext) -> tzinfo | None:
    """Return the point's time zone, once a poller has looked it up."""
    if ui.service is None:
        return None
    for source in ui.service.sources:
        zone = getattr(source, "zone", None)
        if isinstance(zone, tzinfo):
            return zone
    return None


def _sources(ui: UiContext, unit: Literal["F", "C"], now: datetime) -> list[dict[str, Any]]:
    service = ui.service
    if service is None:
        return []
    zone = _zone(ui)
    rows = []
    for source in service.sources:
        # The poller's own last good read, which for the SPC outlooks is the oldest
        # read of a hazard gone stale, since the categorical file goes on being read.
        last_good = getattr(source, "last_good", None)
        last: datetime | None = (
            last_good() if callable(last_good) else getattr(source, "last_success", None)
        )
        try:
            latest = latest_line(source, zone=zone, unit=unit, now=now)
        except Exception as e:
            # One source's line must not take the table down. Its text may hold the
            # point, so only the type is logged.
            log.warning("Wording %s's latest line failed (%s)", source.source, type(e).__name__)
            latest = "This line could not be worded."
        rows.append(
            {
                "name": source.source,
                "stale": source.stale,
                "last": last,
                "latest": latest,
                "has_data": bool(getattr(source, "last_bodies", ())),
            }
        )
    return sorted(rows, key=lambda row: row["name"])


def _first_steps(settings: Settings, history: History) -> dict[str, bool]:
    """Tell which steps of a first setup are done, for the status page to list the rest.

    Nothing here can see into Home Assistant, which answers for a Webhook ID it does not
    know as well. So its automation counts as made once it has called back, or, for a
    trigger that expects no callback, once anything sent, a test included, was answered.
    """
    expecting = {t.id for t in settings.config.triggers if t.expect_callback}
    return {
        "location": not settings.polling_problems(),
        "target": any(settings.target_url(t.id) for t in settings.config.targets),
        "trigger": bool(settings.config.triggers),
        "sent": any(
            e.result == "sent" and (e.settled or e.test or e.trigger not in expecting)
            for e in history.entries
        ),
    }


@router.get("/", response_class=HTMLResponse)
async def status_page(request: Request) -> Response:
    """Whether stormhook is polling, each source's last good read, and what is missing."""
    settings = await _load(request)
    if (gate := _gate(request, settings)) is not None:
        return gate
    ui = _ui(request)
    service = ui.service
    counts: dict[str, int] = {}
    if service is not None:
        counts["Failed deliveries"] = service.failed_deliveries
        counts["Missed callbacks"] = service.callbacks.missed
        if service.mailer is not None:
            counts["Failed emails"] = service.mailer.failed
    return _page(
        request,
        "status.html",
        {
            "nav": "status",
            "polling": service is not None,
            "sources": _sources(ui, settings.config.units.temperature, datetime.now(UTC)),
            "counts": counts,
            "publishing": (
                None
                if service is None or service.publisher is None
                else service.publisher.connected
            ),
            "hears_callbacks": (
                service is None or service.publisher is None or service.publisher.hears_callbacks
            ),
            # False only once Home Assistant has not taken a notification.
            "notifying": (
                service is None or service.notifier is None or service.notifier.working is not False
            ),
            "missing": [p for p in settings.problems() if p not in settings.polling_problems()],
            "steps": _first_steps(settings, ui.history),
            "triggers": len(settings.config.triggers),
            "enabled": sum(1 for t in settings.config.triggers if t.enabled),
            "targets": len(settings.config.targets),
        },
    )


@router.get("/status/sources", response_class=HTMLResponse)
async def status_sources(request: Request) -> Response:
    """Show the sources table alone, which the status page reloads in place."""
    settings = await _load(request)
    if not _signed_in(request, settings):
        return Response(status_code=403)
    return _page(
        request,
        "_sources.html",
        {"sources": _sources(_ui(request), settings.config.units.temperature, datetime.now(UTC))},
    )


@router.get("/status/sources/{source}/data", response_class=HTMLResponse)
async def status_source_data(request: Request, source: str) -> Response:
    """Show the text of one source's last good read, as its poller kept it, for the dialog."""
    settings = await _load(request)
    _signed_in_or_403(request, settings)
    ui = _ui(request)
    found = None
    if ui.service is not None:
        found = next((s for s in ui.service.sources if s.source == source), None)
    if found is None:
        raise HTTPException(404, "No such source.")
    zone = _zone(ui)
    parts = [
        {"label": p.label, "time": local_time(p.fetched_at, zone), "text": p.text}
        for p in getattr(found, "last_bodies", ())
    ]
    return _page(request, "_data.html", {"parts": parts})


# Settings


def _settings_context(settings: Settings, problems: list[str] | None = None) -> dict[str, Any]:
    secrets = settings.secrets
    # A problem with the callback address is mended there, whichever section was saved.
    opened = {"general"} if any("callbacks." in p for p in problems or []) else set()
    return {
        "nav": "settings",
        "problems": problems or [],
        "cfg": settings.config,
        "location": secrets.location,
        "contact": secrets.contact.email if secrets.contact else "",
        "account": secrets.email,
        "has_password": bool(secrets.email and secrets.email.password),
        "mqtt_login": secrets.mqtt,
        "opened": opened,
    }


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, open: str = "") -> Response:
    """Location, contact, failure email, MQTT sensors, callbacks, units and staleness limits."""
    settings = await _load(request)
    if (gate := _gate(request, settings)) is not None:
        return gate
    context = _settings_context(settings)
    # A link from another page opens the section it is about.
    context["opened"].add(open)
    return _page(request, "settings.html", context)


async def _change(
    request: Request,
    change_config: Any = None,
    change_secrets: Any = None,
    *,
    page: str = "settings.html",
    context: Any = None,
    form: dict[str, Any] | None = None,
) -> Response:
    """Apply a change to either file, check it as the loader would, save and restart.

    ``change_config`` and ``change_secrets`` take the form and that file's plain data
    and change it in place. A problem shows the page again with what is wrong. ``form``
    is the posted one, where the caller has read it already.
    """
    if form is None:
        form = await _form(request)
    async with _ui(request).saving:
        settings = await _load(request)
        _signed_in_or_403(request, settings)
        cfg_data = forms.config_data(settings.config)
        sec_data = forms.secrets_data(settings.secrets)
        try:
            if change_config is not None:
                change_config(form, cfg_data)
            if change_secrets is not None:
                change_secrets(form, sec_data)
            new = Settings(forms.checked_config(cfg_data), forms.checked_secrets(sec_data))
        except forms.FormError as e:
            ctx = (context or _settings_context)(settings, e.problems)
            # What was typed, so a mistake in one field loses no other edit. Never a
            # password or a URL: those stay write-only, even on the way back.
            ctx["form"] = {k: v for k, v in form.items() if k not in ("csrf", "password", "url")}
            # Said, since the box itself says to leave it blank to keep the saved one.
            ctx["retype"] = bool(form.get("password"))
            ctx["lost_url"] = bool(form.get("url"))
            if "opened" in ctx:
                ctx["opened"].add(_settings_section(request))
            return _page(request, page, ctx, status=400)
        return await _save(request, new)


def _settings_section(request: Request) -> str:
    """Name the section of the settings page a form is in: ``mqtt`` for /settings/mqtt."""
    return request.url.path.partition("/settings/")[2].partition("/")[0]


def _number(value: str) -> str | None:
    return value.strip() or None


@router.post("/settings/location", response_class=HTMLResponse)
async def save_location(request: Request) -> Response:
    """Set the location and the contact address."""

    def change(form: dict[str, Any], data: dict[str, Any]) -> None:
        lat, lon = _number(form.get("latitude", "")), _number(form.get("longitude", ""))
        if lat is None and lon is None:
            data.pop("location", None)
        else:
            data["location"] = {"latitude": lat, "longitude": lon}
        contact = form.get("contact", "").strip()
        if contact:
            data["contact"] = {"email": contact}
        else:
            data.pop("contact", None)

    return await _change(request, change_secrets=change)


@router.post("/settings/email", response_class=HTMLResponse)
async def save_email(request: Request) -> Response:
    """Set up the failure email, or turn it off.

    A blank password keeps the saved one, but only while the server, its port, the
    security and the username stay the same: otherwise a session could send the saved
    password somewhere new, or in the clear.
    """
    moved = False

    def server(form: dict[str, Any], data: dict[str, Any]) -> None:
        nonlocal moved
        if form.get("off"):
            data.pop("email", None)
            return
        old = data.get("email") or {}
        new = {
            "smtp_host": form.get("smtp_host", "").strip(),
            "smtp_port": _number(form.get("smtp_port", "")) or 587,
            "security": form.get("security", "starttls"),
        }
        # As text, since the port comes from the form as text and is saved as a number.
        moved = any(str(old.get(key)) != str(value) for key, value in new.items())
        data["email"] = new

    def account(form: dict[str, Any], data: dict[str, Any]) -> None:
        if form.get("off"):
            data.pop("email", None)
            return
        old = data.get("email") or {}
        new: dict[str, Any] = {
            "to": form.get("to", "").strip(),
            "from": form.get("from", "").strip(),
        }
        username = form.get("username", "").strip()
        password = form.get("password", "")
        if username:
            new["username"] = username
            same = not moved and old.get("username") == username
            new["password"] = password or (old.get("password") if same else None)
            if new["password"] is None:
                raise forms.FormError(
                    [
                        "email.password: Enter the password again for a new server, port,"
                        " security or username"
                    ]
                )
        data["email"] = {k: v for k, v in new.items() if v is not None}

    return await _change(request, server, account)


async def _change_broker(
    request: Request, broker: Any, login: Any, form: dict[str, Any] | None = None
) -> Response:
    """Apply a change to the MQTT broker, and have sensors it leaves behind removed.

    Sensors turned off or moved are taken out of the broker they are in as stormhook
    stops to start again; left there, they would stay in Home Assistant as unavailable
    for good.
    """
    gone = False

    def change(form: dict[str, Any], data: dict[str, Any]) -> None:
        nonlocal gone
        old = data.get("mqtt")
        broker(form, data)
        new = data.get("mqtt") or {}
        # As text, since the port comes from the form as text.
        gone = old is not None and any(
            str(old.get(name)) != str(new.get(name))
            for name in ("host", "port", "topic", "discovery_prefix")
        )

    response = await _change(request, change, login, form=form)
    if gone and response.status_code == 200:
        service = _ui(request).service
        if service is not None and service.publisher is not None:
            service.publisher.forget = True
        else:
            # Nothing polls, so nothing is connected to take them out.
            mqtt.log_left_behind()
    return response


@router.post("/settings/mqtt", response_class=HTMLResponse)
async def save_mqtt(request: Request) -> Response:
    """Set the MQTT broker the sensors are published to, or turn them off.

    A blank password keeps the saved one only while the broker and the username stay
    the same, as for email.
    """
    moved = False

    def broker(form: dict[str, Any], data: dict[str, Any]) -> None:
        nonlocal moved
        if form.get("off"):
            data.pop("mqtt", None)
            return
        old = data.get("mqtt") or {}
        new = {
            "host": form.get("mqtt_host", "").strip(),
            "port": _number(form.get("mqtt_port", "")) or 1883,
            "security": form.get("mqtt_security", "none"),
            "topic": form.get("topic", "").strip() or "stormhook",
            "discovery_prefix": form.get("discovery_prefix", "").strip() or "homeassistant",
        }
        moved = any(str(old.get(k)) != str(new[k]) for k in ("host", "port", "security"))
        data["mqtt"] = new

    def login(form: dict[str, Any], data: dict[str, Any]) -> None:
        old = data.pop("mqtt", None) or {}
        username = form.get("mqtt_username", "").strip()
        password = form.get("password", "")
        if form.get("off"):
            return
        if not username:
            if password:
                raise forms.FormError(
                    ["mqtt.username: Enter the username the password is for, or clear both"]
                )
            return
        if not password and not moved and old.get("username") == username:
            password = old.get("password", "")
        if not password:
            raise forms.FormError(
                [
                    "mqtt.password: Enter the password again for a new broker, port,"
                    " security or username"
                ]
            )
        data["mqtt"] = {"username": username, "password": password}

    return await _change_broker(request, broker, login)


@app_router.post("/settings/mqtt/home-assistant", response_class=HTMLResponse)
async def use_home_assistants_broker(request: Request) -> Response:
    """Publish the sensors to the broker Home Assistant shares, with the login it gives."""
    form = await _form(request)
    home_assistant = _ui(request).home_assistant
    assert home_assistant is not None  # these routes are only there with one
    try:
        found, account = await home_assistant.broker()
    except BrokerUnknownError as e:
        context = _settings_context(await _load(request), [f"mqtt: {e}."])
        context["opened"].add(_settings_section(request))
        return _page(request, "settings.html", context, status=400)

    def broker(form: dict[str, Any], data: dict[str, Any]) -> None:
        # The discovery prefix stays as it is, and so does the topic with none typed.
        topic = form.get("topic", "").strip()
        data["mqtt"] = (data.get("mqtt") or {}) | found | ({"topic": topic} if topic else {})

    def login(form: dict[str, Any], data: dict[str, Any]) -> None:
        data.pop("mqtt", None)
        if account:
            data["mqtt"] = account

    return await _change_broker(request, broker, login, form)


@router.post("/settings/general", response_class=HTMLResponse)
async def save_general(request: Request) -> Response:
    """Set how receivers call back, the default units and the staleness limits."""
    home_assistant = _ui(request).home_assistant

    def change(form: dict[str, Any], data: dict[str, Any]) -> None:
        base = form.get("base_url", "").strip()
        if not base and home_assistant is not None:
            base = home_assistant.address
        data["callbacks"] = {
            "timeout_seconds": _number(form.get("timeout_seconds", "")) or 300,
            **({"base_url": base} if base else {}),
        }
        data["units"] = {
            "temperature": form.get("temperature", "F"),
            "speed": form.get("speed", "mph"),
            "length": form.get("length", "in"),
        }
        data["staleness"] = {
            name: _number(form.get(name, ""))
            for name in (
                "nws_alerts_minutes",
                "nws_forecast_minutes",
                "spc_outlook_minutes",
                "spc_md_minutes",
            )
            if _number(form.get(name, "")) is not None
        }

    return await _change(request, change_config=change)


# Targets


def _home_assistant_address(settings: Settings) -> str:
    urls = (settings.target_url(target.id) for target in settings.config.targets)
    return forms.home_assistant_address(url for url in urls if url)


def _targets_context(settings: Settings, problems: list[str] | None = None) -> dict[str, Any]:
    used: dict[str, list[str]] = {}
    for trigger in settings.config.triggers:
        used.setdefault(trigger.target, []).append(trigger.name)
    rows = []
    for target in settings.config.targets:
        url = settings.target_url(target.id)
        rows.append(
            {
                "id": target.id,
                "name": target.name,
                "url": forms.mask_url(url) if url else None,
                # Where this one reaches Home Assistant, which may not be where most do.
                "address": forms.home_assistant_address([url]) if url else None,
                "has_webhook_id": bool(url and forms.webhook_id(url)),
                "used_by": used.get(target.id, []),
            }
        )
    return {
        "nav": "targets",
        "problems": problems or [],
        "targets": rows,
        "ha_address": _home_assistant_address(settings),
    }


@router.get("/targets", response_class=HTMLResponse)
async def targets_page(request: Request) -> Response:
    """Show the webhooks triggers can call, with their URLs masked."""
    settings = await _load(request)
    if (gate := _gate(request, settings)) is not None:
        return gate
    return _page(request, "targets.html", _targets_context(settings))


@router.post("/targets", response_class=HTMLResponse)
async def save_target(request: Request) -> Response:
    """Add a target, or change one. A blank URL keeps the saved one.

    A new target's id is made from its name, and stays when the name is changed.
    """
    target_id = ""

    def config_change(form: dict[str, Any], data: dict[str, Any]) -> None:
        nonlocal target_id
        name = form.get("name", "").strip()
        targets = data.setdefault("targets", [])
        known = [Target.model_validate(t) for t in targets]
        if not form.get("existing"):
            forms.distinct_name(name, known, "target")
            target_id = forms.target_id(name, {t.id for t in known} | _ui(request).owed)
            targets.append({"id": target_id, "name": name})
            return
        target_id = form.get("id", "").strip()
        for target in targets:
            if target["id"] == target_id:
                # A name it has already can stay, whatever a file written by hand holds.
                if name != target["name"]:
                    forms.distinct_name(name, [t for t in known if t.id != target_id], "target")
                target["name"] = name
                return
        raise forms.FormError(["That target no longer exists."])

    def secrets_change(form: dict[str, Any], data: dict[str, Any]) -> None:
        url = form.get("url", "").strip()
        urls = data.setdefault("targets", {})
        if url:
            urls[target_id] = {"url": url}
        elif target_id not in urls or not form.get("existing"):
            raise forms.FormError(["Enter a URL; none is saved for this target."])

    return await _change(
        request, config_change, secrets_change, page="targets.html", context=_targets_context
    )


@router.post("/targets/{target_id}/webhook-id", response_class=HTMLResponse)
async def show_webhook_id(request: Request, target_id: str) -> Response:
    """Show the Webhook ID in a target's saved URL, to paste into an automation again.

    The one saved secret the pages show in full, and only on a press of its button: a
    ``POST`` with the form's token, so no link, page load or other site can ask for it.
    """
    await _form(request)
    settings = await _load(request)
    _signed_in_or_403(request, settings)
    url = settings.target_url(target_id)
    found = forms.webhook_id(url) if url else None
    if found is None:
        raise HTTPException(404, "No Webhook ID is saved for that target.")
    return _page(request, "_webhook_id.html", {"target": target_id, "webhook_id": found})


@router.post("/targets/{target_id}/delete", response_class=HTMLResponse)
async def delete_target(request: Request, target_id: str) -> Response:
    """Delete a target no trigger uses."""

    def change(form: dict[str, Any], data: dict[str, Any]) -> None:
        users = [t["name"] for t in data.get("triggers", []) if t["target"] == target_id]
        name = next((t["name"] for t in data.get("targets", []) if t["id"] == target_id), "")
        if users:
            raise forms.FormError(
                [
                    f"Target {name} is used by {', '.join(users)}."
                    " Give those another target, or delete them, first."
                ]
            )
        data["targets"] = [t for t in data.get("targets", []) if t["id"] != target_id]

    return await _change(request, change, page="targets.html", context=_targets_context)


# Triggers


def _trigger_rows(settings: Settings) -> list[dict[str, Any]]:
    names = {t.id: t.name for t in settings.config.targets}
    return [
        {
            "id": t.id,
            "name": t.name,
            "enabled": t.enabled,
            "kind": forms.KINDS[forms.kind_of(t)],
            "what": forms.describe(t),
            "target": names.get(t.target, t.target),
            "report": ", ".join(t.report),
            "expect_callback": t.expect_callback,
        }
        for t in settings.config.triggers
    ]


def _triggers_context(settings: Settings, problems: list[str] | None = None) -> dict[str, Any]:
    return {"nav": "triggers", "problems": problems or [], "triggers": _trigger_rows(settings)}


@router.get("/triggers", response_class=HTMLResponse)
async def triggers_page(request: Request) -> Response:
    """Every trigger: what it watches, where it reports, and whether it is on."""
    settings = await _load(request)
    if (gate := _gate(request, settings)) is not None:
        return gate
    return _page(request, "triggers.html", _triggers_context(settings))


def _edit_context(
    settings: Settings,
    kind: str,
    values: Mapping[str, Any],
    *,
    new: bool,
    problems: list[str] | None = None,
) -> dict[str, Any]:
    triggers = settings.config.triggers
    was = None if new else next((t.name for t in triggers if t.id == values.get("id")), None)
    return {
        "nav": "triggers",
        "problems": problems or [],
        "new": new,
        # A name from before the pages asked for a plain one, which the trigger can keep.
        "kept_name": was if was is not None and not forms.plain_name(was) else None,
        "kind": kind,
        "kinds": forms.KINDS,
        "v": values,
        "targets": settings.config.targets,
        "ha_address": _home_assistant_address(settings),
        # For a new trigger, and one from a file that names no unit and so follows this.
        "default_unit": settings.config.units.temperature,
        "days": forms.DAYS,
        "levels": forms.LEVELS,
        "hazards": forms.HAZARDS,
        "transitions": forms.TRANSITIONS,
        # What each other condition's fields are named with, where the kind has any.
        "others": [
            forms.other_prefix(number)
            for number in range(1, config.OTHER_CONDITIONS_MAX + 1)
            if kind in forms.OTHERS
        ],
        "events": events.choices(str(values.get("events") or "")),
        "base_url_set": settings.config.callbacks.base_url is not None,
        "mqtt_set": settings.config.mqtt is not None,
        "email_set": settings.config.email is not None and settings.secrets.email is not None,
        "timeout": settings.config.callbacks.timeout_seconds,
    }


def _threshold(condition: Any) -> dict[str, str]:
    """Return a forecast condition's threshold as its two form fields hold it."""
    threshold = condition.below if condition.below is not None else condition.above
    return {
        "direction": "below" if condition.below is not None else "above",
        # Exact, so saving the form again keeps the threshold as it was.
        "threshold": str(int(threshold)) if threshold.is_integer() else repr(threshold),
    }


def _values(trigger: Any) -> dict[str, Any]:
    values: dict[str, Any] = trigger.model_dump(exclude={"or_"})
    for transition in forms.TRANSITIONS:
        values[f"report_{transition}"] = transition in trigger.report
    if "events" in values:
        values["events"] = "\n".join(trigger.events)
    forecast = values.get("source") == "nws.forecast"
    if forecast:
        values |= _threshold(trigger)
    # Each other condition's fields, named as the form names them.
    for number, other in enumerate(getattr(trigger, "or_", ()), start=1):
        fields = other.model_dump() | (_threshold(other) if forecast else {})
        values |= {forms.other_prefix(number) + name: value for name, value in fields.items()}
    return values


DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "report_started": True,
    "report_updated": True,
    "report_ended": True,
    "day": "today",
    "at_least": "SLGT",
    "product": "tornado",
    "metric": "min_temperature",
    "direction": "below",
    "within_hours": "24",
}


@router.get("/triggers/new", response_class=HTMLResponse)
async def new_trigger(request: Request, kind: str = "nws.alerts") -> Response:
    """Show a blank trigger of one kind."""
    settings = await _load(request)
    if (gate := _gate(request, settings)) is not None:
        return gate
    if kind not in forms.KINDS:
        kind = "nws.alerts"
    return _page(request, "trigger.html", _edit_context(settings, kind, DEFAULTS, new=True))


@router.get("/triggers/{trigger_id}/edit", response_class=HTMLResponse)
async def edit_trigger(request: Request, trigger_id: str) -> Response:
    """One trigger, to change."""
    settings = await _load(request)
    if (gate := _gate(request, settings)) is not None:
        return gate
    trigger = next((t for t in settings.config.triggers if t.id == trigger_id), None)
    if trigger is None:
        return _redirect(request, "/triggers")
    kind = forms.kind_of(trigger)
    return _page(
        request, "trigger.html", _edit_context(settings, kind, _values(trigger), new=False)
    )


@router.post("/triggers", response_class=HTMLResponse)
async def save_trigger(request: Request) -> Response:
    """Add a trigger, or replace one with what its form says.

    A new trigger's id is made from its name, and stays when the name is changed. A name
    is checked when it is new or changed, so a trigger keeps the one it has.
    The form can add a target too, for this trigger. Both are saved at once, so neither
    is ever there without the other.
    """
    form = await _form(request)
    kind = form.get("kind", "")
    new = not form.get("existing")
    async with _ui(request).saving:
        settings = await _load(request)
        _signed_in_or_403(request, settings)
        data = forms.config_data(settings.config)
        secrets = forms.secrets_data(settings.secrets)
        triggers = data.setdefault("triggers", [])
        known = settings.config.triggers
        trigger_id = form.get("id", "").strip()
        try:
            others = known if new else [t for t in known if t.id != trigger_id]
            if not new and len(others) == len(known):
                raise forms.FormError(["That trigger no longer exists."])
            was = None if new else next(t.name for t in known if t.id == trigger_id)
            name = form.get("name", "")
            # A name it has already can stay: an earlier version's pages took any.
            if was is not None and forms.same_name(name, was):
                name = was
            else:
                name = forms.trigger_name(name)
                forms.distinct_trigger(name, others)
            if new:
                trigger_id = forms.trigger_id(name)
            target = forms.new_target(form, settings.config.targets, _ui(request).owed)
            if target is None and not settings.config.targets:
                raise forms.FormError(
                    [
                        "Add a target for this trigger to report to: give it a name, then make"
                        " a Webhook ID or type its URL."
                    ]
                )
            if target is not None:
                data.setdefault("targets", []).append({"id": target.id, "name": target.name})
                secrets.setdefault("targets", {})[target.id] = {"url": target.url}
            fields = forms.trigger_fields(form, kind, trigger_id) | {"name": name}
            if target is not None:
                fields["target"] = target.id
            index = next((i for i, t in enumerate(triggers) if t["id"] == trigger_id), None)
            if index is None:
                triggers.append(fields)
            else:
                triggers[index] = fields
            checked = Settings(forms.checked_config(data), forms.checked_secrets(secrets))
        except forms.FormError as e:
            ctx = _edit_context(settings, kind, form, new=new, problems=e.problems)
            return _page(request, "trigger.html", ctx, status=400)
        return await _save(request, checked)


@router.post("/triggers/{trigger_id}/enabled", response_class=HTMLResponse)
async def toggle_trigger(request: Request, trigger_id: str) -> Response:
    """Turn a trigger on or off."""

    def change(form: dict[str, Any], data: dict[str, Any]) -> None:
        for trigger in data.get("triggers", []):
            if trigger["id"] == trigger_id:
                trigger["enabled"] = form.get("enabled") == "true"

    return await _change(request, change, page="triggers.html", context=_triggers_context)


@router.post("/triggers/{trigger_id}/delete", response_class=HTMLResponse)
async def delete_trigger(request: Request, trigger_id: str) -> Response:
    """Remove a trigger.

    An item it started is still ended, where it reported both, as for any removed trigger.
    """

    def change(form: dict[str, Any], data: dict[str, Any]) -> None:
        data["triggers"] = [t for t in data.get("triggers", []) if t["id"] != trigger_id]

    return await _change(request, change, page="triggers.html", context=_triggers_context)


# Account


@password_router.get("/account", response_class=HTMLResponse)
async def account_page(request: Request) -> Response:
    """Change the UI password."""
    settings = await _load(request)
    if (gate := _gate(request, settings)) is not None:
        return gate
    return _page(request, "account.html", {"nav": "account", "problem": None})


@password_router.post("/account", response_class=HTMLResponse)
async def change_password(request: Request) -> Response:
    """Check the current password and set a new one, signing every other session out."""
    form = await _form(request)
    ui = _ui(request)
    who = _who(request)
    async with ui.saving:
        # Inside the lock, so tries waiting on it are held back once earlier ones fail.
        # And read before the wait is looked at: a login takes no lock, so a try it
        # counts during the read must hold this one back too.
        settings = await _load(request)
        if (wait := ui.throttle.wait(who)) > 0:
            return _page(
                request,
                "account.html",
                {"nav": "account", "problem": _wait_message(wait)},
                status=429,
            )
        _signed_in_or_403(request, settings)
        stored = _password_hash(settings)
        assert stored is not None  # signed in, so one is set
        ui.throttle.failed(who)
        ok = await _password_matches(ui, form.get("current", ""), stored)
        problem = None
        if not ok:
            problem = "The current password is not right."
        else:
            ui.throttle.succeeded(who)
            problem = auth.password_problem(form.get("password", ""), form.get("again", ""))
        if problem:
            return _page(
                request, "account.html", {"nav": "account", "problem": problem}, status=400
            )
        stored = await asyncio.to_thread(auth.hash_password, form["password"])
        new = settings.secrets.model_copy(
            update={"ui": config.UiLogin(password_hash=stored)}  # type: ignore[arg-type]
        )
        try:
            await asyncio.to_thread(config.save, ui.data_dir, Settings(settings.config, new))
        except OSError as e:
            log.error("Could not save the UI password (%s)", type(e).__name__)
            return _page(
                request,
                "account.html",
                {"nav": "account", "problem": f"Not saved ({type(e).__name__})."},
                status=500,
            )
    log.info("The UI password was changed")
    return _signed_in_response(request, stored, "/")


# Testing a trigger's target


@router.post("/triggers/{trigger_id}/test", response_class=HTMLResponse)
async def test_trigger(request: Request, trigger_id: str) -> Response:
    """Send the trigger's payload, made up and flagged as a test, to its target."""
    await _form(request)
    settings = await _load(request)
    _signed_in_or_403(request, settings)
    trigger = next((t for t in settings.config.triggers if t.id == trigger_id), None)
    if trigger is None:
        raise HTTPException(404, "No such trigger.")
    ui = _ui(request)
    service = ui.service
    listening = (
        service is not None and service.publisher is not None and service.callbacks.over_mqtt
    )
    probe = ui.probes.start(trigger, settings, ui.history, zone=_zone(ui), listening=listening)
    if probe is None:
        return _page(request, "_probe.html", {"probe": None, "busy": True})
    # Let the request go, so a receiver that answers at once is shown at once.
    await asyncio.sleep(0)
    return _page(request, "_probe.html", {"probe": probe})


@router.get("/probes/{probe_id}", response_class=HTMLResponse)
async def probe_state(request: Request, probe_id: str) -> Response:
    """Where a test stands; the triggers page reloads it in place until it ends."""
    settings = await _load(request)
    if not _signed_in(request, settings):
        return Response(status_code=403)
    probe = _ui(request).probes.get(probe_id)
    if probe is None:
        return _page(request, "_probe.html", {"probe": None})
    return _page(request, "_probe.html", {"probe": probe})


# Testing the email


@router.post("/settings/email/test", response_class=HTMLResponse)
async def test_email(request: Request) -> Response:
    """Send one test email with the saved settings, as ``stormhook --test-email`` does."""
    await _form(request)
    settings = await _load(request)
    _signed_in_or_403(request, settings)
    server, account = settings.config.email, settings.secrets.email
    if server is None or account is None:
        return _page(request, "_email_test.html", {"unset": True})
    test = _ui(request).email_test
    started = test.start(server, account)
    # Let the test's task start its thread before the answer goes; the outcome comes
    # later, by the page asking again.
    await asyncio.sleep(0)
    return _page(request, "_email_test.html", {"test": test, "busy": not started})


@router.get("/settings/email/test", response_class=HTMLResponse)
async def email_test_state(request: Request) -> Response:
    """Where the test email stands; the settings page reloads it in place until it ends."""
    settings = await _load(request)
    if not _signed_in(request, settings):
        return Response(status_code=403)
    return _page(request, "_email_test.html", {"test": _ui(request).email_test})


# Delivery history


@router.get("/history", response_class=HTMLResponse)
async def history_page(request: Request) -> Response:
    """Show the newest deliveries and tests, and how each went."""
    settings = await _load(request)
    if (gate := _gate(request, settings)) is not None:
        return gate
    names = {t.id: t.name for t in settings.config.targets}
    return _page(
        request,
        "history.html",
        {"nav": "history", "entries": _ui(request).history.entries, "targets": names},
    )
