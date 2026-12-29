"""The settings UI: the login, the forms, the test button and the delivery history."""

import asyncio
import html
import json
import logging
import os
import re
import smtplib
import stat
import sys
import threading
import tomllib
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast
from urllib.parse import quote

import httpx2
import pytest
import tomli_w

from stormhook import config
from stormhook.__main__ import make_service
from stormhook.app import create_app
from stormhook.callbacks import TOKEN
from stormhook.config import EmailAccount, SmtpServer
from stormhook.delivery import _matches
from stormhook.history import FILE as HISTORY_FILE
from stormhook.history import LIMIT, Entry, History
from stormhook.mqtt import Publisher
from stormhook.notifications import Notifier
from stormhook.samples import item_for, sample_payload
from stormhook.service import Service
from stormhook.sources.spc_outlook import OutlookItem
from stormhook.ui import SetupState, UiContext, auth, events, forms
from stormhook.ui.email_test import EmailTest
from stormhook.ui.probes import Probes

CODE = "12345-67890"
PASSWORD = "a long enough password"
# Invented: a documentation address and a made-up webhook id.
TARGET_URL = "http://192.0.2.20:8123/api/webhook/made-up-webhook-id-wxyz"
BASE_URL = "http://192.0.2.10:5002"
NOW = datetime(2026, 5, 6, 18, 0, tzinfo=UTC)

CONFIG = f"""
[callbacks]
base_url = "{BASE_URL}"
timeout_seconds = 30

[[targets]]
id = "ha"
name = "Home Assistant"

[[triggers]]
id = "tornado"
name = "Tornado warning"
target = "ha"
expect_callback = true
report = ["started", "ended"]
source = "nws.alerts"
events = ["Tornado Warning"]

[[triggers]]
id = "enhanced"
name = "Enhanced tomorrow"
target = "ha"
report = ["started"]
source = "spc.outlook"
product = "categorical"
day = "tomorrow"
at_least = "ENH"
"""
SECRETS = f"""
[targets.ha]
url = "{TARGET_URL}"
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def restart_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # The grace after a save's answer, so the tests need not wait a second for it.
    monkeypatch.setattr("stormhook.ui.routes.RESTART_DELAY_SECONDS", 0.0)


async def restarted(ui: UiContext) -> list[int]:
    await asyncio.sleep(0.01)
    restarts: list[int] = ui.restarts  # type: ignore[attr-defined]
    return restarts


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    (tmp_path / config.CONFIG_FILE).write_text(CONFIG, encoding="utf-8")
    (tmp_path / config.SECRETS_FILE).write_text(SECRETS, encoding="utf-8")
    return tmp_path


class Receiver:
    """A target that records each payload and answers with ``status``."""

    def __init__(self, status: int = 200) -> None:
        """Answer every request with ``status``."""
        self.status = status
        self.payloads: list[dict[str, Any]] = []
        self.then: Callable[[dict[str, Any]], None] | None = None

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        payload = json.loads(request.content)
        self.payloads.append(payload)
        if self.then is not None:
            self.then(payload)
        return httpx2.Response(self.status)


def ui_for(data_dir: Path, receiver: Receiver | None = None, **kwargs: Any) -> UiContext:
    restarts: list[int] = []
    # A stopped clock, so that no wait a test runs into can end on a slow runner.
    kwargs.setdefault("throttle", auth.Throttle(clock=lambda: 0.0))
    probes = Probes(
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(receiver or Receiver()))
    )
    ui = UiContext(
        data_dir=data_dir,
        key=auth.session_key(b"k" * 32),
        restart=lambda: restarts.append(1),
        setup=SetupState(CODE),
        boot="first",
        probes=probes,
        **kwargs,
    )
    ui.restarts = restarts  # type: ignore[attr-defined]
    return ui


def client_for(ui: UiContext) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=create_app(None, ui=ui)),
        base_url="http://stormhook.test",
        follow_redirects=False,
    )


def csrf_of(response: httpx2.Response) -> str:
    found = re.search(r'name="csrf" value="([^"]+)"', response.text)
    assert found, response.text
    return found.group(1)


async def signed_in(ui: UiContext) -> AsyncIterator[tuple[httpx2.AsyncClient, str]]:
    async with client_for(ui) as client:
        token = csrf_of(await client.get("/setup"))
        response = await client.post(
            "/setup", data={"csrf": token, "code": CODE, "password": PASSWORD, "again": PASSWORD}
        )
        assert response.status_code == 303
        yield client, token


@pytest.fixture
async def session(data_dir: Path) -> AsyncIterator[tuple[httpx2.AsyncClient, str, UiContext]]:
    ui = ui_for(data_dir)
    async for client, token in signed_in(ui):
        yield client, token, ui


def saved(data_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    return (
        tomllib.loads((data_dir / config.CONFIG_FILE).read_text(encoding="utf-8")),
        tomllib.loads((data_dir / config.SECRETS_FILE).read_text(encoding="utf-8")),
    )


def problems_in(response: httpx2.Response) -> list[str]:
    block = re.search(r'<div class="problems".*?</div>', response.text, re.S)
    return re.findall(r"<li>([^<]+)</li>", block.group(0)) if block else []


# The password, the session and the setup code


def test_a_password_checks_against_its_hash_and_nothing_else() -> None:
    stored = auth.hash_password(PASSWORD)
    assert stored.startswith("scrypt$16384$8$1$")
    assert auth.check_password(PASSWORD, stored)
    assert not auth.check_password(PASSWORD + "x", stored)
    assert stored != auth.hash_password(PASSWORD)  # salted


def test_a_hash_asking_for_too_much_work_is_refused_without_trying() -> None:
    stored = auth.hash_password(PASSWORD).replace("$16384$", "$1048576$", 1)
    assert not auth.check_password(PASSWORD, stored)
    assert not auth.check_password(PASSWORD, "not a hash")


def test_a_session_is_signed_expires_and_ends_with_a_new_password() -> None:
    key = auth.session_key(b"k" * 32)
    first = auth.hash_password(PASSWORD)
    value = auth.make_session(key, first, now=1000)
    assert auth.check_session(key, first, value, now=1001)
    assert not auth.check_session(key, first, value, now=1000 + auth.SESSION_SECONDS)
    assert not auth.check_session(key, auth.hash_password(PASSWORD), value, now=1001)
    assert not auth.check_session(auth.session_key(b"j" * 32), first, value, now=1001)
    payload, signature = value.split(".")
    assert not auth.check_session(key, first, f"{payload}x.{signature}", now=1001)
    assert not auth.check_session(key, first, "rubbish", now=1001)


def test_the_setup_code_ignores_spaces_and_hyphens() -> None:
    code = auth.new_setup_code()
    assert re.fullmatch(r"\d{5}-\d{5}", code)
    assert auth.setup_code_matches(code, code.replace("-", " "))
    assert not auth.setup_code_matches(code, "00000-00000" if code != "00000-00000" else "1")


def test_guessing_is_slowed_after_five_failures_and_cleared_by_a_success() -> None:
    now = [0.0]
    throttle = auth.Throttle(clock=lambda: now[0])
    for _ in range(auth.FREE_TRIES - 1):
        throttle.failed("a")
    assert throttle.wait("a") == 0
    throttle.failed("a")
    assert throttle.wait("a") == 2
    throttle.failed("a")
    assert throttle.wait("a") == 4
    assert throttle.wait("b") == 0
    now[0] = 10.0
    assert throttle.wait("a") == 0
    throttle.succeeded("a")
    throttle.failed("a")
    assert throttle.wait("a") == 0


# Getting in


@pytest.mark.anyio
async def test_every_page_sends_to_setup_until_a_password_is_set(data_dir: Path) -> None:
    async with client_for(ui_for(data_dir)) as client:
        for path in ("/", "/settings", "/targets", "/triggers", "/history", "/account", "/login"):
            response = await client.get(path)
            assert (response.status_code, response.headers["location"]) == (303, "/setup")


@pytest.mark.anyio
async def test_a_wrong_setup_code_sets_nothing(data_dir: Path) -> None:
    async with client_for(ui_for(data_dir)) as client:
        token = csrf_of(await client.get("/setup"))
        response = await client.post(
            "/setup",
            data={"csrf": token, "code": "11111-11111", "password": PASSWORD, "again": PASSWORD},
        )
        assert response.status_code == 400
        assert "not the setup code" in response.text
    assert "ui" not in saved(data_dir)[1]


@pytest.mark.anyio
async def test_setup_saves_a_hash_signs_in_and_uses_the_code_up(data_dir: Path) -> None:
    ui = ui_for(data_dir)
    async for client, _ in signed_in(ui):
        assert (await client.get("/")).status_code == 200
    stored = saved(data_dir)[1]["ui"]["password_hash"]
    assert auth.check_password(PASSWORD, stored)
    assert PASSWORD not in (data_dir / config.SECRETS_FILE).read_text(encoding="utf-8")
    assert ui.setup.code is None
    assert ui.restarts == []  # type: ignore[attr-defined]
    async with client_for(ui) as other:
        assert (await other.get("/setup")).headers["location"] == "/login"
        assert (await other.get("/")).headers["location"] == "/login"


@pytest.mark.anyio
async def test_setup_refuses_a_short_or_mistyped_password(data_dir: Path) -> None:
    async with client_for(ui_for(data_dir)) as client:
        token = csrf_of(await client.get("/setup"))
        for password, again in (("short", "short"), (PASSWORD, PASSWORD + "!")):
            response = await client.post(
                "/setup", data={"csrf": token, "code": CODE, "password": password, "again": again}
            )
            assert response.status_code == 400
    assert "ui" not in saved(data_dir)[1]


@pytest.mark.anyio
async def test_logging_in_and_out(data_dir: Path) -> None:
    ui = ui_for(data_dir)
    async for client, token in signed_in(ui):
        await client.post("/logout", data={"csrf": token})
        assert (await client.get("/")).headers["location"] == "/login"
        token = csrf_of(await client.get("/login"))
        wrong = await client.post("/login", data={"csrf": token, "password": "nope"})
        assert wrong.status_code == 400
        right = await client.post("/login", data={"csrf": token, "password": PASSWORD})
        assert right.status_code == 303
        assert (await client.get("/")).status_code == 200


@pytest.mark.anyio
async def test_too_many_wrong_passwords_must_wait(data_dir: Path) -> None:
    ui = ui_for(data_dir)
    async for client, token in signed_in(ui):
        await client.post("/logout", data={"csrf": token})
        for _ in range(auth.FREE_TRIES):
            await client.post("/login", data={"csrf": token, "password": "nope"})
        response = await client.post("/login", data={"csrf": token, "password": PASSWORD})
        assert response.status_code == 429
        assert "Wait" in response.text


@pytest.mark.anyio
async def test_a_new_password_signs_other_browsers_out(data_dir: Path) -> None:
    ui = ui_for(data_dir)
    async for client, token in signed_in(ui):
        async with client_for(ui) as other:
            # Its own copy of the session cookie, as another browser would have.
            for name, value in client.cookies.items():
                other.cookies.set(name, value)
            old = other.cookies[auth.SESSION_COOKIE]
            assert (await other.get("/")).status_code == 200
            new = PASSWORD + " but newer"
            response = await client.post(
                "/account",
                data={"csrf": token, "current": PASSWORD, "password": new, "again": new},
            )
            assert response.status_code == 303
            assert (await client.get("/")).status_code == 200
            assert other.cookies[auth.SESSION_COOKIE] == old
            assert (await other.get("/")).headers["location"] == "/login"


@pytest.mark.anyio
async def test_the_wrong_current_password_changes_nothing(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    before = saved(data_dir)[1]["ui"]["password_hash"]
    response = await client.post(
        "/account",
        data={"csrf": token, "current": "wrong", "password": "x" * 12, "again": "x" * 12},
    )
    assert response.status_code == 400
    assert saved(data_dir)[1]["ui"]["password_hash"] == before


@pytest.mark.anyio
async def test_a_form_without_its_token_or_from_another_site_is_refused(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, ui = session
    before = saved(data_dir)
    data = {"latitude": "35", "longitude": "-97", "contact": "someone@example.com"}
    assert (await client.post("/settings/location", data=data)).status_code == 403
    bad = await client.post("/settings/location", data={**data, "csrf": "forged"})
    assert bad.status_code == 403
    cross = await client.post(
        "/settings/location",
        data={**data, "csrf": token},
        headers={"origin": "http://evil.example"},
    )
    assert cross.status_code == 403
    fetched = await client.post(
        "/settings/location",
        data={**data, "csrf": token},
        headers={"sec-fetch-site": "cross-site"},
    )
    assert fetched.status_code == 403
    # A sandboxed frame or a data: page on any site posts with this Origin, and over
    # plain HTTP to a LAN address no Sec-Fetch-Site comes with it.
    opaque = await client.post(
        "/settings/location",
        data={**data, "csrf": token},
        headers={"origin": "null"},
    )
    assert opaque.status_code == 403
    assert saved(data_dir) == before
    assert ui.restarts == []  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_a_form_posted_as_a_browser_posts_it_is_taken(data_dir: Path) -> None:
    # Over plain HTTP to a LAN address, Chromium sends the page's Origin and no
    # Sec-Fetch-Site.
    async with client_for(ui_for(data_dir)) as client:
        token = csrf_of(await client.get("/setup"))
        response = await client.post(
            "/setup",
            data={"csrf": token, "code": CODE, "password": PASSWORD, "again": PASSWORD},
            headers={"origin": "http://stormhook.test"},
        )
    assert response.status_code == 303
    assert saved(data_dir)[1]["ui"]["password_hash"]


@pytest.mark.anyio
async def test_pages_carry_security_headers_and_cookies_are_strict(data_dir: Path) -> None:
    async with client_for(ui_for(data_dir)) as client:
        response = await client.get("/setup")
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["x-frame-options"] == "DENY"
    # Under no-referrer a browser posts every form with Origin: null, which the origin
    # check refuses, so no form could be sent. A test client cannot show that, since it
    # sends no Origin of its own, so the policy itself is pinned here.
    assert response.headers["referrer-policy"] == "same-origin"
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie


@pytest.mark.anyio
async def test_an_error_is_a_page_for_a_browser_and_json_for_anything_else(
    data_dir: Path,
) -> None:
    async with client_for(ui_for(data_dir)) as client:
        page = await client.get("/no-such-page", headers={"accept": "text/html"})
        assert page.status_code == 404 and "There is no such page." in page.text
        assert (await client.get("/no-such-page")).json() == {"detail": "Not Found"}


@pytest.mark.anyio
async def test_the_api_documentation_pages_are_gone(data_dir: Path) -> None:
    async with client_for(ui_for(data_dir)) as client:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert (await client.get(path)).status_code == 404


@pytest.mark.anyio
async def test_health_and_static_files_need_no_login(data_dir: Path) -> None:
    async with client_for(ui_for(data_dir)) as client:
        assert (await client.get("/health")).status_code == 200
        script = await client.get("/static/htmx.min.js")
        assert script.status_code == 200 and len(script.content) == 52_182


@pytest.mark.anyio
async def test_every_page_names_the_icon_and_it_is_served(data_dir: Path) -> None:
    async with client_for(ui_for(data_dir)) as client:
        page = (await client.get("/setup")).text
        assert '<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">' in page
        icon = await client.get("/static/favicon.svg")
        assert icon.status_code == 200
        assert icon.headers["content-type"].startswith("image/svg+xml")
        assert icon.content.startswith(b"<svg")


# Settings


@pytest.mark.anyio
async def test_the_location_and_contact_are_saved_to_secrets_and_restart(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, ui = session
    response = await client.post(
        "/settings/location",
        data={"csrf": token, "latitude": "35.25", "longitude": "-97.5", "contact": "a@example.com"},
    )
    assert response.status_code == 200
    assert 'data-boot="first"' in response.text
    # Back to the page the form was on, not to the address it posted to.
    assert 'data-next="/settings"' in response.text
    cfg, secrets = saved(data_dir)
    assert secrets["location"] == {"latitude": 35.25, "longitude": -97.5}
    assert secrets["contact"] == {"email": "a@example.com"}
    assert secrets["targets"]["ha"]["url"] == TARGET_URL
    assert "location" not in cfg
    assert await restarted(ui) == [1]


@pytest.mark.anyio
async def test_a_value_the_loader_would_refuse_is_not_saved(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, ui = session
    before = saved(data_dir)
    response = await client.post(
        "/settings/location",
        data={"csrf": token, "latitude": "135", "longitude": "-97", "contact": "nope"},
    )
    assert response.status_code == 400
    found = problems_in(response)
    assert any(p.startswith("location.latitude:") for p in found)
    assert any(p.startswith("contact.email:") for p in found)
    assert saved(data_dir) == before
    assert ui.restarts == []  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_the_smtp_password_is_never_shown_and_a_blank_one_keeps_it(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    form = {
        "csrf": token,
        "smtp_host": "smtp.example.com",
        "smtp_port": "587",
        "security": "starttls",
        "to": "to@example.com",
        "from": "from@example.com",
        "username": "user@example.com",
        "password": "smtp-secret-value",
    }
    assert (await client.post("/settings/email", data=form)).status_code == 200
    assert (await client.post("/settings/email", data={**form, "password": ""})).status_code == 200
    cfg, secrets = saved(data_dir)
    assert cfg["email"]["smtp_host"] == "smtp.example.com"
    assert secrets["email"]["password"] == "smtp-secret-value"
    page = (await client.get("/settings")).text
    assert "smtp-secret-value" not in page
    assert "Saved; leave blank to keep it" in page
    off = await client.post("/settings/email", data={"csrf": token, "off": "1"})
    assert off.status_code == 200
    cfg, secrets = saved(data_dir)
    assert "email" not in cfg and "email" not in secrets


@pytest.mark.anyio
async def test_callbacks_units_and_staleness_are_saved(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    response = await client.post(
        "/settings/general",
        data={
            "csrf": token,
            "base_url": BASE_URL,
            "timeout_seconds": "120",
            "temperature": "C",
            "speed": "kt",
            "length": "mm",
            "nws_alerts_minutes": "5",
            "nws_forecast_minutes": "200",
            "spc_outlook_minutes": "100",
            "spc_md_minutes": "40",
        },
    )
    assert response.status_code == 200
    cfg = saved(data_dir)[0]
    assert cfg["callbacks"] == {"base_url": BASE_URL, "timeout_seconds": 120}
    assert cfg["units"] == {"temperature": "C", "speed": "kt", "length": "mm"}
    assert cfg["staleness"]["nws_alerts_minutes"] == 5


@pytest.mark.anyio
async def test_clearing_the_callback_address_is_refused_while_a_trigger_needs_it(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, token, _ = session
    response = await client.post(
        "/settings/general",
        data={"csrf": token, "base_url": "", "temperature": "F", "speed": "mph", "length": "in"},
    )
    assert response.status_code == 400
    assert any("base_url or [mqtt] is required" in p for p in problems_in(response))


# Targets


@pytest.mark.anyio
async def test_a_target_url_is_masked_on_every_page(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, _ = session
    for path in ("/", "/settings", "/targets", "/triggers", "/triggers/tornado/edit", "/history"):
        page = (await client.get(path)).text
        assert "made-up-webhook-id" not in page, path
    assert "http://192.0.2.20:8123/…wxyz" in (await client.get("/targets")).text


def test_masking_keeps_only_the_scheme_host_port_and_last_four() -> None:
    assert forms.mask_url(TARGET_URL) == "http://192.0.2.20:8123/…wxyz"
    assert forms.mask_url("https://example.com") == "https://example.com"


@pytest.mark.anyio
async def test_adding_and_renaming_a_target(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    new = "http://192.0.2.20:8123/api/webhook/another-made-up-id"
    await client.post("/targets", data={"csrf": token, "name": "Two", "url": new})
    await client.post(
        "/targets", data={"csrf": token, "id": "ha", "name": "Renamed", "url": "", "existing": "1"}
    )
    cfg, secrets = saved(data_dir)
    # A new target's id comes from its name; an old one keeps its id under any name.
    assert {t["id"]: t["name"] for t in cfg["targets"]} == {"ha": "Renamed", "two": "Two"}
    assert secrets["targets"] == {"ha": {"url": TARGET_URL}, "two": {"url": new}}


@pytest.mark.parametrize(
    ("name", "taken", "made"),
    [
        ("Home Assistant: tornado automation", set(), "home-assistant-tornado-automation"),
        ("  Café n° 2! ", set(), "cafe-n-2"),
        ("Phone", {"phone", "phone-2"}, "phone-3"),
        ("警報", set(), "target"),
        ("警報", {"target"}, "target-2"),
        ("x" * 200, {"x" * 50}, "x" * 50 + "-2"),
    ],
)
def test_a_targets_id_is_made_from_its_name(name: str, taken: set[str], made: str) -> None:
    assert forms.target_id(name, taken) == made
    config.Target(id=made, name=name)


@pytest.mark.anyio
async def test_no_two_targets_can_be_given_one_name(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    url = "http://192.0.2.20:8123/api/webhook/another-made-up-id"
    await client.post("/targets", data={"csrf": token, "name": "Two", "url": url})
    before = saved(data_dir)
    said = "Another target is already called"
    for data in ({"name": " two ", "url": url}, {"id": "ha", "existing": "1", "name": "TWO"}):
        response = await client.post("/targets", data={"csrf": token, **data})
        assert response.status_code == 400
        assert any(said in p for p in problems_in(response)), problems_in(response)
    assert saved(data_dir) == before


@pytest.mark.anyio
async def test_a_target_that_shares_its_name_already_can_still_get_a_new_url(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    # Written by hand: the file may hold two of one name, and has always been taken.
    written = saved(data_dir)[0]
    written["targets"].append({"id": "twin", "name": "Home Assistant"})
    (data_dir / config.CONFIG_FILE).write_text(tomli_w.dumps(written), encoding="utf-8")
    names = {t["id"]: t["name"] for t in saved(data_dir)[0]["targets"]}
    assert names["ha"] == names["twin"]
    url = "http://192.0.2.20:8123/api/webhook/another-made-up-id"
    form = {"csrf": token, "id": "twin", "existing": "1", "name": names["twin"], "url": url}
    response = await client.post("/targets", data=form)
    assert response.status_code == 200, problems_in(response)
    assert saved(data_dir)[1]["targets"]["twin"] == {"url": url}


@pytest.mark.anyio
async def test_each_url_box_says_that_it_ends_in_the_automations_webhook_id(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, _ = session
    page = (await client.get("/targets")).text
    # One box to add a target, and one to change the target there is.
    boxes = re.findall(r'<input name="url"[^>]*>', page)
    assert len(boxes) == 2
    for box in boxes:
        described = re.search(r'aria-describedby="([^"]+)"', box)
        assert described, box
        hint = re.search(rf'<p class="hint" id="{described[1]}">(.*?)</p>', page, re.S)
        assert hint, box
        assert "<strong>Webhook ID</strong>" in hint[1]
        assert "/api/webhook/<strong>your-webhook-id</strong>" in hint[1]


@pytest.mark.anyio
async def test_each_url_box_has_a_button_that_makes_a_webhook_id(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, _ = session
    for path, boxes in (("/targets", 2), ("/triggers/new", 1), ("/triggers/tornado/edit", 1)):
        page = (await client.get(path)).text
        makers = re.findall(r'<div class="webhook-id" data-url="([^"]+)" data-base="([^"]*)"', page)
        assert len(makers) == boxes, path
        for box, base in makers:
            assert re.search(rf'<input name="(url|new_target_url)" id="{box}"', page), path
            # Where the target there is reaches Home Assistant, and nothing past that.
            assert base == "http://192.0.2.20:8123"
        assert '<script src="/static/webhook_id.js" defer></script>' in page
        # Made in the browser, and part of no form: only the URL is sent.
        assert not re.search(r"<input name=[^>]*readonly", page)
    assert (await client.get("/static/webhook_id.js")).status_code == 200


@pytest.mark.anyio
async def test_a_new_webhook_id_leaves_a_target_at_the_home_assistant_it_has(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, token, _ = session
    # One at another Home Assistant than most, and one that is not Home Assistant's.
    for name, url in (
        ("Second", "http://192.0.2.20:8123/api/webhook/another-made-up-id"),
        ("Cabin", "https://cabin.example.com/api/webhook/a-third-made-up-id"),
        ("Hook", "https://hooks.example.com/services/made-up"),
    ):
        added = await client.post("/targets", data={"csrf": token, "name": name, "url": url})
        assert added.status_code == 200
    page = (await client.get("/targets")).text
    bases = dict(
        re.findall(r'<div class="webhook-id" data-url="([^"]+)" data-base="([^"]*)"', page)
    )
    most = "http://192.0.2.20:8123"
    # The URL's box is out of sight there, so the address is the form's alone to get right.
    assert bases == {
        "new-url": most,
        "new-url-of-ha": most,
        "new-url-of-second": most,
        "new-url-of-cabin": "https://cabin.example.com",
        "new-url-of-hook": "",
    }


@pytest.mark.parametrize(
    ("urls", "address"),
    [
        ([], ""),
        (["http://192.0.2.20:8123/api/webhook/made-up"], "http://192.0.2.20:8123"),
        (["https://ha.example.com/api/webhook/made-up"], "https://ha.example.com"),
        (["http://[2001:db8::5]:8123/api/webhook/made-up"], "http://[2001:db8::5]:8123"),
        # A login in a URL is a secret too.
        (["https://me:made-up@ha.example.com/api/webhook/made-up"], ""),
        # Not Home Assistant's.
        (["https://hooks.example.com/services/made-up"], ""),
        (["http://[bad/api/webhook/made-up"], ""),
        (
            [
                "http://192.0.2.9:8123/api/webhook/made-up",
                "http://192.0.2.20:8123/api/webhook/one",
                "http://192.0.2.20:8123/api/webhook/two",
            ],
            "http://192.0.2.20:8123",
        ),
    ],
)
def test_home_assistants_address_comes_from_the_targets_there_are(
    urls: list[str], address: str
) -> None:
    assert forms.home_assistant_address(urls) == address


@pytest.mark.anyio
async def test_a_saved_webhook_id_is_shown_only_when_asked_for(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, token, _ = session
    page = (await client.get("/targets")).text
    assert "made-up-webhook-id" not in page
    assert 'hx-post="/targets/ha/webhook-id"' in page
    shown = await client.post("/targets/ha/webhook-id", data={"csrf": token})
    assert shown.status_code == 200
    # The ID to paste, and not the URL around it.
    assert re.search(r'<input[^>]* value="made-up-webhook-id-wxyz"', shown.text)
    assert "192.0.2.20" not in shown.text
    assert shown.headers["cache-control"] == "no-store"
    # Nothing a link or a page elsewhere can ask for.
    assert (await client.get("/targets/ha/webhook-id")).status_code == 405
    assert (await client.post("/targets/ha/webhook-id", data={"csrf": "x"})).status_code == 403
    gone = await client.post("/targets/gone/webhook-id", data={"csrf": token})
    assert gone.status_code == 404


@pytest.mark.anyio
async def test_a_webhook_id_is_shown_to_nobody_who_is_not_signed_in(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, token, _ = session
    await client.post("/logout", data={"csrf": token})
    page = await client.get("/login")
    found = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert found
    asked = await client.post("/targets/ha/webhook-id", data={"csrf": found[1]})
    assert asked.status_code == 403
    assert "made-up-webhook-id" not in asked.text


@pytest.mark.parametrize(
    ("url", "found"),
    [
        (TARGET_URL, "made-up-webhook-id-wxyz"),
        ("https://ha.example.com/api/webhook/a%20b/", "a b"),
        ("https://hooks.example.com/services/made-up", None),
        ("http://192.0.2.20:8123/api/webhook/", None),
    ],
)
def test_the_webhook_id_in_a_url(url: str, found: str | None) -> None:
    assert forms.webhook_id(url) == found


@pytest.mark.anyio
async def test_a_target_that_is_not_home_assistants_offers_no_webhook_id(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, token, _ = session
    url = "https://hooks.example.com/services/made-up-secret"
    await client.post("/targets", data={"csrf": token, "name": "Other", "url": url})
    assert 'hx-post="/targets/other/webhook-id"' not in (await client.get("/targets")).text
    asked = await client.post("/targets/other/webhook-id", data={"csrf": token})
    assert asked.status_code == 404
    assert "made-up-secret" not in asked.text


@pytest.mark.anyio
async def test_the_form_to_add_a_target_is_closed_until_it_is_used(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, token, _ = session
    page = (await client.get("/targets")).text
    assert re.search(r'<details id="add-target"[^>]*>', page)
    assert not re.search(r"<details[^>]* open", page)
    # Open again after a mistake, and only the one the mistake was in.
    wrong = await client.post("/targets", data={"csrf": token, "name": "Two", "url": ""})
    assert re.findall(r"<details[^>]* open>", wrong.text) == ['<details id="add-target" open>']
    form = {"csrf": token, "id": "ha", "existing": "1", "name": "HA", "url": "nonsense"}
    wrong = await client.post("/targets", data=form)
    assert re.findall(r"<details[^>]* open>", wrong.text) == ['<details id="change-ha" open>']
    assert 'name="name" value="HA"' in wrong.text


@pytest.mark.anyio
async def test_each_page_says_first_what_it_is_about(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, _ = session
    for path, start in (("/triggers", "A trigger is"), ("/targets", "A target is")):
        page = (await client.get(path)).text
        said = re.search(r"</h1>\s*<p class=\"intro\">(.*?)</p>", page, re.S)
        assert said, path
        assert said[1].startswith(start)
        # Short enough that it is read.
        assert len(re.sub(r"<[^>]+>", "", said[1])) < 200


@pytest.mark.anyio
async def test_the_url_a_target_lost_with_a_mistake_is_said_to_be_gone(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, token, _ = session
    said = "The URL was not kept."
    assert said not in (await client.get("/targets")).text
    form = {"csrf": token, "name": "home assistant", "url": NEW_URL}
    wrong = (await client.post("/targets", data=form)).text
    assert wrong.count(said) == 1
    assert "5678" not in wrong
    # The box is left to see, as well as the button, for a URL that was typed.
    assert re.findall(r'data-url="([^"]+)"[^>]* data-shown', wrong) == ["new-url"]
    # With none typed, none was lost.
    form = {"csrf": token, "name": "Two", "url": ""}
    assert said not in (await client.post("/targets", data=form)).text


@pytest.mark.anyio
async def test_a_url_box_is_there_to_type_in_where_the_page_cannot_make_one(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, _ = session
    for path in ("/targets", "/triggers/new", "/triggers/tornado/edit"):
        page = (await client.get(path)).text
        for box in re.findall(r'data-url="([^"]+)"', page):
            # The script hides the box, so without the script it is there.
            part = re.search(rf'<div class="stack" id="part-of-{box}">(.*?)</div>', page, re.S)
            assert part, path
            assert f'id="{box}"' in part[1] and "your-webhook-id" in part[1]
        assert page.count("data-by-hand") == page.count('class="webhook-id"')


@pytest.mark.anyio
async def test_a_target_is_deleted_only_after_a_question(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    await client.post("/targets", data={"csrf": token, "name": "Two <b>", "url": NEW_URL})
    page = (await client.get("/targets")).text
    (spare,) = [t["id"] for t in saved(data_dir)[0]["targets"] if t["id"] != "ha"]
    assert re.search(rf'<button type="button"[^>]* data-open="delete-{spare}" hidden>Delete<', page)
    dialog = re.search(rf'<dialog id="delete-{spare}".*?</dialog>', page, re.S)
    assert dialog
    assert "Delete the target Two &lt;b&gt;?" in dialog[0]
    assert f'action="/targets/{spare}/delete"' in dialog[0]
    assert '<script src="/static/dialog.js" defer></script>' in page
    outside = re.sub(r"<dialog.*?</dialog>", "", page, flags=re.S)
    assert "/delete" not in outside
    assert "Remove" not in page
    # One in use says why it has no such button.
    assert 'data-open="delete-ha"' not in page
    assert "To delete this target, first give its triggers another one." in page
    assert (await client.post(f"/targets/{spare}/delete", data={"csrf": token})).status_code == 200
    assert [t["id"] for t in saved(data_dir)[0]["targets"]] == ["ha"]


@pytest.mark.anyio
async def test_the_only_id_the_pages_ask_for_a_target_is_the_webhook_id(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, _ = session
    page = (await client.get("/targets")).text
    assert not re.search(r'<input name="id"', page)
    assert '<span class="muted">ha</span>' not in page
    assert "target_id" not in (await client.get("/triggers/new")).text


@pytest.mark.anyio
async def test_a_new_target_needs_a_url_and_a_used_one_cannot_be_deleted(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    before = saved(data_dir)
    missing = await client.post("/targets", data={"csrf": token, "name": "X", "url": ""})
    assert missing.status_code == 400
    used = await client.post("/targets/ha/delete", data={"csrf": token})
    assert used.status_code == 400
    assert any("Tornado warning" in p for p in problems_in(used))
    assert saved(data_dir) == before


# Triggers


def trigger_form(token: str, kind: str, trigger_id: str, **fields: str) -> dict[str, str]:
    """Return a trigger's form. A new trigger gets ``trigger_id`` as its id from its name."""
    return {
        "csrf": token,
        "kind": kind,
        "name": trigger_id.replace("-", " ").capitalize(),
        **({"id": trigger_id} if "existing" in fields else {}),
        "enabled": "1",
        "target": "ha",
        "report_started": "1",
        "report_ended": "1",
        **fields,
    }


NEW_URL = "http://192.0.2.20:8123/api/webhook/a-second-made-up-id-5678"
NEW_TARGET = {
    "new_target_name": "Second automation",
    "new_target_url": NEW_URL,
}


@pytest.mark.anyio
async def test_a_new_target_on_a_triggers_page_says_that_it_takes_the_others_place(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, _, _ = session
    edit = (await client.get("/triggers/tornado/edit")).text
    assert "<summary>Replace it with a new target</summary>" in edit
    assert "takes the place of <strong>Home Assistant</strong>" in edit
    new = (await client.get("/triggers/new")).text
    assert "<summary>Use a new target instead</summary>" in new
    assert "takes the place of" not in new
    # With none yet there is nothing to replace, and nothing to open first.
    written = tomllib.loads((data_dir / config.CONFIG_FILE).read_text(encoding="utf-8"))
    (data_dir / config.CONFIG_FILE).write_text(
        tomli_w.dumps(written | {"targets": [], "triggers": []}), encoding="utf-8"
    )
    first = (await client.get("/triggers/new")).text
    assert '<div id="new-target"' in first
    assert "instead" not in re.sub(r"<[^>]+>", "", first)


@pytest.mark.anyio
async def test_a_target_added_on_a_triggers_page_is_saved_with_it_and_used(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    for path in ("/triggers/new", "/triggers/tornado/edit"):
        page = (await client.get(path)).text
        for name in NEW_TARGET:
            assert f'name="{name}"' in page, path
        assert "/api/webhook/<strong>your-webhook-id</strong>" in page
    form = trigger_form(token, "nws.alerts", "two", events="Flood Watch", **NEW_TARGET)
    response = await client.post("/triggers", data=form)
    assert response.status_code == 200, problems_in(response)
    cfg, secrets = saved(data_dir)
    assert next(t for t in cfg["triggers"] if t["id"] == "two")["target"] == "second-automation"
    assert {t["id"]: t["name"] for t in cfg["targets"]}["second-automation"] == "Second automation"
    assert secrets["targets"] == {"ha": {"url": TARGET_URL}, "second-automation": {"url": NEW_URL}}
    config.load(data_dir)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"new_target_url": ""}, "The new target needs a URL."),
        ({"new_target_name": " "}, "The new target needs a name."),
        ({"new_target_name": "HOME assistant"}, "Another target is already called"),
        ({"new_target_url": "made-up-key"}, "url"),
        ({"events": ""}, "Choose at least one NWS event."),
    ],
)
async def test_a_mistake_beside_a_new_target_saves_nothing_and_keeps_the_rest(
    session: tuple[httpx2.AsyncClient, str, UiContext],
    data_dir: Path,
    changes: dict[str, str],
    problem: str,
) -> None:
    client, token, _ = session
    before = saved(data_dir)
    fields = {"events": "Flood Watch", **NEW_TARGET, **changes}
    response = await client.post(
        "/triggers", data=trigger_form(token, "nws.alerts", "two", **fields)
    )
    assert response.status_code == 400
    assert any(problem in html.unescape(p) for p in problems_in(response)), problems_in(response)
    assert saved(data_dir) == before
    page = response.text
    assert 'value="Two"' in page
    assert ticked(page) == ([fields["events"]] if fields["events"] else [])
    # The part of the form that holds the new target is open, with what was typed but
    # its URL, which no page shows again.
    assert re.search(r'<details id="new-target"[^>]* open>', page)
    if name := fields["new_target_name"].strip():
        assert f'value="{name}"' in page
    assert "5678" not in page and "made-up-key" not in page
    assert ("The URL was not kept." in page) == bool(fields["new_target_url"])


@pytest.mark.anyio
async def test_a_first_trigger_can_be_set_up_with_its_target_at_once(tmp_path: Path) -> None:
    ui = ui_for(tmp_path)
    async for client, token in signed_in(ui):
        page = (await client.get("/triggers/new")).text
        assert '<div id="new-target"' in page
        assert '<select name="target"' not in page
        form = trigger_form(token, "nws.alerts", "two", events="Flood Watch", **NEW_TARGET)
        del form["target"]
        response = await client.post("/triggers", data=form)
        assert response.status_code == 200, problems_in(response)
    assert [t["target"] for t in saved(tmp_path)[0]["triggers"]] == ["second-automation"]


def ticked(page: str) -> list[str]:
    """Return the NWS event names whose boxes are ticked, in the page's order."""
    boxes = re.findall(r'<input type="checkbox" name="events" value="([^"]*)"([^>]*)>', page)
    return [html.unescape(name) for name, rest in boxes if "checked" in rest]


def offered(page: str) -> list[str]:
    """Return every NWS event name the page has a box for."""
    boxes = re.findall(r'<input type="checkbox" name="events" value="([^"]*)"', page)
    return [html.unescape(name) for name in boxes]


@pytest.mark.anyio
async def test_a_new_alert_trigger_offers_each_event_name_once_with_none_ticked(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, _ = session
    page = (await client.get("/triggers/new?kind=nws.alerts")).text
    assert sorted(offered(page)) == sorted(events.NAMES)
    assert len(offered(page)) == len(set(offered(page)))
    assert ticked(page) == []
    assert set(events.COMMON) < set(events.NAMES)


@pytest.mark.anyio
async def test_several_ticked_names_and_typed_ones_are_saved_as_one_list(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    form: dict[str, Any] = trigger_form(token, "nws.alerts", "several")
    # Two boxes, then the text box below them, one of whose names is ticked already.
    form["events"] = [
        "Flood Watch",
        "Tornado Warning",
        "Invented Event Warning\r\n\r\n flood watch \r\n",
    ]
    response = await client.post("/triggers", data=form)
    assert response.status_code == 200, problems_in(response)
    trigger = next(t for t in saved(data_dir)[0]["triggers"] if t["id"] == "several")
    assert trigger["events"] == ["Flood Watch", "Tornado Warning", "Invented Event Warning"]


@pytest.mark.anyio
async def test_saved_event_names_come_back_ticked_as_they_were_spelled(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    names = ["Invented <Event> Warning", "flood watch", "Tornado Warning"]
    form: dict[str, Any] = trigger_form(token, "nws.alerts", "kept", events="\n".join(names))
    assert (await client.post("/triggers", data=form)).status_code == 200
    page = (await client.get("/triggers/kept/edit")).text
    assert ticked(page) == names
    # Not offered again in the list's own spelling, which would save it twice.
    assert "Flood Watch" not in offered(page)

    form |= {"id": "kept", "existing": "1", "events": ticked(page)}
    assert (await client.post("/triggers", data=form)).status_code == 200
    trigger = next(t for t in saved(data_dir)[0]["triggers"] if t["id"] == "kept")
    assert trigger["events"] == names


@pytest.mark.anyio
async def test_an_alert_trigger_needs_an_event_and_a_refused_form_keeps_its_ticks(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    before = saved(data_dir)
    none = await client.post("/triggers", data=trigger_form(token, "nws.alerts", "x", events=""))
    assert none.status_code == 400
    assert problems_in(none) == ["Choose at least one NWS event."]

    form: dict[str, Any] = trigger_form(token, "nws.alerts", "x", target="gone")
    form["events"] = ["Flood Watch", "Invented Event Warning"]
    refused = await client.post("/triggers", data=form)
    assert refused.status_code == 400
    assert ticked(refused.text) == ["Flood Watch", "Invented Event Warning"]
    assert saved(data_dir) == before


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("kind", "fields", "expected"),
    [
        (
            "nws.alerts",
            {"events": "Flash Flood Warning\n\nFlood Warning\n"},
            {
                "source": "nws.alerts",
                "events": ["Flash Flood Warning", "Flood Warning"],
            },
        ),
        (
            "nws.forecast",
            {
                "metric": "min_temperature",
                "direction": "below",
                "threshold": "32",
                "unit": "F",
                "within_hours": "24",
            },
            {"source": "nws.forecast", "below": 32.0, "unit": "F", "within_hours": 24},
        ),
        (
            "spc.categorical",
            {"day": "day_after_tomorrow", "at_least": "MDT"},
            {
                "product": "categorical",
                "day": "day_after_tomorrow",
                "at_least": "MDT",
            },
        ),
        (
            "spc.probability",
            {
                "product": "hail",
                "day": "today",
                "at_least_percent": "30",
                "require_conditional_intensity": "1",
            },
            {"product": "hail", "at_least_percent": 30, "require_conditional_intensity": True},
        ),
        (
            "spc.md",
            {"min_watch_probability_percent": "40"},
            {
                "source": "spc.md",
                "min_watch_probability_percent": 40,
            },
        ),
        ("spc.md", {"min_watch_probability_percent": ""}, {"source": "spc.md"}),
    ],
)
async def test_each_kind_of_trigger_is_saved_as_the_loader_reads_it(
    session: tuple[httpx2.AsyncClient, str, UiContext],
    data_dir: Path,
    kind: str,
    fields: dict[str, str],
    expected: dict[str, Any],
) -> None:
    client, token, _ = session
    response = await client.post("/triggers", data=trigger_form(token, kind, "new-one", **fields))
    assert response.status_code == 200, problems_in(response)
    saved_trigger = next(t for t in saved(data_dir)[0]["triggers"] if t["id"] == "new-one")
    assert saved_trigger.items() >= expected.items()
    assert saved_trigger["report"] == ["started", "ended"]
    config.load(data_dir)
    page = await client.get("/triggers/new-one/edit")
    assert page.status_code == 200
    assert 'name="existing" value="1"' in page.text


@pytest.mark.anyio
async def test_a_trigger_the_loader_would_refuse_is_shown_again_with_why(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    before = saved(data_dir)
    response = await client.post(
        "/triggers",
        data=trigger_form(
            token,
            "spc.probability",
            "p",
            product="wind",
            day="day_after_tomorrow",
            at_least_percent="lots",
        ),
    )
    assert response.status_code == 400
    found = problems_in(response)
    assert "day: SPC publishes no single-hazard probability for Day 3" in found
    assert any(p.startswith("at_least_percent:") for p in found)
    assert 'value="lots"' in response.text
    assert saved(data_dir) == before


HAIL_TOO = {
    "product": "tornado",
    "day": "tomorrow",
    "at_least_percent": "2",
    "or_1_product": "hail",
    "or_1_day": "tomorrow",
    "or_1_at_least_percent": "10",
    # Left empty, as the page sends one that is not used.
    "or_2_product": "tornado",
    "or_2_day": "today",
    "or_2_at_least_percent": "",
    "or_3_product": "wind",
    "or_3_day": "today",
    "or_3_at_least_percent": "15",
    "or_3_require_conditional_intensity": "1",
}


def filled(page: str, name: str) -> str | None:
    """Return what one of a page's text boxes holds."""
    found = re.search(rf'<input name="{name}"[^>]* value="([^"]*)"', page)
    return found[1] if found else None


@pytest.mark.anyio
async def test_a_triggers_other_conditions_are_saved_with_it_and_shown_again(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    form = trigger_form(token, "spc.probability", "severe", **HAIL_TOO)
    response = await client.post("/triggers", data=form)
    assert response.status_code == 200, problems_in(response)
    trigger = next(t for t in saved(data_dir)[0]["triggers"] if t["id"] == "severe")
    assert trigger["or"] == [
        {
            "product": "hail",
            "day": "tomorrow",
            "at_least_percent": 10,
            "require_conditional_intensity": False,
        },
        {
            "product": "wind",
            "day": "today",
            "at_least_percent": 15,
            "require_conditional_intensity": True,
        },
    ]
    config.load(data_dir)
    page = (await client.get("/triggers/severe/edit")).text
    # Each is there to change, with the empty ones after them.
    assert filled(page, "at_least_percent") == "2"
    assert [filled(page, f"or_{i}_at_least_percent") for i in range(1, 6)] == [
        "10",
        "15",
        "",
        "",
        "",
    ]
    assert filled(page, "or_6_at_least_percent") is None
    assert re.search(r'name="or_2_product">.*?<option value="wind" selected>', page, re.S)
    assert re.search(r'name="or_2_require_conditional_intensity" value="1" checked', page)
    assert not re.search(r'name="or_1_require_conditional_intensity" value="1" checked', page)
    assert '<script src="/static/others.js" defer></script>' in page
    listed = (await client.get("/triggers")).text
    assert "Tornado 2% or higher, tomorrow; or hail 10% or higher, tomorrow; or wind 15%" in listed


@pytest.mark.anyio
async def test_emptying_a_triggers_other_conditions_takes_them_away(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    form = trigger_form(token, "spc.probability", "severe", **HAIL_TOO)
    assert (await client.post("/triggers", data=form)).status_code == 200
    emptied = {k: "" if re.fullmatch(r"or_\d_at_least_percent", k) else v for k, v in form.items()}
    response = await client.post("/triggers", data=emptied | {"id": "severe", "existing": "1"})
    assert response.status_code == 200, problems_in(response)
    trigger = next(t for t in saved(data_dir)[0]["triggers"] if t["id"] == "severe")
    assert "or" not in trigger
    assert trigger["product"] == "tornado" and trigger["at_least_percent"] == 2


@pytest.mark.anyio
async def test_a_mistake_in_another_condition_is_named_and_saves_nothing(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    before = saved(data_dir)
    form = trigger_form(token, "spc.probability", "severe", **HAIL_TOO)
    response = await client.post("/triggers", data=form | {"or_3_at_least_percent": "lots"})
    assert response.status_code == 400
    assert any(p.startswith("or.at_least_percent:") for p in problems_in(response))
    assert saved(data_dir) == before
    # What was typed is still there to put right, each where it was.
    assert filled(response.text, "or_1_at_least_percent") == "10"
    assert filled(response.text, "or_3_at_least_percent") == "lots"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("kind", "fields", "others"),
    [
        (
            "spc.categorical",
            {"day": "tomorrow", "at_least": "ENH", "or_1_day": "today", "or_1_at_least": "SLGT"}
            # One the page left at "Not used".
            | {"or_2_day": "today", "or_2_at_least": ""},
            [{"day": "today", "at_least": "SLGT"}],
        ),
        (
            "nws.forecast",
            {
                "metric": "min_temperature",
                "direction": "below",
                "threshold": "32",
                "unit": "F",
                "within_hours": "24",
                "or_1_metric": "max_temperature",
                "or_1_direction": "above",
                "or_1_threshold": "95.5",
                "or_1_within_hours": "48",
                "or_2_metric": "min_temperature",
                "or_2_direction": "below",
                "or_2_threshold": "",
                "or_2_within_hours": "",
            },
            [{"metric": "max_temperature", "above": 95.5, "within_hours": 48}],
        ),
    ],
)
async def test_the_forecast_and_the_categorical_outlook_take_other_conditions_too(
    session: tuple[httpx2.AsyncClient, str, UiContext],
    data_dir: Path,
    kind: str,
    fields: dict[str, str],
    others: list[dict[str, Any]],
) -> None:
    client, token, _ = session
    response = await client.post("/triggers", data=trigger_form(token, kind, "more", **fields))
    assert response.status_code == 200, problems_in(response)
    trigger = next(t for t in saved(data_dir)[0]["triggers"] if t["id"] == "more")
    assert trigger["or"] == others
    config.load(data_dir)
    page = (await client.get("/triggers/more/edit")).text
    assert page.count("data-other") == 5
    if kind == "nws.forecast":
        assert filled(page, "or_1_threshold") == "95.5"
        assert filled(page, "or_1_within_hours") == "48"
        assert re.search(r'name="or_1_direction">.*?<option value="above" selected>', page, re.S)
        assert filled(page, "or_2_threshold") == ""
    else:
        assert re.search(r'name="or_1_at_least">.*?<option value="SLGT" selected>', page, re.S)
        assert re.search(r'name="or_2_at_least">\s*<option value="" selected>', page)


@pytest.mark.anyio
async def test_a_forecast_condition_with_degrees_and_no_hours_is_refused(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    # Half filled in is a mistake, not one to leave out.
    client, token, _ = session
    form = trigger_form(
        token,
        "nws.forecast",
        "more",
        metric="min_temperature",
        direction="below",
        threshold="32",
        within_hours="24",
        or_1_metric="max_temperature",
        or_1_direction="above",
        or_1_threshold="95",
        or_1_within_hours="",
    )
    response = await client.post("/triggers", data=form)
    assert response.status_code == 400
    assert any(p.startswith("or.within_hours:") for p in problems_in(response))


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["nws.alerts", "spc.md"])
async def test_alerts_and_discussions_offer_no_other_conditions(
    session: tuple[httpx2.AsyncClient, str, UiContext], kind: str
) -> None:
    client, _, _ = session
    page = (await client.get(f"/triggers/new?kind={kind}")).text
    assert "data-other" not in page and "others.js" not in page


@pytest.mark.anyio
async def test_a_new_trigger_has_every_other_condition_empty(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, _ = session
    for kind, box in (("spc.probability", "at_least_percent"), ("nws.forecast", "threshold")):
        page = (await client.get(f"/triggers/new?kind={kind}")).text
        assert [filled(page, f"or_{i}_{box}") for i in range(1, 6)] == [""] * 5, kind
        # Only the trigger's own has to be filled in.
        assert len(re.findall(rf'<input name="(?:or_\d_)?{box}"[^>]* required', page)) == 1
    page = (await client.get("/triggers/new?kind=spc.categorical")).text
    assert len(re.findall(r'<option value="" selected>Not used</option>', page)) == 5


@pytest.mark.anyio
async def test_a_triggers_id_is_neither_shown_nor_typed(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, _ = session
    new = (await client.get("/triggers/new")).text
    assert 'name="id"' not in new
    listed = (await client.get("/triggers")).text
    changed = (await client.get("/triggers/tornado/edit")).text
    for page in (new, listed, changed):
        assert "ID: " not in page and "by its ID" not in page
        assert "<code>tornado</code>" not in page and "id-of-" not in page
    # Kept in the form that changes it, where nobody can type it.
    assert re.findall(r'<input[^>]*name="id"[^>]*>', changed) == [
        '<input type="hidden" name="id" value="tornado">'
    ]


@pytest.mark.anyio
async def test_the_targets_page_says_how_some_alerts_ring_and_others_do_not(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, _ = session
    page = " ".join((await client.get("/targets")).text.split())
    assert "make a second target with an automation of its own" in page


@pytest.mark.parametrize(
    ("name", "made"),
    [
        ("Tornado alert", "tornado-alert"),
        ("  TORNADO   Alert 2 ", "tornado-alert-2"),
        ("7", "7"),
        ("a" * 63, "a" * 63),
    ],
)
def test_a_triggers_id_is_its_name_in_lower_case_with_hyphens(name: str, made: str) -> None:
    clean = forms.trigger_name(name)
    assert forms.trigger_id(clean) == made
    # The same name written once more is the same.
    assert forms.trigger_name(clean) == clean


@pytest.mark.parametrize(
    "name", ["", "  ", "Tornado-alert", "Tornado (home)", "Tormenta eléctrica", "a" * 64, "a\tb"]
)
def test_a_triggers_name_is_letters_digits_and_spaces(name: str) -> None:
    with pytest.raises(forms.FormError):
        forms.trigger_name(name)


@pytest.mark.anyio
async def test_a_new_triggers_id_is_made_from_its_name_and_stays(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    # An id in the form of a new trigger is nobody's to choose.
    new = trigger_form(token, "spc.md", "any") | {"name": " Night  storms ", "id": "tornado"}
    assert (await client.post("/triggers", data=new)).status_code == 200
    names = {t["id"]: t["name"] for t in saved(data_dir)[0]["triggers"]}
    assert names["night-storms"] == "Night storms"
    assert names["tornado"] == "Tornado warning"
    renamed = trigger_form(token, "spc.md", "night-storms", existing="1") | {"name": "Late storms"}
    assert (await client.post("/triggers", data=renamed)).status_code == 200
    assert {t["id"]: t["name"] for t in saved(data_dir)[0]["triggers"]} == {
        **names,
        "night-storms": "Late storms",
    }


@pytest.mark.anyio
async def test_two_triggers_cannot_have_names_that_make_one_id(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    before = saved(data_dir)
    same = "Another trigger is already called Tornado warning. Give this one its own name."
    # The id of "Tornado warning" here is "tornado", as somebody typed it once.
    taken = (
        "The name Tornado goes with the ID tornado, which the trigger Tornado warning has."
        " Give this one another name."
    )
    for name, problem in ((" tornado  WARNING ", same), ("Tornado", taken)):
        for fields in ({}, {"existing": "1"}):
            form = trigger_form(token, "spc.md", "enhanced", **fields) | {"name": name}
            response = await client.post("/triggers", data=form)
            assert response.status_code == 400
            assert problems_in(response) == [problem]
    assert saved(data_dir) == before


@pytest.mark.anyio
async def test_a_trigger_keeps_the_name_it_has_and_a_new_one_has_to_be_plain(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    # As the pages before 0.3.0 saved them, or a file written by hand: any name, and here
    # one whose id would be the other trigger's.
    written = tomllib.loads((data_dir / config.CONFIG_FILE).read_text(encoding="utf-8"))
    names = {"tornado": "Mom's phone (tornado)", "enhanced": "Tornado"}
    for trigger in written["triggers"]:
        trigger["name"] = names[trigger["id"]]
    (data_dir / config.CONFIG_FILE).write_text(tomli_w.dumps(written), encoding="utf-8")
    config.load(data_dir)
    page = (await client.get("/triggers/tornado/edit")).text
    box = re.search(r'<input name="name"[^>]*>', page)
    # No pattern for the browser to refuse the saved name by.
    assert box and "pattern=" not in box[0]
    assert "It can keep the name it has." in page
    for trigger_id in names:
        # What it watches changes, and the name stays.
        form = trigger_form(token, "spc.md", trigger_id, existing="1")
        form["name"] = names[trigger_id]
        assert (await client.post("/triggers", data=form)).status_code == 200
    assert {t["id"]: t["name"] for t in saved(data_dir)[0]["triggers"]} == names
    form = trigger_form(token, "spc.md", "tornado", existing="1") | {"name": "Mom's phone"}
    refused = await client.post("/triggers", data=form)
    assert refused.status_code == 400
    assert any("letters A to Z, digits and spaces" in p for p in problems_in(refused))
    form["name"] = "Moms phone"
    assert (await client.post("/triggers", data=form)).status_code == 200
    assert {t["id"]: t["name"] for t in saved(data_dir)[0]["triggers"]} == names | {
        "tornado": "Moms phone"
    }
    # A plain name has the rule in the page again.
    box = re.search(r'<input name="name"[^>]*>', (await client.get("/triggers/tornado/edit")).text)
    assert box and 'pattern="[A-Za-z0-9 ]+"' in box[0]


@pytest.mark.anyio
async def test_a_trigger_is_deleted_from_the_list_once_a_dialog_has_asked(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, _ = session
    page = (await client.get("/triggers")).text
    assert '<script src="/static/dialog.js" defer></script>' in page
    assert (await client.get("/static/dialog.js")).status_code == 200
    for trigger, name in (("tornado", "Tornado warning"), ("enhanced", "Enhanced tomorrow")):
        # The button beside the others only opens the dialog, which is where the form is.
        assert re.search(rf'<button type="button"[^>]* data-open="delete-{trigger}"', page)
        dialog = re.search(rf'<dialog id="delete-{trigger}".*?</dialog>', page, re.S)
        assert dialog
        assert f"Delete the trigger {name}?" in dialog[0]
        assert "still ended at its target" in dialog[0]
        assert f'action="/triggers/{trigger}/delete"' in dialog[0]
    outside = re.sub(r"<dialog.*?</dialog>", "", page, flags=re.S)
    assert "/delete" not in outside
    assert "/delete" not in (await client.get("/triggers/tornado/edit")).text


@pytest.mark.anyio
async def test_editing_turning_off_and_removing_a_trigger(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, ui = session
    edit = trigger_form(token, "nws.alerts", "tornado", events="Tornado Warning", existing="1")
    edit["name"] = "Tornado warning at home"
    assert (await client.post("/triggers", data=edit)).status_code == 200
    names = {t["id"]: t["name"] for t in saved(data_dir)[0]["triggers"]}
    assert names["tornado"] == "Tornado warning at home"
    await client.post("/triggers/enhanced/enabled", data={"csrf": token, "enabled": "false"})
    assert (
        next(t for t in saved(data_dir)[0]["triggers"] if t["id"] == "enhanced")["enabled"] is False
    )
    await client.post("/triggers/enhanced/delete", data={"csrf": token})
    assert [t["id"] for t in saved(data_dir)[0]["triggers"]] == ["tornado"]
    assert len(await restarted(ui)) == 3


# Testing the email

# Invented, like every address here.
MAIL_FROM = "stormhook@mail.example.com"
MAIL_TO = "owner@example.com"


def smtp_server(host: str = "smtp.example.com") -> SmtpServer:
    return SmtpServer.model_validate({"smtp_host": host, "smtp_port": 587})


def email_account() -> EmailAccount:
    return EmailAccount.model_validate({"to": MAIL_TO, "from": MAIL_FROM})


class Outbox:
    """A send that records each message and its server, or raises ``error``."""

    def __init__(self, error: Exception | None = None, hold: threading.Event | None = None):
        """Record, or raise ``error``; wait for ``hold`` first if given."""
        self.error = error
        self.hold = hold
        self.sent: list[tuple[EmailMessage, SmtpServer]] = []

    def __call__(self, message: EmailMessage, server: SmtpServer, account: EmailAccount) -> None:
        if self.hold is not None:
            self.hold.wait(5)
        if self.error is not None:
            raise self.error
        self.sent.append((message, server))


@pytest.mark.anyio
async def test_an_email_test_sends_once_and_says_so() -> None:
    outbox = Outbox()
    test = EmailTest(send=outbox)
    assert test.state is None
    assert test.start(smtp_server(), email_account())
    assert test.state == "sending"
    await test.wait()
    assert test.state == "sent"
    assert test.message == "Sent. Check the inbox of the To address."
    ((message, _),) = outbox.sent
    assert message["Subject"] == "stormhook: test email"


@pytest.mark.anyio
async def test_a_second_email_test_waits_for_the_first() -> None:
    hold = threading.Event()
    outbox = Outbox(hold=hold)
    test = EmailTest(send=outbox)
    assert test.start(smtp_server(), email_account())
    assert not test.start(smtp_server(), email_account())
    hold.set()
    await test.wait()
    assert len(outbox.sent) == 1


@pytest.mark.anyio
async def test_a_failed_email_test_names_the_error_and_what_to_check() -> None:
    test = EmailTest(send=Outbox(smtplib.SMTPAuthenticationError(535, b"x")))
    test.start(smtp_server(), email_account())
    await test.wait()
    assert test.state == "failed"
    assert test.message == (
        "Not sent (SMTPAuthenticationError): the server refused the username or password."
    )


@pytest.mark.anyio
async def test_an_email_test_that_cannot_be_composed_ends_as_failed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*args: Any, **kwargs: Any) -> EmailMessage:
        raise ValueError(f"bad header for {MAIL_FROM}")

    monkeypatch.setattr("stormhook.mail.compose", broken)
    test = EmailTest(send=Outbox())
    test.start(smtp_server(), email_account())
    await test.wait()
    assert test.state == "failed"
    assert test.message == "Not sent (ValueError)."
    assert MAIL_FROM not in caplog.text


@pytest.mark.anyio
async def test_a_test_email_lost_to_a_restart_says_so(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, _ = session
    shown = (await client.get("/settings/email/test")).text
    assert "That test email is no longer remembered." in shown


def test_closing_does_not_wait_for_a_stalled_send() -> None:
    # A whole event loop, closed as a restart closes it: a send on the default
    # executor would hold that up until the send ended.
    hold = threading.Event()

    async def run() -> None:
        test = EmailTest(send=Outbox(hold=hold))
        test.start(smtp_server(), email_account())
        await asyncio.sleep(0.05)
        await test.aclose()

    loop = threading.Thread(target=lambda: asyncio.run(run()), daemon=True)
    loop.start()
    loop.join(2)
    try:
        assert not loop.is_alive()
    finally:
        hold.set()


def save_email(data_dir: Path, host: str = "smtp.example.com") -> None:
    # Added to the files as they stand, so a password set meanwhile is kept.
    (data_dir / config.CONFIG_FILE).write_text(
        CONFIG + f'\n[email]\nsmtp_host = "{host}"\n', encoding="utf-8"
    )
    secrets_file = data_dir / config.SECRETS_FILE
    text = secrets_file.read_text(encoding="utf-8")
    if "[email]" not in text:
        text += f'\n[email]\nto = "{MAIL_TO}"\nfrom = "{MAIL_FROM}"\n'
        secrets_file.write_text(text, encoding="utf-8")


@pytest.mark.anyio
async def test_the_email_test_button_shows_once_email_is_saved(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, _, _ = session
    assert ">Send a test email</button>" not in (await client.get("/settings")).text
    save_email(data_dir)
    page = (await client.get("/settings")).text
    assert ">Send a test email</button>" in page
    assert 'hx-params="csrf"' in page


@pytest.mark.anyio
async def test_the_test_email_uses_what_is_saved_now(data_dir: Path) -> None:
    outbox = Outbox()
    ui = ui_for(data_dir, email_test=EmailTest(send=outbox))
    save_email(data_dir, "smtp.example.com")
    async for client, token in signed_in(ui):
        await client.get("/settings")
        save_email(data_dir, "smtp2.example.com")
        response = await client.post("/settings/email/test", data={"csrf": token})
        assert response.status_code == 200
        await ui.email_test.wait()
    ((_, server),) = outbox.sent
    assert server.smtp_host == "smtp2.example.com"


@pytest.mark.anyio
async def test_a_test_email_without_email_saved_says_so(data_dir: Path) -> None:
    outbox = Outbox()
    ui = ui_for(data_dir, email_test=EmailTest(send=outbox))
    async for client, token in signed_in(ui):
        response = await client.post("/settings/email/test", data={"csrf": token})
    assert response.status_code == 200
    assert "Save the email settings first." in response.text
    assert outbox.sent == []


@pytest.mark.anyio
async def test_a_failed_test_email_names_no_address(
    data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    refused = smtplib.SMTPAuthenticationError(535, f"bad password for {MAIL_FROM}".encode())
    ui = ui_for(data_dir, email_test=EmailTest(send=Outbox(refused)))
    save_email(data_dir)
    async for client, token in signed_in(ui):
        await client.post("/settings/email/test", data={"csrf": token})
        await ui.email_test.wait()
        shown = (await client.get("/settings/email/test")).text
    assert "Not sent (SMTPAuthenticationError)" in shown
    assert MAIL_FROM not in shown
    assert MAIL_FROM not in caplog.text
    assert MAIL_TO not in shown + caplog.text


@pytest.mark.anyio
async def test_the_test_email_needs_a_session_and_its_token(data_dir: Path) -> None:
    outbox = Outbox()
    ui = ui_for(data_dir, email_test=EmailTest(send=outbox))
    save_email(data_dir)
    async with client_for(ui) as client:
        token = csrf_of(await client.get("/setup"))
        out = await client.post("/settings/email/test", data={"csrf": token})
        assert out.status_code == 403
        assert (await client.get("/settings/email/test")).status_code == 403
    async for client, _ in signed_in(ui):
        assert (await client.post("/settings/email/test", data={})).status_code == 403
    assert outbox.sent == []


# Testing a target


def test_every_kind_of_trigger_gets_a_sample_it_matches(data_dir: Path) -> None:
    settings = config.load(data_dir)
    triggers = [
        config.NwsForecastTrigger(
            id="f",
            name="F",
            target="ha",
            report=["started"],
            source="nws.forecast",
            metric="min_temperature",
            below=32,
            within_hours=6,
        ),
        config.NwsForecastTrigger(
            id="h",
            name="H",
            target="ha",
            report=["started"],
            source="nws.forecast",
            metric="max_temperature",
            above=30,
            unit="C",
            within_hours=48,
        ),
        config.SpcProbabilityTrigger(
            id="p",
            name="P",
            target="ha",
            report=["started"],
            source="spc.outlook",
            product="tornado",
            day="today",
            at_least_percent=10,
            require_conditional_intensity=True,
        ),
        config.SpcMdTrigger(
            id="m",
            name="M",
            target="ha",
            report=["started"],
            source="spc.md",
            min_watch_probability_percent=80,
        ),
        *settings.config.triggers,
    ]
    for trigger in triggers:
        item = item_for(trigger, settings, NOW)
        assert _matches(trigger, item, NOW, settings.config.units.temperature), trigger.id


def test_a_test_payload_is_a_started_flagged_as_a_test(data_dir: Path) -> None:
    settings = config.load(data_dir)
    trigger = settings.config.triggers[0]
    payload = sample_payload(trigger, settings, NOW)
    assert payload["schema"] == "stormhook.delivery/1"
    assert payload["transition"] == "started"
    assert payload["delivery"]["test"] is True  # type: ignore[index]
    assert payload["trigger"] == {"id": "tornado", "name": "Tornado warning"}
    assert payload["item"]["event"] == "Tornado Warning"  # type: ignore[index]


async def probe_result(client: httpx2.AsyncClient, response: httpx2.Response) -> str:
    for _ in range(100):
        found = re.search(r'hx-get="/probes/([^"]+)"', response.text)
        if found is None:
            return re.sub(r"<[^>]+>", "", response.text).strip()
        await asyncio.sleep(0.02)
        response = await client.get(f"/probes/{found.group(1)}")
    raise AssertionError("the test never finished")


@pytest.mark.anyio
async def test_a_test_without_a_callback_says_only_that_the_receiver_answered(
    data_dir: Path,
) -> None:
    receiver = Receiver()
    ui = ui_for(data_dir, receiver)
    async for client, token in signed_in(ui):
        response = await client.post("/triggers/enhanced/test", data={"csrf": token})
        result = await probe_result(client, response)
        history = (await client.get("/history")).text
    assert "answered HTTP 200" in result and "not that an automation ran" in result
    assert receiver.payloads[0]["delivery"]["test"] is True
    assert receiver.payloads[0]["delivery"]["callback"] is None
    assert "(test)" in history


@pytest.mark.anyio
async def test_a_test_with_a_callback_waits_for_the_automation(data_dir: Path) -> None:
    receiver = Receiver()
    ui = ui_for(data_dir, receiver)
    callback_paths: list[str] = []
    async for client, token in signed_in(ui):
        receiver.then = lambda p: callback_paths.append(
            p["delivery"]["callback"]["url"].removeprefix(BASE_URL)
        )
        response = await client.post("/triggers/tornado/test", data={"csrf": token})
        for _ in range(50):
            if callback_paths:
                break
            await asyncio.sleep(0.01)
        assert callback_paths[0].startswith("/callbacks/")
        assert (await client.post(callback_paths[0])).status_code == 204
        assert (await client.post(callback_paths[0])).status_code == 404
        result = await probe_result(client, response)
    assert result == "The automation ran and called back."


def with_broker(data_dir: Path, *, base_url: bool = False) -> Service:
    """Set a broker for the triggers, and return a service that publishes to it."""
    text = CONFIG if base_url else CONFIG.replace(f'base_url = "{BASE_URL}"\n', "")
    text += '\n[mqtt]\nhost = "192.0.2.30"\ntopic = "trial"\n'
    (data_dir / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    secrets = SECRETS + (
        "\n[location]\nlatitude = 35.0\nlongitude = -97.0\n"
        '\n[contact]\nemail = "someone@example.com"\n'
    )
    (data_dir / config.SECRETS_FILE).write_text(secrets, encoding="utf-8")
    service = make_service(config.load(data_dir), data_dir)
    assert service is not None and service.publisher is not None
    return service


@pytest.mark.anyio
async def test_a_test_s_callback_can_come_over_mqtt(data_dir: Path) -> None:
    receiver = Receiver()
    service = with_broker(data_dir)
    ui = ui_for(data_dir, receiver, service=service)
    asked: list[dict[str, Any]] = []
    receiver.then = lambda p: asked.append(p["delivery"]["callback"])
    create_app(service, ui=ui)
    trigger = next(t for t in service.settings.config.triggers if t.expect_callback)
    probe = ui.probes.start(trigger, service.settings, None, listening=True)
    assert probe is not None
    for _ in range(50):
        if asked:
            break
        await asyncio.sleep(0.01)
    assert asked[0]["url"] is None
    topic, _, token = asked[0]["mqtt_topic"].rpartition("/")
    # The shape both blueprints ask of it, and stormhook's own link.
    assert topic == "trial/callback" and TOKEN.fullmatch(token)
    assert service.publisher is not None and service.publisher.take is not None
    await service.publisher.take(token, b'{"status": "succeeded"}')
    assert probe.message == "The automation ran and called back."
    await ui.probes.aclose()
    await service.aclose()


@pytest.mark.anyio
async def test_a_test_is_not_sent_where_its_callback_could_not_come(data_dir: Path) -> None:
    receiver = Receiver()
    service = with_broker(data_dir)
    # A broker and no callback address, and with no location nothing listens to the broker.
    ui = ui_for(data_dir, receiver, service=None)
    async for client, token in signed_in(ui):
        shown = await client.post("/triggers/tornado/test", data={"csrf": token})
        (probe,) = ui.probes._probes.values()
        await asyncio.wait_for(probe.done.wait(), 5)
        shown = await client.get(f"/probes/{probe.id}")
    # Sent with no callback to make, the receiver's answer would have passed for one.
    assert receiver.payloads == [] and probe.state == "failed"
    assert "The test was not sent." in shown.text and "the settings page" in shown.text
    await ui.probes.aclose()
    await service.aclose()


@pytest.mark.anyio
async def test_a_test_leaves_mqtt_out_once_the_broker_has_not_been_heard_from(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver = Receiver()
    service = with_broker(data_dir, base_url=True)
    monkeypatch.setattr(Publisher, "hears", property(lambda self: False))
    ui = ui_for(data_dir, receiver, service=service)
    async for client, token in signed_in(ui):
        await client.post("/triggers/tornado/test", data={"csrf": token})
        for _ in range(50):
            if receiver.payloads:
                break
            await asyncio.sleep(0.01)
    callback = receiver.payloads[0]["delivery"]["callback"]
    assert (
        callback["url"].startswith(f"{BASE_URL}/callbacks/cb_") and callback["mqtt_topic"] is None
    )
    await ui.probes.aclose()
    await service.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("polling", [True, False])
async def test_a_test_offers_mqtt_only_while_something_listens(
    data_dir: Path, polling: bool
) -> None:
    receiver = Receiver()
    service = with_broker(data_dir, base_url=True)
    # With no location nothing polls, and nothing is connected to the broker either.
    ui = ui_for(data_dir, receiver, service=service if polling else None)
    async for client, token in signed_in(ui):
        await client.post("/triggers/tornado/test", data={"csrf": token})
        for _ in range(50):
            if receiver.payloads:
                break
            await asyncio.sleep(0.01)
    callback = receiver.payloads[0]["delivery"]["callback"]
    assert callback["url"].startswith(f"{BASE_URL}/callbacks/cb_")
    assert (callback["mqtt_topic"] is not None) is polling
    await ui.probes.aclose()
    await service.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("broker", "address", "said"),
    [
        (True, False, "call back over MQTT, with nothing to add to Home Assistant"),
        (True, True, "call back over MQTT, with nothing to add to Home Assistant"),
        (False, True, "a <code>rest_command</code> in Home Assistant"),
        (False, False, '<a href="/settings?open=general#general">callback address</a>'),
    ],
)
async def test_a_trigger_s_page_says_how_its_callback_would_come(
    data_dir: Path, broker: bool, address: bool, said: str
) -> None:
    text = CONFIG.replace("expect_callback = true\n", "")
    if not address:
        text = text.replace(f'base_url = "{BASE_URL}"\n', "")
    if broker:
        text += '\n[mqtt]\nhost = "192.0.2.30"\n'
    (data_dir / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    async for client, _ in signed_in(ui_for(data_dir)):
        page = (await client.get("/triggers/tornado/edit")).text
    assert said in " ".join(page.split())


@pytest.mark.anyio
async def test_the_targets_page_imports_each_blueprint(data_dir: Path) -> None:
    async for client, _ in signed_in(ui_for(data_dir)):
        page = (await client.get("/targets")).text
    for name in ("stormhook_phone", "stormhook_actions"):
        url = quote(
            f"https://github.com/mjaksn/stormhook/blob/main/blueprints/{name}.yaml", safe=""
        )
        link = re.search(rf'<a [^>]*blueprint_url={re.escape(url)}"[^>]*>', page)
        assert link, name
        assert 'href="https://my.home-assistant.io/redirect/blueprint_import/?' in link[0]
        assert 'target="_blank"' in link[0] and "noreferrer" in link[0]


@pytest.mark.anyio
async def test_the_targets_page_opens_the_blueprints_already_imported(data_dir: Path) -> None:
    async for client, _ in signed_in(ui_for(data_dir)):
        page = (await client.get("/targets")).text
    (link,) = re.findall(
        r'<a [^>]*href="https://my.home-assistant.io/redirect/blueprints/"[^>]*>', page
    )
    assert 'target="_blank"' in link and "noreferrer" in link


@pytest.mark.anyio
@pytest.mark.parametrize("default", ["F", "C"])
async def test_a_forecast_trigger_starts_with_the_default_unit_picked(
    data_dir: Path, default: str
) -> None:
    path = data_dir / config.CONFIG_FILE
    text = path.read_text(encoding="utf-8")
    path.write_text(f'{text}\n[units]\ntemperature = "{default}"\n', encoding="utf-8")
    async for client, _ in signed_in(ui_for(data_dir)):
        page = (await client.get("/triggers/new?kind=nws.forecast")).text
    unit = re.search(r'<select name="unit">(.*?)</select>', page, re.S)
    assert unit
    assert re.findall(r'<option value="(\w*)" (\w*)>', unit[1]) == [
        ("F", "selected" if default == "F" else ""),
        ("C", "selected" if default == "C" else ""),
    ]


@pytest.mark.anyio
async def test_a_trigger_with_no_unit_of_its_own_is_saved_in_the_default_it_had(
    data_dir: Path,
) -> None:
    path = data_dir / config.CONFIG_FILE
    path.write_text(
        path.read_text(encoding="utf-8")
        + """
[units]
temperature = "C"

[[triggers]]
id = "frost"
name = "Frost"
source = "nws.forecast"
metric = "min_temperature"
below = 0
within_hours = 24
target = "ha"
report = ["started"]
""",
        encoding="utf-8",
    )
    async for client, token in signed_in(ui_for(data_dir)):
        page = (await client.get("/triggers/frost/edit")).text
        assert '<option value="C" selected>' in page
        form = trigger_form(token, "nws.forecast", "frost", target="ha")
        form |= {"existing": "1", "id": "frost", "metric": "min_temperature", "direction": "below"}
        form |= {"threshold": "0", "unit": "C", "within_hours": "24"}
        assert (await client.post("/triggers", data=form)).status_code == 200
    (frost,) = [t for t in config.load(data_dir).config.triggers if t.id == "frost"]
    assert isinstance(frost, config.NwsForecastTrigger)
    assert (frost.unit, frost.below) == ("C", 0)


@pytest.mark.anyio
async def test_a_test_callback_can_report_a_failure(data_dir: Path) -> None:
    receiver = Receiver()
    ui = ui_for(data_dir, receiver)
    paths: list[str] = []
    async for client, token in signed_in(ui):
        receiver.then = lambda p: paths.append(
            p["delivery"]["callback"]["url"].removeprefix(BASE_URL)
        )
        response = await client.post("/triggers/tornado/test", data={"csrf": token})
        for _ in range(50):
            if paths:
                break
            await asyncio.sleep(0.01)
        reply = await client.post(paths[0], json={"status": "failed", "reason": "Speaker offline"})
        assert reply.status_code == 204
        result = await probe_result(client, response)
    assert result == "The automation called back to say it failed: Speaker offline"


@pytest.mark.anyio
async def test_an_error_status_is_reported_with_a_hint(data_dir: Path) -> None:
    ui = ui_for(data_dir, Receiver(status=405))
    async for client, token in signed_in(ui):
        response = await client.post("/triggers/enhanced/test", data={"csrf": token})
        result = await probe_result(client, response)
    assert "HTTP 405" in result and "allowed methods" in result


@pytest.mark.anyio
async def test_a_test_needs_a_session_and_its_token(data_dir: Path) -> None:
    ui = ui_for(data_dir)
    async with client_for(ui) as client:
        token = csrf_of(await client.get("/setup"))
        assert (
            await client.post("/triggers/enhanced/test", data={"csrf": token})
        ).status_code == 403


# The delivery history


def entry(n: int) -> Entry:
    return Entry(
        at=NOW + timedelta(seconds=n),
        trigger="tornado",
        trigger_name="Tornado warning",
        target="ha",
        transition="started",
        about=f"Tornado Warning {n}",
        outcome="Sent, and the receiver answered",
        result="sent",
    )


@pytest.mark.anyio
async def test_the_history_keeps_the_newest_on_disk(tmp_path: Path) -> None:
    history = History(tmp_path)
    for n in range(LIMIT + 5):
        history.add(entry(n))
    await history.aclose()
    again = History(tmp_path)
    assert len(again.entries) == LIMIT
    assert again.entries[0].about == f"Tornado Warning {LIMIT + 4}"
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(tmp_path / HISTORY_FILE).st_mode) == 0o600


def test_an_unreadable_history_starts_again(tmp_path: Path) -> None:
    (tmp_path / HISTORY_FILE).write_text("not json", encoding="utf-8")
    assert History(tmp_path).entries == []


# Starting again after a save


def test_a_save_starts_the_service_again_with_the_new_settings(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stormhook.__main__ as entry_point

    seen: list[UiContext] = []

    def capture(service: object = None, **kwargs: Any) -> object:
        seen.append(kwargs["ui"])
        return create_app(None)

    class Server:
        def __init__(self, server_config: object) -> None:
            self.should_exit = False
            self.started = True

        def run(self) -> None:
            if len(seen) == 1:
                restart = seen[0].restart
                assert restart is not None
                restart()
                assert self.should_exit

    monkeypatch.setattr("stormhook.__main__.create_app", capture)
    monkeypatch.setattr("uvicorn.Server", Server)
    entry_point.main(["--data-dir", str(data_dir)])
    assert len(seen) == 2
    assert seen[0].boot != seen[1].boot
    # The setup code lasts across the restart, so the one in the log still works.
    assert seen[0].setup is seen[1].setup and seen[0].setup.code is not None
    assert seen[0].throttle is seen[1].throttle


def test_the_setup_code_is_logged_only_while_no_password_is_set(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import stormhook.__main__ as entry_point

    class Server:
        def __init__(self, server_config: object) -> None:
            self.should_exit = False
            self.started = True

        def run(self) -> None:
            pass

    monkeypatch.setattr("uvicorn.Server", Server)
    entry_point.main(["--data-dir", str(data_dir)])
    assert re.search(r"setup code \d{5}-\d{5}", caplog.text)
    caplog.clear()
    with (data_dir / config.SECRETS_FILE).open("a", encoding="utf-8") as f:
        f.write(f'\n[ui]\npassword_hash = "{auth.hash_password(PASSWORD)}"\n')
    entry_point.main(["--data-dir", str(data_dir)])
    assert "setup code" not in caplog.text


@pytest.mark.anyio
async def test_the_sender_records_each_delivery_s_outcome(tmp_path: Path) -> None:
    from test_delivery import (
        SECRETS_TOML,
        Sleeps,
        Target,
        client_for,
        delivery,
        drain,
        nothing,
        settings_with,
    )

    from stormhook.delivery import Sender

    (tmp_path / config.SECRETS_FILE).write_text(SECRETS_TOML, encoding="utf-8")
    settings = settings_with(tmp_path)
    history = History(tmp_path)
    target = Target()
    target.answer(404)
    sender = Sender(
        settings, save=nothing, client=client_for(target), sleep=Sleeps(), history=history
    )
    sender.add(
        [delivery(id="dlv_first"), delivery(id="dlv_second", trigger="gone", transition="ended")]
    )
    await drain(sender)
    failed, sent = history.entries[1], history.entries[0]
    assert (failed.transition, failed.result) == ("started", "failed")
    assert failed.outcome == "Failed: HTTP 404; not retried"
    assert (sent.transition, sent.result) == ("ended", "sent")
    assert "made-up" not in history.entries[0].model_dump_json()


# Fixes from the first review


@pytest.mark.anyio
async def test_guesses_sent_together_are_held_back_as_they_come(data_dir: Path) -> None:
    ui = ui_for(data_dir)
    async for client, token in signed_in(ui):
        await client.post("/logout", data={"csrf": token})
        answers = await asyncio.gather(
            *(client.post("/login", data={"csrf": token, "password": "nope"}) for _ in range(20))
        )
    codes = sorted(a.status_code for a in answers)
    assert codes.count(400) == auth.FREE_TRIES
    assert codes.count(429) == 20 - auth.FREE_TRIES


@pytest.mark.anyio
async def test_setup_codes_sent_together_are_held_back_as_they_come(data_dir: Path) -> None:
    async with client_for(ui_for(data_dir)) as client:
        token = csrf_of(await client.get("/setup"))
        form = {"csrf": token, "code": "00000-00000", "password": PASSWORD, "again": PASSWORD}
        answers = await asyncio.gather(*(client.post("/setup", data=form) for _ in range(20)))
    codes = sorted(a.status_code for a in answers)
    assert codes.count(400) == auth.FREE_TRIES
    assert codes.count(429) == 20 - auth.FREE_TRIES


def test_tries_from_many_addresses_add_up() -> None:
    throttle = auth.Throttle(clock=lambda: 0.0)
    for n in range(auth.ALL_FREE_TRIES):
        throttle.failed(f"address-{n}")
    assert throttle.wait("someone-new") > 0


@pytest.mark.anyio
async def test_text_that_is_not_ascii_is_refused_rather_than_failing(data_dir: Path) -> None:
    async with client_for(ui_for(data_dir)) as client:
        token = csrf_of(await client.get("/setup"))
        forged = await client.post("/setup", data={"csrf": "é", "code": CODE})
        assert forged.status_code == 403
        response = await client.post("/setup", data={"csrf": token, "code": "١٢٣٤٥-٦٧٨٩٠"})
        assert response.status_code == 400
    assert not auth.setup_code_matches(CODE, "١٢٣٤٥-٦٧٨٩٠")


@pytest.mark.anyio
async def test_adding_a_target_cannot_replace_one(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    # An id sent by hand is not the new one's: that would put its URL in the old one's place.
    response = await client.post(
        "/targets",
        data={"csrf": token, "id": "ha", "name": "HA", "url": "http://192.0.2.99/x"},
    )
    assert response.status_code == 200, problems_in(response)
    cfg, secrets = saved(data_dir)
    assert {t["id"]: t["name"] for t in cfg["targets"]} == {"ha": "Home Assistant", "ha-2": "HA"}
    assert secrets["targets"]["ha"] == {"url": TARGET_URL}


@pytest.mark.anyio
async def test_a_new_smtp_server_needs_the_password_again(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    form = {
        "csrf": token,
        "smtp_host": "smtp.example.com",
        "security": "starttls",
        "to": "to@example.com",
        "from": "from@example.com",
        "username": "user@example.com",
        "password": "smtp-secret-value",
    }
    await client.post("/settings/email", data=form)
    for change in ({"smtp_host": "smtp.example.net"}, {"username": "other@example.com"}):
        response = await client.post("/settings/email", data={**form, **change, "password": ""})
        assert response.status_code == 400
        assert any(p.startswith("email.password:") for p in problems_in(response))
    assert saved(data_dir)[0]["email"]["smtp_host"] == "smtp.example.com"


@pytest.mark.anyio
async def test_a_threshold_that_is_not_a_number_is_refused(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, token, _ = session
    for value in ("nan", "inf"):
        form = trigger_form(
            token,
            "nws.forecast",
            "f",
            metric="min_temperature",
            direction="below",
            threshold=value,
            within_hours="24",
        )
        assert (await client.post("/triggers", data=form)).status_code == 400


def test_saves_after_a_restart_use_that_start_s_event_loop(data_dir: Path) -> None:
    # Each start runs on a new event loop; a lock kept from an earlier one would refuse.
    async def two_saves(ui: UiContext) -> list[int]:
        out: list[int] = []
        async for client, token in signed_in(ui):
            answers = await asyncio.gather(
                *(
                    client.post(
                        "/settings/general",
                        data={"csrf": token, "base_url": BASE_URL, "temperature": "F"},
                    )
                    for _ in range(3)
                )
            )
            out = [a.status_code for a in answers]
        return out

    assert asyncio.run(two_saves(ui_for(data_dir))) == [200, 200, 200]
    (data_dir / config.SECRETS_FILE).write_text(SECRETS, encoding="utf-8")
    assert asyncio.run(two_saves(ui_for(data_dir))) == [200, 200, 200]


@pytest.mark.anyio
async def test_a_page_reads_the_configuration_off_the_event_loop(
    session: tuple[httpx2.AsyncClient, str, UiContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, _ = session
    real = config.load
    reading, release = threading.Event(), threading.Event()

    def slow(directory: Path) -> config.Settings:
        reading.set()
        # A read that takes a while, as on a worn SD card.
        release.wait(1)
        return real(directory)

    monkeypatch.setattr(config, "load", slow)
    page = asyncio.ensure_future(client.get("/settings"))
    while not reading.is_set():
        await asyncio.sleep(0.001)
    # The loop got here while the read was still going, so polling would go on too.
    went_on = not page.done()
    release.set()
    assert (await page).status_code == 200
    assert went_on


# Fixes from the review on the pull request


@pytest.mark.anyio
async def test_a_trigger_named_new_can_still_be_edited(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, token, _ = session
    await client.post("/triggers", data=trigger_form(token, "spc.md", "new"))
    page = await client.get("/triggers/new/edit")
    assert 'name="existing" value="1"' in page.text


@pytest.mark.anyio
async def test_a_threshold_survives_saving_the_form_again(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, token, _ = session
    form = trigger_form(
        token,
        "nws.forecast",
        "f",
        metric="min_temperature",
        direction="below",
        threshold="32.00001",
        within_hours="24",
    )
    await client.post("/triggers", data=form)
    assert 'value="32.00001"' in (await client.get("/triggers/f/edit")).text


@pytest.mark.anyio
async def test_wrong_current_passwords_sent_together_are_held_back(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, token, _ = session
    form = {"csrf": token, "current": "wrong", "password": "x" * 12, "again": "x" * 12}
    answers = await asyncio.gather(*(client.post("/account", data=form) for _ in range(12)))
    codes = [a.status_code for a in answers]
    assert codes.count(400) == auth.FREE_TRIES
    assert codes.count(429) == 12 - auth.FREE_TRIES


@pytest.mark.anyio
async def test_a_wrong_login_during_a_password_change_holds_the_change_back(
    session: tuple[httpx2.AsyncClient, str, UiContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, token, _ = session
    guess = {"csrf": token, "password": "nope"}
    # One short of the wait, from this address.
    for _ in range(auth.FREE_TRIES - 1):
        await client.post("/login", data=guess)
    real = config.load
    reading, release = threading.Event(), threading.Event()

    def held_once(directory: Path) -> config.Settings:
        if not reading.is_set():
            reading.set()
            release.wait(5)
        return real(directory)

    monkeypatch.setattr(config, "load", held_once)
    form = {"csrf": token, "current": "wrong", "password": "x" * 12, "again": "x" * 12}
    change = asyncio.ensure_future(client.post("/account", data=form))
    try:
        while not reading.is_set():
            await asyncio.sleep(0.001)
        # The try that starts the wait, counted while the change is still reading.
        assert (await client.post("/login", data=guess)).status_code == 400
    finally:
        release.set()
    assert (await change).status_code == 429


@pytest.mark.anyio
async def test_the_configuration_is_read_for_two_pages_at_a_time_at_most(
    session: tuple[httpx2.AsyncClient, str, UiContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, _ = session
    real = config.load
    reading: list[Path] = []
    release = threading.Event()

    def held(directory: Path) -> config.Settings:
        reading.append(directory)
        release.wait(5)
        return real(directory)

    monkeypatch.setattr(config, "load", held)
    pages = [asyncio.ensure_future(client.get("/settings")) for _ in range(5)]
    try:
        while len(reading) < 2:
            await asyncio.sleep(0.001)
        # Time for a third read to start, were nothing holding it back.
        await asyncio.sleep(0.05)
        at_once = len(reading)
    finally:
        release.set()
    assert [page.status_code for page in await asyncio.gather(*pages)] == [200] * 5
    assert at_once == 2


class Callback:
    """A receiver that calls back from inside its own request, before it answers."""

    def __init__(self, app: Any, body: dict[str, str] | None = None) -> None:
        """Call back to ``app`` with ``body``."""
        self.app = app
        self.body = body
        self.paths: list[str] = []

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        path = json.loads(request.content)["delivery"]["callback"]["url"].removeprefix(BASE_URL)
        self.paths.append(path)
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), base_url="http://stormhook.test"
        ) as back:
            await back.post(path, json=self.body)
        return httpx2.Response(200)


@pytest.mark.anyio
async def test_a_failure_called_back_before_the_answer_stands(data_dir: Path) -> None:
    ui = ui_for(data_dir)
    app = create_app(None, ui=ui)
    receiver = Callback(app, {"status": "failed", "reason": "Speaker offline"})
    ui.probes = Probes(client=httpx2.AsyncClient(transport=httpx2.MockTransport(receiver)))
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://stormhook.test"
    ) as client:
        token = csrf_of(await client.get("/setup"))
        await client.post(
            "/setup", data={"csrf": token, "code": CODE, "password": PASSWORD, "again": PASSWORD}
        )
        response = await client.post("/triggers/tornado/test", data={"csrf": token})
        result = await probe_result(client, response)
    assert result == "The automation called back to say it failed: Speaker offline"


def probe_waiting(probes: Probes, now: list[float]) -> tuple[str, Any]:
    from stormhook.ui.probes import Probe

    probe = Probe(id="p", trigger="t", trigger_name="T", target="ha")
    probe.state, probe.token, probe.deadline = "waiting", "a" * 43, now[0] + 30
    probes._probes[probe.id] = probe
    return probe.token, probe


def test_a_test_callback_after_its_deadline_or_not_ascii_is_turned_away() -> None:
    now = [100.0]
    probes = Probes(monotonic=lambda: now[0])
    token, probe = probe_waiting(probes, now)
    assert not probes.takes("é" * 43)
    assert probes.takes(token)
    now[0] += 31
    assert not probes.receive(token, "succeeded", None)
    assert not probe.finished


@pytest.mark.anyio
async def test_a_test_still_waiting_is_never_forgotten_to_make_room(data_dir: Path) -> None:
    from stormhook.ui import probes as module

    now = [0.0]
    probes = Probes(
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(Receiver())),
        monotonic=lambda: now[0],
    )
    token, _ = probe_waiting(probes, now)
    settings = config.load(data_dir)
    trigger = settings.config.triggers[1]
    started = []
    for _ in range(module.KEEP):
        started.append(probes.start(trigger, settings, None))
        await asyncio.sleep(0)
    assert probes.takes(token)
    assert started[-1] is None or probes.get("p") is not None
    await probes.aclose()


@pytest.mark.anyio
async def test_a_delivery_s_history_entry_says_how_its_callback_ended(tmp_path: Path) -> None:
    from test_delivery import delivery

    history = History(tmp_path)
    for n in ("one", "two", "three"):
        history.delivery(delivery(id=f"dlv_{n}"), "Sent; waiting for the automation", "sent")
    history.settle("dlv_one", "Sent; no callback came in time", "failed")
    history.settle("dlv_two", "Sent, and the automation called back", "sent")
    outcomes = {e.delivery: (e.outcome, e.result) for e in history.entries}
    assert outcomes["dlv_one"] == ("Sent; no callback came in time", "failed")
    assert outcomes["dlv_two"] == ("Sent, and the automation called back", "sent")
    assert outcomes["dlv_three"][0] == "Sent; waiting for the automation"
    await history.aclose()


def test_the_service_s_callbacks_report_to_its_history(tmp_path: Path) -> None:
    from stormhook.service import Service

    service = Service(config.load(tmp_path), tmp_path, callback_key=b"k" * 32)
    assert service.callbacks.history is service.history


# More fixes from review on the pull request


@pytest.mark.anyio
async def test_a_save_waits_a_moment_before_it_restarts(
    session: tuple[httpx2.AsyncClient, str, UiContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, token, ui = session
    monkeypatch.setattr("stormhook.ui.routes.RESTART_DELAY_SECONDS", 0.2)
    await client.post(
        "/settings/location",
        data={"csrf": token, "latitude": "35", "longitude": "-97", "contact": "a@example.com"},
    )
    assert ui.restarts == []  # type: ignore[attr-defined]
    # The page's script can be fetched before the server stops.
    assert (await client.get("/static/restart.js")).status_code == 200
    await asyncio.sleep(0.3)
    assert ui.restarts == [1]  # type: ignore[attr-defined]


@pytest.mark.anyio
async def test_a_form_with_a_mistake_keeps_the_other_edits_but_no_secret(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, token, _ = session
    response = await client.post(
        "/settings/general",
        data={
            "csrf": token,
            "base_url": BASE_URL,
            "timeout_seconds": "5",
            "temperature": "C",
            "speed": "kt",
            "length": "mm",
            "spc_md_minutes": "45",
        },
    )
    assert response.status_code == 400
    assert 'name="timeout_seconds" inputmode="numeric" value="5"' in response.text
    assert 'name="spc_md_minutes" inputmode="numeric" value="45"' in response.text
    assert "<option selected>kt</option>" in response.text
    added = await client.post(
        "/targets",
        data={"csrf": token, "name": "Kept", "url": "192.0.2.5/secret-hook"},
    )
    assert added.status_code == 400
    assert 'value="Kept"' in added.text
    assert "secret-hook" not in added.text


@pytest.mark.anyio
async def test_a_callback_before_the_answer_still_reaches_the_history(tmp_path: Path) -> None:
    from test_delivery import delivery

    history = History(tmp_path)
    history.settle("dlv_early", "Sent; the automation called back to say it failed", "failed")
    history.delivery(delivery(id="dlv_early"), "Sent; waiting for the automation", "sent")
    (entry,) = history.entries
    assert (entry.outcome, entry.result) == (
        "Sent; the automation called back to say it failed",
        "failed",
    )
    await history.aclose()


@pytest.mark.anyio
async def test_a_test_s_history_entry_leaves_out_the_receiver_s_reason(data_dir: Path) -> None:
    receiver = Receiver()
    ui = ui_for(data_dir, receiver)
    paths: list[str] = []
    async for client, token in signed_in(ui):
        receiver.then = lambda p: paths.append(
            p["delivery"]["callback"]["url"].removeprefix(BASE_URL)
        )
        response = await client.post("/triggers/tornado/test", data={"csrf": token})
        for _ in range(50):
            if paths:
                break
            await asyncio.sleep(0.01)
        reason = "Could not reach http://192.0.2.9/api/webhook/quoted-secret"
        await client.post(paths[0], json={"status": "failed", "reason": reason})
        assert "quoted-secret" in await probe_result(client, response)
        await asyncio.sleep(0.05)
    assert "quoted-secret" not in json.dumps(
        [e.model_dump(mode="json") for e in ui.history.entries]
    )


# Fixes from a later review


@pytest.mark.anyio
async def test_a_form_bigger_than_the_limit_is_refused_before_it_is_read(data_dir: Path) -> None:
    from stormhook.ui import routes

    async with client_for(ui_for(data_dir)) as client:
        token = csrf_of(await client.get("/setup"))
        padding = "x" * (routes.FORM_LIMIT + 1)
        declared = await client.post("/setup", data={"csrf": token, "code": padding})
        assert declared.status_code == 413

        async def chunks() -> AsyncIterator[bytes]:
            yield f"csrf={token}&code=".encode()
            for _ in range(routes.FORM_LIMIT // 1024 + 2):
                yield b"x" * 1024

        streamed = await client.post(
            "/login",
            content=chunks(),
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
        assert streamed.status_code == 413
    assert "ui" not in saved(data_dir)[1]


@pytest.mark.anyio
async def test_a_new_smtp_port_or_security_needs_the_password_again(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    form = {
        "csrf": token,
        "smtp_host": "smtp.example.com",
        "smtp_port": "587",
        "security": "starttls",
        "to": "to@example.com",
        "from": "from@example.com",
        "username": "user@example.com",
        "password": "smtp-secret-value",
    }
    await client.post("/settings/email", data=form)
    for change in ({"smtp_port": "2525"}, {"security": "none"}):
        response = await client.post("/settings/email", data={**form, **change, "password": ""})
        assert response.status_code == 400
        assert any(p.startswith("email.password:") for p in problems_in(response))
    email = saved(data_dir)[0]["email"]
    assert (email["smtp_port"], email["security"]) == (587, "starttls")


@pytest.mark.anyio
async def test_a_delivery_sent_again_after_a_restart_keeps_one_entry(tmp_path: Path) -> None:
    from test_delivery import delivery

    history = History(tmp_path)
    history.delivery(delivery(id="dlv_once"), "Sent; waiting for the automation", "sent")
    history.settle("dlv_once", "Sent, and the automation called back", "sent")
    history.delivery(delivery(id="dlv_open"), "Sent; waiting for the automation", "sent")
    # Both sent again after a restart, as when their removal from the outbox was lost.
    history.delivery(delivery(id="dlv_once"), "Sent; waiting for the automation", "sent")
    history.delivery(delivery(id="dlv_open"), "Failed after 3 tries", "failed")
    outcomes = {e.delivery: e.outcome for e in history.entries}
    assert len(history.entries) == 2
    assert outcomes["dlv_once"] == "Sent, and the automation called back"
    assert outcomes["dlv_open"] == "Failed after 3 tries"
    # The replayed result is the newest, so it comes first.
    history.delivery(delivery(id="dlv_once_more"), "Sent, and the receiver answered", "sent")
    history.delivery(delivery(id="dlv_open"), "Sent, and the receiver answered", "sent")
    assert history.entries[0].delivery == "dlv_open"
    await history.aclose()


@pytest.mark.anyio
async def test_a_history_write_that_fails_is_tried_again_at_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stormhook import history as module

    real = module.write_atomic  # type: ignore[attr-defined]
    fails = [True]

    def flaky(*args: Any, **kwargs: Any) -> None:
        if fails.pop(0) if fails else False:
            raise OSError("disk full")
        real(*args, **kwargs)

    monkeypatch.setattr(module, "write_atomic", flaky)
    history = History(tmp_path)
    history.add(entry(1))
    await history.flush()
    assert not (tmp_path / HISTORY_FILE).exists()
    await history.aclose()
    assert History(tmp_path).entries[0].about == "Tornado Warning 1"


def test_a_sample_outlook_is_dated_by_the_point_s_day(data_dir: Path) -> None:
    from zoneinfo import ZoneInfo

    settings = config.load(data_dir)
    trigger = config.SpcCategoricalTrigger(
        id="c",
        name="C",
        target="ha",
        report=["started"],
        source="spc.outlook",
        product="categorical",
        day="today",
        at_least="SLGT",
    )
    # 8 PM on December 20 at the point, which is already December 21 in UTC.
    late = datetime(2026, 12, 21, 2, 0, tzinfo=UTC)
    zone = ZoneInfo("America/Chicago")
    item = item_for(trigger, settings, late, zone)
    assert isinstance(item, OutlookItem)
    assert item.local_date.isoformat() == "2026-12-20"
    assert item.valid_from == datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    today = late.astimezone(zone).date()
    assert _matches(trigger, item, late, settings.config.units.temperature, today)


def test_the_status_page_gives_a_source_s_own_last_good_read(data_dir: Path) -> None:
    from types import SimpleNamespace

    from stormhook.ui.routes import _sources

    stale_since = NOW - timedelta(hours=5)
    outlook = SimpleNamespace(
        source="spc.outlook",
        stale=True,
        last_success=NOW,
        last_good=lambda: stale_since,
        items={},
        last_read=None,
    )
    alerts = SimpleNamespace(
        source="nws.alerts", stale=False, last_success=NOW, items={}, last_read=None
    )
    ui = ui_for(data_dir)
    ui.service = SimpleNamespace(sources=[outlook, alerts])  # type: ignore[assignment]
    rows = {row["name"]: row["last"] for row in _sources(ui, "F", NOW)}
    assert rows == {"spc.outlook": stale_since, "nws.alerts": NOW}


@pytest.mark.anyio
async def test_a_history_write_under_way_at_shutdown_never_lands_after_the_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from stormhook import history as module

    real = module.write_atomic  # type: ignore[attr-defined]
    entered, release = threading.Event(), threading.Event()
    landed: list[str] = []

    def slow_first(path: Path, text: str, **kwargs: Any) -> None:
        if not landed and not entered.is_set():
            entered.set()
            release.wait(5)
        real(path, text, **kwargs)
        landed.append(text)

    monkeypatch.setattr(module, "write_atomic", slow_first)
    monkeypatch.setattr(module, "SAVE_DELAY_SECONDS", 0)
    history = History(tmp_path)
    history.add(entry(1))
    for _ in range(200):
        if entered.is_set():
            break
        await asyncio.sleep(0.01)
    assert entered.is_set()
    # A newer entry, then shutdown, while the first write is still under way.
    history.add(entry(2))
    closing = asyncio.create_task(history.aclose())
    await asyncio.sleep(0.05)
    release.set()
    await closing
    # Time for a write left running in its thread to land, as one cut loose would.
    for _ in range(50):
        if len(landed) >= 2:
            break
        await asyncio.sleep(0.01)
    assert "Tornado Warning 2" in landed[-1]
    assert History(tmp_path).entries[0].about == "Tornado Warning 2"


def alerts_stand_in(event: str) -> Any:
    from types import SimpleNamespace

    from stormhook.poller import AlertsRead
    from stormhook.sources.nws_alerts import AlertItem, Tags

    item = AlertItem(
        id="a1",
        event=event,
        significance="warning",
        headline=None,
        severity=None,
        urgency=None,
        certainty=None,
        issued_at=NOW,
        expires_at=NOW + timedelta(hours=9),
        ends_at=NOW + timedelta(hours=1),
        office=None,
        area="Example County",
        description=None,
        instruction=None,
        tags=Tags(),
        vtec_action=None,
        message_id="a1",
        url=None,
    )
    return SimpleNamespace(
        source="nws.alerts",
        stale=False,
        last_success=NOW,
        items={item.id: item},
        last_read=AlertsRead(listed=1),
    )


def stand_in_service(*sources: Any) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        sources=list(sources),
        failed_deliveries=0,
        callbacks=SimpleNamespace(missed=0),
        mailer=None,
        publisher=None,
        notifier=None,
        history=SimpleNamespace(entries=[]),
    )


@pytest.mark.anyio
async def test_the_status_page_shows_each_sources_latest_line(data_dir: Path) -> None:
    ui = ui_for(data_dir)
    ui.service = stand_in_service(alerts_stand_in("Tornado Warning"))
    async for client, _ in signed_in(ui):
        for path in ("/", "/status/sources"):
            page = (await client.get(path)).text
            assert "<th>Latest</th>" in page
            assert "The feed listed 1 alert for the point." in page
            assert "In force: Tornado Warning until" in page


@pytest.mark.anyio
async def test_the_latest_line_is_escaped(data_dir: Path) -> None:
    ui = ui_for(data_dir)
    ui.service = stand_in_service(alerts_stand_in("<b>Bold</b>"))
    async for client, _ in signed_in(ui):
        for path in ("/", "/status/sources"):
            page = (await client.get(path)).text
            assert "&lt;b&gt;Bold&lt;/b&gt;" in page
            assert "<b>Bold</b>" not in page


@pytest.mark.anyio
async def test_the_status_page_never_shows_an_alert_s_area(data_dir: Path) -> None:
    ui = ui_for(data_dir)
    ui.service = stand_in_service(alerts_stand_in("Tornado Warning"))
    async for client, _ in signed_in(ui):
        for path in ("/", "/status/sources"):
            assert "Example County" not in (await client.get(path)).text


class _BrokenItems:
    source = "nws.alerts"
    stale = False
    last_success = NOW
    last_read = None

    @property
    def items(self) -> dict[str, Any]:
        raise ValueError("secret detail")


@pytest.mark.anyio
async def test_a_line_that_cannot_be_worded_does_not_break_the_table(
    data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    ui = ui_for(data_dir)
    ui.service = stand_in_service(_BrokenItems())
    async for client, _ in signed_in(ui):
        for path in ("/", "/status/sources"):
            response = await client.get(path)
            assert response.status_code == 200
            assert "This line could not be worded." in response.text
    assert "ValueError" in caplog.text
    assert "secret detail" not in caplog.text


# The Most Recent Data column and dialog


def with_bodies(source: Any, *parts: Any) -> Any:
    source.last_bodies = tuple(parts)
    return source


def a_part(label: str, text: str) -> Any:
    from stormhook.masked import Part

    return Part(label=label, fetched_at=NOW, text=text)


@pytest.mark.anyio
async def test_each_source_row_links_to_its_most_recent_data(data_dir: Path) -> None:
    with_parts = with_bodies(alerts_stand_in("Tornado Warning"), a_part("Alerts", "{}"))
    without = alerts_stand_in("Flood Watch")
    without.source = "nws.forecast"
    without.last_bodies = ()
    ui = ui_for(data_dir)
    ui.service = stand_in_service(with_parts, without)
    async for client, _ in signed_in(ui):
        for path in ("/", "/status/sources"):
            page = (await client.get(path)).text
            assert (
                '<a href="/status/sources/nws.alerts/data" class="data-link">Most Recent Data</a>'
                in page
            )
            assert page.count("Most Recent Data</a>") == 1
            assert page.count("Nothing fetched yet.") == 1


@pytest.mark.anyio
async def test_the_data_fragment_shows_each_part(data_dir: Path) -> None:
    source = with_bodies(
        alerts_stand_in("Tornado Warning"),
        a_part("Alerts", "first text"),
        a_part("Gridpoint forecast", "second text"),
    )
    ui = ui_for(data_dir)
    ui.service = stand_in_service(source)
    async for client, _ in signed_in(ui):
        response = await client.get("/status/sources/nws.alerts/data")
        assert response.status_code == 200
        text = response.text
        assert "Alerts" in text
        assert "Gridpoint forecast" in text
        assert "<pre>first text</pre>" in text
        assert "<pre>second text</pre>" in text
        assert f"{NOW:%a %H:%M} {NOW:%Z}" in text
        assert text.count("<pre>") == 2


@pytest.mark.anyio
async def test_the_data_fragment_says_when_nothing_was_fetched(data_dir: Path) -> None:
    ui = ui_for(data_dir)
    ui.service = stand_in_service(with_bodies(alerts_stand_in("Tornado Warning")))
    async for client, _ in signed_in(ui):
        response = await client.get("/status/sources/nws.alerts/data")
        assert response.status_code == 200
        assert "<p>Nothing fetched yet.</p>" in response.text
        assert "<pre>" not in response.text


@pytest.mark.anyio
async def test_the_data_fragment_is_escaped(data_dir: Path) -> None:
    source = with_bodies(
        alerts_stand_in("Tornado Warning"),
        a_part("<i>Label</i>", "bad </pre><script>alert(1)</script>"),
    )
    ui = ui_for(data_dir)
    ui.service = stand_in_service(source)
    async for client, _ in signed_in(ui):
        text = (await client.get("/status/sources/nws.alerts/data")).text
        assert "<script>" not in text
        assert "<i>" not in text
        assert "&lt;/pre&gt;&lt;script&gt;" in text
        assert text.count("</pre>") == 1


@pytest.mark.anyio
async def test_the_data_route_needs_a_session_and_a_known_source(data_dir: Path) -> None:
    source = with_bodies(alerts_stand_in("Tornado Warning"), a_part("Alerts", "text"))
    ui = ui_for(data_dir)
    ui.service = stand_in_service(source)
    async with client_for(ui) as anonymous:
        assert (await anonymous.get("/status/sources/nws.alerts/data")).status_code == 403
    async for client, _ in signed_in(ui):
        assert (await client.get("/status/sources/nws.alerts/data")).status_code == 200
        assert (await client.get("/status/sources/nope/data")).status_code == 404
        ui.service = None
        assert (await client.get("/status/sources/nws.alerts/data")).status_code == 404


@pytest.mark.anyio
async def test_the_dialog_is_outside_the_refreshing_table(data_dir: Path) -> None:
    ui = ui_for(data_dir)
    ui.service = stand_in_service(alerts_stand_in("Tornado Warning"))
    async for client, _ in signed_in(ui):
        page = (await client.get("/")).text
        table = page.index('hx-get="/status/sources"')
        table_end = page.index("</table>", table)
        dialog = page.index('id="data-dialog"')
        assert not table < dialog < table_end
        assert '<script src="/static/data.js" defer></script>' in page
        script = await client.get("/static/data.js")
        assert script.status_code == 200
        assert "data-link" in script.text


# The first steps, on the status page


def steps_in(page: str) -> list[tuple[bool, str]]:
    """Return each first step the page lists: whether it is done, and its words."""
    found = re.search(r'<ol class="steps">(.*?)</ol>', page, re.S)
    if not found:
        return []
    items = re.findall(r"<li( class=\"done\")?>(.*?)</li>", found[1], re.S)
    return [(bool(done), " ".join(re.sub(r"<[^>]+>", " ", text).split())) for done, text in items]


@pytest.mark.anyio
async def test_the_status_page_gives_the_first_steps_in_order(tmp_path: Path) -> None:
    ui = ui_for(tmp_path)
    async for client, token in signed_in(ui):
        page = (await client.get("/")).text
        steps = steps_in(page)
        assert [done for done, _ in steps] == [False] * 5
        for (_, text), word in zip(
            steps, ("location", "target", "automation", "trigger", "test"), strict=True
        ):
            assert word in text
        for path in ("/settings", "/targets", "/triggers"):
            assert re.search(rf'<ol class="steps">.*?<a href="{path}">.*?</ol>', page, re.S)
        # Said once: the first step is what these would say.
        assert "What is missing" not in page
        assert "Not polling" not in page

        location = {"latitude": "35.0", "longitude": "-97.0", "contact": "me@example.com"}
        await client.post("/settings/location", data={"csrf": token, **location})
        await client.post("/targets", data={"csrf": token, "name": "Ha", "url": TARGET_URL})
        steps = steps_in((await client.get("/")).text)
        assert [done for done, _ in steps] == [True, True, False, False, False]

        form = trigger_form(token, "nws.alerts", "two", events="Flood Watch")
        assert (await client.post("/triggers", data=form)).status_code == 200
        page = (await client.get("/")).text
        assert [done for done, _ in steps_in(page)] == [True, True, False, True, False]
        # What the steps do not cover is still said.
        assert "Email is not set up" in page

        # A test that went through is the last of them, and the list goes.
        ui.history.add(an_entry("failed"))
        assert len(steps_in((await client.get("/")).text)) == 5
        # Home Assistant answers for a Webhook ID it does not know too, so one that is
        # still to be called back for says nothing of the automation.
        general = {"base_url": BASE_URL, "temperature": "F", "speed": "mph", "length": "in"}
        await client.post("/settings/general", data={"csrf": token, **general})
        change = form | {"existing": "1", "id": "two", "expect_callback": "1"}
        response = await client.post("/triggers", data=change)
        assert response.status_code == 200, problems_in(response)
        ui.history.add(an_entry("sent").model_copy(update={"test": False, "delivery": "dlv_1"}))
        assert len(steps_in((await client.get("/")).text)) == 5
        ui.history.settle("dlv_1", "Sent; no callback came in time", "failed")
        assert len(steps_in((await client.get("/")).text)) == 5
        ui.history.add(an_entry("sent"))
        assert steps_in((await client.get("/")).text) == []


def an_entry(result: Literal["sent", "failed"]) -> Entry:
    return Entry(
        at=NOW,
        trigger="two",
        trigger_name="Two",
        target="ha",
        transition="started",
        about="Flood Watch",
        outcome="Made up",
        result=result,
        test=True,
    )


@pytest.mark.anyio
async def test_a_stormhook_that_is_set_up_but_lost_its_location_says_so(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, ui = session
    ui.history.add(an_entry("sent"))
    steps = steps_in((await client.get("/")).text)
    assert [done for done, _ in steps] == [False, True, True, True, True]


# The settings page's sections


def opened(page: str) -> list[str]:
    return re.findall(r'<details id="([^"]+)"[^>]* open>', page)


def state_of(page: str, section: str) -> str:
    found = re.search(
        rf'<details id="{section}".*?<span class="state">(.*?)</span>.*?</summary>', page, re.S
    )
    assert found, section
    return found[1]


@pytest.mark.anyio
async def test_the_optional_settings_are_closed_and_say_whether_they_are_set(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    page = (await client.get("/settings")).text
    assert opened(page) == []
    assert re.findall(r'<details id="([^"]+)"', page) == ["email", "mqtt", "general"]
    # Needed before anything works, so it is never closed.
    assert page.index('name="latitude"') < page.index("<details")
    assert state_of(page, "email") == "Off"
    assert state_of(page, "mqtt") == "Off"
    assert BASE_URL in state_of(page, "general")

    save_email(data_dir)
    assert (await client.post("/settings/mqtt", data={"csrf": token, **MQTT_FORM})).is_success
    page = (await client.get("/settings")).text
    assert state_of(page, "email") == "On, through smtp.example.com"
    assert state_of(page, "mqtt") == "On, through 192.0.2.30"
    # A server with no account to send from sends nothing.
    secrets = tomllib.loads((data_dir / config.SECRETS_FILE).read_text(encoding="utf-8"))
    del secrets["email"]
    (data_dir / config.SECRETS_FILE).write_text(tomli_w.dumps(secrets), encoding="utf-8")
    assert state_of((await client.get("/settings")).text, "email") == "Not finished"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("section", "form"),
    [
        ("email", {"smtp_host": "smtp.example.com", "to": "nonsense", "from": "nonsense"}),
        ("mqtt", {"mqtt_host": "192.0.2.30", "password": "x"}),
        ("general", {"timeout_seconds": "soon"}),
    ],
)
async def test_a_mistake_in_a_settings_section_leaves_it_open(
    session: tuple[httpx2.AsyncClient, str, UiContext], section: str, form: dict[str, str]
) -> None:
    client, token, _ = session
    wrong = await client.post(f"/settings/{section}", data={"csrf": token, **form})
    assert wrong.status_code == 400
    assert opened(wrong.text) == [section]


@pytest.mark.anyio
async def test_a_problem_with_the_callback_address_opens_where_it_is_set(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    written = tomllib.loads((data_dir / config.CONFIG_FILE).read_text(encoding="utf-8"))
    del written["callbacks"]["base_url"]
    written["mqtt"] = {"host": "192.0.2.30"}
    (data_dir / config.CONFIG_FILE).write_text(tomli_w.dumps(written), encoding="utf-8")
    wrong = await client.post("/settings/mqtt", data={"csrf": token, "off": "1"})
    assert wrong.status_code == 400
    assert opened(wrong.text) == ["mqtt", "general"]


@pytest.mark.anyio
async def test_a_link_can_open_a_settings_section(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, _, _ = session
    assert opened((await client.get("/settings?open=mqtt")).text) == ["mqtt"]
    assert opened((await client.get("/settings?open=%22%3E")).text) == []


# What a trigger says about its callback


@pytest.mark.anyio
async def test_the_box_for_a_callback_says_what_it_does(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, _, _ = session
    label = "Tell me if the automation does not confirm that it ran"
    page = (await client.get("/triggers/tornado/edit")).text
    assert re.search(rf'name="expect_callback" value="1" checked> {label}</label>', page)
    assert "Expect a callback" not in page
    # With no email set up there is nothing to tell them with, so the page says that.
    assert "shows only in the history" in page
    assert 'href="/settings?open=email#email"' in page
    listed = (await client.get("/triggers")).text
    assert "Tells you if the automation does not confirm that it ran." in listed
    assert listed.count("does not confirm that it ran") == 1
    save_email(data_dir)
    page = (await client.get("/triggers/tornado/edit")).text
    assert "stormhook emails you" in page
    assert "shows only in the history" not in page


# The MQTT sensors

MQTT_FORM = {
    "mqtt_host": "192.0.2.30",
    "mqtt_port": "1883",
    "mqtt_security": "none",
    "topic": "stormhook",
    "discovery_prefix": "homeassistant",
    "mqtt_username": "storm-user",
    "password": "broker-secret-value",
}


@pytest.mark.anyio
async def test_a_broker_is_saved_and_its_password_never_shown(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    assert "Turn MQTT off" not in (await client.get("/settings")).text
    form = {"csrf": token, **MQTT_FORM}
    assert (await client.post("/settings/mqtt", data=form)).status_code == 200
    cfg, secrets = saved(data_dir)
    assert cfg["mqtt"] == {
        "host": "192.0.2.30",
        "port": 1883,
        "security": "none",
        "topic": "stormhook",
        "discovery_prefix": "homeassistant",
    }
    assert secrets["mqtt"] == {"username": "storm-user", "password": "broker-secret-value"}
    page = (await client.get("/settings")).text
    assert "192.0.2.30" in page and "storm-user" in page
    assert "broker-secret-value" not in page
    assert "Turn MQTT off" in page
    # Another name for the sensors is not another broker, so the password stays.
    again = {**form, "password": "", "topic": "storms"}
    assert (await client.post("/settings/mqtt", data=again)).status_code == 200
    cfg, secrets = saved(data_dir)
    assert cfg["mqtt"]["topic"] == "storms"
    assert secrets["mqtt"]["password"] == "broker-secret-value"
    off = await client.post("/settings/mqtt", data={"csrf": token, "off": "1"})
    assert off.status_code == 200
    cfg, secrets = saved(data_dir)
    assert "mqtt" not in cfg and "mqtt" not in secrets


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("mqtt_host", "192.0.2.31"),
        ("mqtt_port", "8883"),
        ("mqtt_security", "tls"),
        ("mqtt_username", "another"),
    ],
)
async def test_the_saved_broker_password_goes_nowhere_new(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path, field: str, value: str
) -> None:
    client, token, _ = session
    form = {"csrf": token, **MQTT_FORM}
    await client.post("/settings/mqtt", data=form)
    moved = await client.post("/settings/mqtt", data={**form, "password": "", field: value})
    assert moved.status_code == 400
    (problem,) = problems_in(moved)
    assert problem.startswith("mqtt.password: Enter the password again")
    assert saved(data_dir)[0]["mqtt"]["host"] == "192.0.2.30"


@pytest.mark.anyio
async def test_a_broker_with_no_login_and_the_usual_names_left_blank(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    form = {"csrf": token, "mqtt_host": " core-mosquitto ", "mqtt_security": "none"}
    assert (await client.post("/settings/mqtt", data=form)).status_code == 200
    cfg, secrets = saved(data_dir)
    assert (cfg["mqtt"]["host"], cfg["mqtt"]["port"]) == ("core-mosquitto", 1883)
    assert (cfg["mqtt"]["topic"], cfg["mqtt"]["discovery_prefix"]) == (
        "stormhook",
        "homeassistant",
    )
    assert "mqtt" not in secrets


@pytest.mark.anyio
async def test_a_mistake_in_the_broker_form_keeps_what_was_typed(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    form = {"csrf": token, **MQTT_FORM, "mqtt_host": "mqtt://broker", "topic": "storms"}
    answer = await client.post("/settings/mqtt", data=form)
    assert answer.status_code == 400
    assert any(p.startswith("mqtt.host:") for p in problems_in(answer))
    assert 'value="storms"' in answer.text and "broker-secret-value" not in answer.text
    # The email form is on the same page, with a username of its own.
    assert answer.text.count("storm-user") == 1
    assert "mqtt" not in saved(data_dir)[0]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("change", "forgotten"),
    [
        ({"off": "1"}, True),
        ({"topic": "storms"}, True),
        ({"discovery_prefix": "elsewhere"}, True),
        ({"mqtt_host": "192.0.2.31"}, True),
        ({"mqtt_port": "1884"}, True),
        ({"mqtt_username": "another"}, False),
        ({"mqtt_host": "not a host"}, False),
        ({}, False),
    ],
)
async def test_sensors_turned_off_or_moved_are_taken_out_of_the_old_place(
    data_dir: Path, change: dict[str, str], forgotten: bool
) -> None:
    (data_dir / config.CONFIG_FILE).write_text(
        CONFIG + '\n[mqtt]\nhost = "192.0.2.30"\n', encoding="utf-8"
    )
    service = Service(config.load(data_dir), data_dir, callback_key=b"k" * 32)
    publisher = SimpleNamespace(connected=True, forget=False, hears_callbacks=True)
    service.publisher = cast(Publisher, publisher)
    async for client, token in signed_in(ui_for(data_dir, service=service)):
        await client.post("/settings/mqtt", data={"csrf": token, **MQTT_FORM, **change})
    assert publisher.forget is forgotten


@pytest.mark.anyio
async def test_the_status_page_says_whether_the_sensors_are_published(data_dir: Path) -> None:
    service = Service(config.load(data_dir), data_dir, callback_key=b"k" * 32)
    publisher = SimpleNamespace(connected=True, forget=False, hears_callbacks=True)
    async for client, _ in signed_in(ui_for(data_dir, service=service)):
        assert "MQTT sensors" not in (await client.get("/")).text
        service.publisher = cast(Publisher, publisher)
        page = (await client.get("/")).text
        assert "MQTT sensors are being published" in page
        assert "Callbacks over MQTT do not arrive" not in page
        publisher.hears_callbacks = False
        assert "Callbacks over MQTT do not arrive" in (await client.get("/")).text
        publisher.connected = False
        page = (await client.get("/")).text
        assert "MQTT sensors are not being published" in page
        # The one says nothing of the other.
        assert "Callbacks over MQTT do not arrive" in page


@pytest.mark.anyio
async def test_the_status_page_says_when_home_assistant_takes_no_notifications(
    data_dir: Path,
) -> None:
    service = Service(config.load(data_dir), data_dir, callback_key=b"k" * 32)
    notifier = SimpleNamespace(working=None)
    said = "Home Assistant is not taking stormhook's notifications"
    async for client, _ in signed_in(ui_for(data_dir, service=service)):
        assert said not in (await client.get("/")).text
        service.notifier = cast(Notifier, notifier)
        # Nothing has been tried yet, so nothing is known to be wrong.
        assert said not in (await client.get("/")).text
        notifier.working = False
        assert said in (await client.get("/")).text
        notifier.working = True
        assert said not in (await client.get("/")).text


@pytest.mark.anyio
async def test_sensors_turned_off_while_nothing_polls_are_said_to_be_left_behind(
    session: tuple[httpx2.AsyncClient, str, UiContext],
    data_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, token, _ = session
    await client.post("/settings/mqtt", data={"csrf": token, **MQTT_FORM})
    assert "could not be removed" not in caplog.text
    answer = await client.post("/settings/mqtt", data={"csrf": token, "off": "1"})
    assert answer.status_code == 200
    assert "could not be removed from the MQTT broker" in caplog.text


@pytest.mark.anyio
async def test_a_password_typed_into_a_refused_form_is_said_to_be_gone(
    session: tuple[httpx2.AsyncClient, str, UiContext],
) -> None:
    client, token, _ = session
    form = {"csrf": token, **MQTT_FORM}
    await client.post("/settings/mqtt", data=form)
    refused = await client.post("/settings/mqtt", data={**form, "password": "new", "topic": "a/b"})
    # The box shows that a password is saved: left blank now, the old one would stay.
    assert "type the password again" in refused.text
    blank = await client.post("/settings/mqtt", data={**form, "password": "", "topic": "a/b"})
    assert blank.status_code == 400 and "type the password again" not in blank.text


@pytest.mark.anyio
async def test_a_broker_password_without_a_username_is_refused_not_dropped(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    form = {"csrf": token, **MQTT_FORM, "mqtt_username": ""}
    answer = await client.post("/settings/mqtt", data=form)
    assert answer.status_code == 400
    assert problems_in(answer)[0].startswith("mqtt.username:")
    assert "mqtt" not in saved(data_dir)[0]


@pytest.mark.anyio
async def test_no_two_things_on_a_page_have_one_id_however_the_names_go_together(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    # What stormhook puts around an id in a page's own ids could be another's whole id.
    names = ["Home", "Home part", "Home title", "Of home", "For home"]
    for name in names:
        url = f"http://ha.example.invalid:8123/api/webhook/invented-{name.replace(' ', '-')}"
        await client.post("/targets", data={"csrf": token, "name": name, "url": url})
        form = {"csrf": token, "kind": "nws.alerts", "target": "ha", "report_started": "1"}
        await client.post("/triggers", data=form | {"name": name, "events": "Tornado Warning"})
    settings, _ = saved(data_dir)
    assert {n.lower().replace(" ", "-") for n in names} <= {t["id"] for t in settings["triggers"]}
    assert len(settings["targets"]) == 1 + len(names)
    for path in ("/targets", "/triggers"):
        page = (await client.get(path)).text
        ids = re.findall(r' id="([^"]+)"', page)
        assert len(ids) == len(set(ids)), path
        for name in re.findall(
            r' (?:data-open|data-copy|data-url|aria-labelledby)="([^"]+)"', page
        ):
            assert name in ids, name


@pytest.mark.anyio
async def test_a_first_trigger_with_no_target_is_told_to_add_one(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    boxes = [rf'<input name="{name}"[^>]* required>' for name in NEW_TARGET]
    # With another to report to, leaving both empty is how to keep that one.
    page = (await client.get("/triggers/new")).text
    assert not any(re.search(box, page) for box in boxes)
    written = tomllib.loads((data_dir / config.CONFIG_FILE).read_text(encoding="utf-8"))
    (data_dir / config.CONFIG_FILE).write_text(
        tomli_w.dumps(written | {"targets": [], "triggers": []}), encoding="utf-8"
    )
    page = (await client.get("/triggers/new")).text
    assert all(re.search(box, page) for box in boxes)
    form = trigger_form(token, "nws.alerts", "two", events="Flood Watch", target="")
    answer = await client.post("/triggers", data=form)
    assert answer.status_code == 400
    assert "Add a target for this trigger to report to" in " ".join(problems_in(answer))
    assert len(problems_in(answer)) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/targets", "/triggers", "/settings"])
async def test_no_form_puts_its_token_in_an_address_without_the_script(
    session: tuple[httpx2.AsyncClient, str, UiContext], path: str
) -> None:
    client, _, _ = session
    page = (await client.get(path)).text
    forms_there = [f for f in re.findall(r"<form.*?</form>", page, re.S) if 'name="csrf"' in f]
    assert forms_there
    for form in forms_there:
        (tag,) = re.findall(r"<form[^>]*>", form)
        assert ' method="post"' in tag and re.search(r' action="/[^"]+"', tag), tag


@pytest.mark.anyio
async def test_a_new_target_never_gets_the_id_of_one_that_is_still_owed_something(
    data_dir: Path,
) -> None:
    # Sent to by its id, the end of what the old one was told would go to the new one.
    service = cast(Service, SimpleNamespace(owed={"gone"}, publisher=None, history=None))
    async for client, token in signed_in(ui_for(data_dir, service=service)):
        await client.post("/targets", data={"csrf": token, "name": "Gone", "url": NEW_URL})
        fields = {"new_target_name": "Gone 2", "new_target_url": NEW_URL}
        form = trigger_form(token, "nws.alerts", "two", events="Flood Watch", **fields)
        await client.post("/triggers", data=form)
    ids = {t["name"]: t["id"] for t in saved(data_dir)[0]["targets"]}
    assert ids["Gone"] == "gone-2" and ids["Gone 2"] == "gone-2-2"


@pytest.mark.anyio
async def test_a_name_with_a_line_break_in_it_survives_a_change_of_something_else(
    session: tuple[httpx2.AsyncClient, str, UiContext], data_dir: Path
) -> None:
    client, token, _ = session
    written = tomllib.loads((data_dir / config.CONFIG_FILE).read_text(encoding="utf-8"))
    written["triggers"][0]["name"] = "Tornado\r\nat home"
    (data_dir / config.CONFIG_FILE).write_text(tomli_w.dumps(written), encoding="utf-8")
    kept = saved(data_dir)[0]["triggers"][0]["name"]
    # A browser takes the line break out of the box.
    form = trigger_form(token, "nws.alerts", "tornado", existing="1", events="Tornado Watch")
    response = await client.post("/triggers", data=form | {"name": "Tornadoat home"})
    assert response.status_code == 200, problems_in(response)
    (trigger,) = [t for t in saved(data_dir)[0]["triggers"] if t["id"] == "tornado"]
    assert trigger["name"] == kept and "\n" in kept and trigger["events"] == ["Tornado Watch"]


@pytest.mark.anyio
async def test_a_new_target_avoids_the_ids_in_the_saved_state_while_nothing_polls(
    data_dir: Path,
) -> None:
    # Polling can go on from there once the location and the contact address are back.
    started = {"items": {"alert": {"target": "gone", "expects_end": True}}}
    (data_dir / "spc-md.json").write_text(json.dumps({"sent": {"t": started}}), encoding="utf-8")
    queued = {"outbox": [{"target": "left"}], "sent": {}}
    (data_dir / "nws-alerts.json").write_text(json.dumps(queued), encoding="utf-8")
    # One that polling would not go on from says nothing, and stops nothing.
    (data_dir / "spc-outlook.json").write_text("[1, 2", encoding="utf-8")
    (data_dir / "nws-forecast.json").write_text('{"outbox": 5, "sent": [3]}', encoding="utf-8")
    async for client, token in signed_in(ui_for(data_dir)):
        for name in ("Gone", "Left", "New"):
            form = {"csrf": token, "name": name, "url": NEW_URL}
            assert (await client.post("/targets", data=form)).status_code == 200
    ids = {t["name"]: t["id"] for t in saved(data_dir)[0]["targets"]}
    assert (ids["Gone"], ids["Left"], ids["New"]) == ("gone-2", "left-2", "new")
