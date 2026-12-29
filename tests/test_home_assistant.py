"""stormhook as a Home Assistant app: its pages under the path Home Assistant gives them."""

import contextlib
import html
import logging
import os
import re
import signal
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
from fastapi.routing import APIRoute
from starlette.types import Receive, Scope, Send

from stormhook import DEFAULT_PORT, config
from stormhook.app import create_app
from stormhook.home_assistant import (
    PROXY,
    UNFINISHED,
    HomeAssistant,
    fill_address,
    own_address,
    take_settings,
)
from stormhook.home_assistant import main as prepare
from stormhook.mqtt import Publisher
from stormhook.service import Service
from stormhook.storage import write_atomic
from stormhook.ui import UiContext, csrf, routes

# Made up, in the shape of the path Home Assistant shows an app under.
PREFIX = "/api/hassio_ingress/made-up_token"
TOKEN = "made-up-supervisor-token"
BROKER_PASSWORD = "made-up-broker-password"
OWN_ADDRESS = "http://a1b2c3d4-stormhook:5002"
# The group Home Assistant has its administrators in.
ADMINISTRATORS = "system-admin"

ADDRESS = re.compile(r'\b(?:href|src|action|hx-get|hx-post|data-next|data-boot-url)="([^"]*)"')
PAGES = (
    "/",
    "/settings",
    "/targets",
    "/triggers",
    "/triggers/new",
    "/triggers/tornado/edit",
    "/history",
    "/no-such-page",
    "/static/no-such-file.js",
)
CONFIG = """
[callbacks]
base_url = "http://192.0.2.10:5002"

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
"""
SECRETS = """
[targets.ha]
url = "http://192.0.2.20:8123/api/webhook/made-up-webhook-id-wxyz"
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def restart_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # The grace after a save's answer, so the tests need not wait a second for it.
    monkeypatch.setattr("stormhook.ui.routes.RESTART_DELAY_SECONDS", 0.0)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    (tmp_path / config.CONFIG_FILE).write_text(CONFIG, encoding="utf-8")
    (tmp_path / config.SECRETS_FILE).write_text(SECRETS, encoding="utf-8")
    return tmp_path


def ui_for(data_dir: Path) -> UiContext:
    return UiContext(
        data_dir=data_dir,
        home_assistant=HomeAssistant(None, address=OWN_ADDRESS),
        restart=lambda: None,
        boot="first",
    )


def csrf_of(response: httpx2.Response) -> str:
    found = re.search(r'name="csrf" value="([^"]+)"', response.text)
    assert found, response.text
    return found.group(1)


def addresses(response: httpx2.Response) -> Iterator[str]:
    """Yield each address on the page that is stormhook's own."""
    found = ADDRESS.findall(response.text)
    assert found, response.text
    yield from (a for a in found if not a.startswith(("https://", "/_my_redirect/")))


# Pages under a path


def test_no_page_or_script_has_an_address_of_its_own() -> None:
    """Every address of stormhook's in a template starts with the path, and no script has one."""
    elsewhere = ("https://", "/_my_redirect/blueprint_import?", "/_my_redirect/blueprints")
    ui = Path(__file__).parent.parent / "stormhook" / "ui"
    for template in sorted((ui / "templates").glob("*.html")):
        text = template.read_text(encoding="utf-8")
        for address in ADDRESS.findall(text):
            starts = ("{{ root }}/", "{{ next }}", *elsewhere)
            assert address.startswith(starts), (template.name, address)
    for script in ("restart.js", "data.js"):
        text = (ui / "static" / script).read_text(encoding="utf-8")
        assert not re.search(r"[\"']/", text), script


# Pages behind Home Assistant's sign-in


class Supervisor:
    """A stand-in for Home Assistant's Supervisor, asked for its MQTT broker."""

    def __init__(self) -> None:
        """Have the broker the Mosquitto app gives."""
        self.requests: list[httpx2.Request] = []
        self.status = 200
        self.body: Any = {
            "result": "ok",
            "data": {
                "addon": "core_mosquitto",
                "host": "core-mosquitto",
                "port": 1883,
                "ssl": False,
                "protocol": "3.1.1",
                "username": "addons",
                "password": BROKER_PASSWORD,
            },
        }

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if isinstance(self.body, Exception):
            raise self.body
        return httpx2.Response(self.status, json=self.body)


@pytest.fixture
def supervisor() -> Supervisor:
    return Supervisor()


@pytest.fixture
def app_ui(data_dir: Path, supervisor: Supervisor) -> UiContext:
    ui = ui_for(data_dir)
    ui.home_assistant = HomeAssistant(
        TOKEN, address=OWN_ADDRESS, transport=httpx2.MockTransport(supervisor)
    )
    return ui


def through(
    ui: UiContext,
    *,
    peer: str = PROXY,
    prefix: str | None = PREFIX,
    groups: str | None = ADMINISTRATORS,
    **headers: str,
) -> httpx2.AsyncClient:
    """Return a client whose requests come from ``peer``, as Home Assistant passes them on.

    It takes its own path off each address and says what that was in a header, and in
    another which groups the person asking is in.
    """
    app = create_app(None, ui=ui)

    async def passed_on(scope: Scope, receive: Receive, send: Send) -> None:
        await app({**scope, "path": scope["path"].removeprefix(PREFIX)}, receive, send)

    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=passed_on, client=(peer, 40000)),
        base_url=f"http://homeassistant.test{PREFIX}",
        headers={
            "accept": "text/html",
            **({"x-forwarded-prefix": prefix} if prefix is not None else {}),
            **({"x-remote-user-groups": groups} if groups is not None else {}),
            **{name.replace("_", "-"): value for name, value in headers.items()},
        },
        follow_redirects=False,
    )


def saved_config(data_dir: Path) -> config.Config:
    return config.load(data_dir).config


def saved(data_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    return (
        tomllib.loads((data_dir / config.CONFIG_FILE).read_text(encoding="utf-8")),
        tomllib.loads((data_dir / config.SECRETS_FILE).read_text(encoding="utf-8")),
    )


@pytest.mark.anyio
async def test_home_assistant_opens_every_page_without_a_password(app_ui: UiContext) -> None:
    async with through(app_ui) as client:
        for path in PAGES[:-2]:  # Not what is not there.
            response = await client.get(path)
            assert response.status_code == 200, path
            for address in addresses(response):
                assert address.startswith(f"{PREFIX}/"), (path, address)
        assert (await client.get("/static/style.css")).status_code == 200


def every_route() -> list[tuple[str, str]]:
    """Return each method and path the pages answer, with made-up names filled in."""
    names = {
        "source": "nws.alerts",
        "target_id": "ha",
        "trigger_id": "tornado",
        "probe_id": "made-up",
    }
    return sorted(
        (method, route.path.format(**names))
        for route in routes.router.routes
        if isinstance(route, APIRoute)
        for method in route.methods or ()
    )


@pytest.mark.anyio
async def test_no_route_answers_anybody_but_an_administrator_through_home_assistant(
    app_ui: UiContext, data_dir: Path
) -> None:
    # Every route there is, so one added later is held to this without a test of its own.
    walked = every_route()
    assert len(walked) >= 25 and {"GET", "POST"} == {method for method, _ in walked}
    before = saved(data_dir)
    restarts: list[int] = []
    app_ui.restart = lambda: restarts.append(1)
    form = {"csrf": "made-up", "confirm": "1", "name": "Made up"}
    async with (
        through(app_ui, peer="192.0.2.77") as elsewhere,
        through(app_ui, groups="system-users") as somebody,
        through(app_ui, peer="192.0.2.77", x_forwarded_for=PROXY) as claiming,
        through(app_ui) as administrator,
    ):
        for method, path in walked:
            for client in (elsewhere, somebody, claiming):
                refused = await client.request(method, path, data=form)
                assert refused.status_code == 403, (method, path)
            if method == "POST":
                # An administrator's own, without the token of a form stormhook made.
                for sent in ({"confirm": "1"}, form, {"csrf": ""}):
                    refused = await administrator.post(path, data=sent)
                    assert refused.status_code == 403, (method, path, sent)
    assert saved(data_dir) == before
    assert restarts == []


@pytest.mark.anyio
async def test_a_request_that_says_no_address_is_not_home_assistants(app_ui: UiContext) -> None:
    app = create_app(None, ui=app_ui)

    async def from_nowhere(scope: Scope, receive: Receive, send: Send) -> None:
        await app({**scope, "client": None}, receive, send)

    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=from_nowhere),
        base_url="http://homeassistant.test",
        headers={"x-remote-user-groups": ADMINISTRATORS},
    ) as client:
        assert (await client.get("/settings")).status_code == 403
        assert (await client.get("/health")).status_code == 200


@pytest.mark.parametrize(
    ("cookie", "form", "same"),
    [
        ("made-up-token", "made-up-token", True),
        ("made-up-token", "another-token", False),
        ("made-up-token", "made-up-toke", False),
        # Nothing matches nothing: a request with neither has no token at all.
        ("", "", False),
        (None, None, False),
        (None, "made-up-token", False),
        ("made-up-token", None, False),
        ("made-up-token", "", False),
        # Not ASCII, which a comparison of text would refuse to make.
        ("tok\u00e9n", "tok\u00e9n", True),
    ],
)
def test_a_forms_token_has_to_be_there_and_be_the_cookies(
    cookie: str | None, form: str | None, same: bool
) -> None:
    assert csrf.matches(cookie, form) is same


@pytest.mark.anyio
async def test_a_page_that_is_not_there_leads_back_to_the_app(app_ui: UiContext) -> None:
    async with through(app_ui) as client:
        for path in PAGES[-2:]:
            response = await client.get(path)
            assert response.status_code == 404
            for address in addresses(response):
                assert address.startswith(f"{PREFIX}/"), (path, address)
            assert "/static/static" not in response.text


@pytest.mark.anyio
async def test_the_cookie_is_the_apps_own(app_ui: UiContext) -> None:
    # Home Assistant and its other apps share one address, and so its cookies. The
    # token's goes only with the path the app is shown under.
    async with through(app_ui) as client:
        token = csrf_of(await client.get("/settings"))
        paths = {cookie.name: cookie.path for cookie in client.cookies.jar}
        assert paths == {csrf.COOKIE: PREFIX}
        response = await client.post("/settings/location", data={"csrf": token})
        assert response.status_code == 200


@pytest.mark.anyio
async def test_there_are_no_password_pages(app_ui: UiContext) -> None:
    async with through(app_ui) as client:
        page = await client.get("/")
        assert "Sign out" not in page.text
        assert "/account" not in page.text
        token = csrf_of(await client.get("/settings"))
        for path in ("/setup", "/login", "/account"):
            assert (await client.get(path)).status_code == 404, path
        for path in ("/setup", "/login", "/account", "/logout"):
            assert (await client.post(path, data={"csrf": token})).status_code == 404, path


@pytest.mark.anyio
@pytest.mark.parametrize("peer", ["172.30.32.1", "172.30.33.7", "127.0.0.1", "192.0.2.55"])
async def test_only_home_assistants_proxy_reaches_the_pages(app_ui: UiContext, peer: str) -> None:
    async with through(app_ui, peer=peer, x_forwarded_for=PROXY) as client:
        for path in (*PAGES, "/ui/boot", "/static/style.css", "/healthy", "/callbacks", "//health"):
            response = await client.get(path)
            assert (response.status_code, response.text) == (
                403,
                "Open stormhook from Home Assistant's sidebar.",
            ), path
        assert (await client.post("/settings/general", data={})).status_code == 403


NOT_AN_ADMINISTRATOR = (
    "Only an administrator of Home Assistant can open stormhook. If you are one, update the"
    " Supervisor to 2026.10.4 or later: an older one does not say who is asking."
)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "groups",
    [
        # A Supervisor too old to say.
        None,
        "",
        "system-users",
        "system-read-only,system-users",
        "system-administrator",
        "not-system-admin",
        "SYSTEM-ADMIN",
    ],
)
async def test_only_an_administrator_opens_the_pages(app_ui: UiContext, groups: str | None) -> None:
    async with through(app_ui, groups=groups) as client:
        for path in (*PAGES, "/ui/boot", "/static/style.css", "/healthy", "/callbacks"):
            response = await client.get(path)
            assert (response.status_code, response.text) == (403, NOT_AN_ADMINISTRATOR), path
        assert (await client.post("/settings/general", data={})).status_code == 403


@pytest.mark.anyio
@pytest.mark.parametrize("groups", ["system-users,system-admin", "system-admin, made-up-group"])
async def test_an_administrator_may_be_in_other_groups_too(app_ui: UiContext, groups: str) -> None:
    async with through(app_ui, groups=groups) as client:
        assert (await client.get("/settings")).status_code == 200


@pytest.mark.anyio
async def test_two_answers_to_who_is_asking_are_none(app_ui: UiContext) -> None:
    # Home Assistant gives one. With two, one is somebody else's, and there is no telling which.
    for first, second in (("system-admin", "system-users"), ("system-users", "system-admin")):
        async with through(app_ui, groups=None) as client:
            twice = [("x-remote-user-groups", first), ("x-remote-user-groups", second)]
            assert (await client.get("/settings", headers=twice)).status_code == 403


@pytest.mark.anyio
@pytest.mark.parametrize("peer", ["172.30.32.1", PROXY])
async def test_the_health_check_and_callbacks_answer_everyone(app_ui: UiContext, peer: str) -> None:
    async with through(app_ui, peer=peer, prefix=None, groups=None) as client:
        assert (await client.get("/health")).json()["status"] == "ok"
        # Not one of ours, but it was looked up rather than turned away.
        assert (await client.post("/callbacks/made-up")).status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize(
    "prefix", [None, "", "no-slash", "//elsewhere.example.com", '/a"b', "/a;b", "/a b", "/a/../b"]
)
async def test_a_path_that_is_not_one_is_ignored(app_ui: UiContext, prefix: str | None) -> None:
    async with through(app_ui, prefix=prefix) as client:
        response = await client.get("/")
        assert response.status_code == 200
        assert 'href="/settings"' in response.text


@pytest.mark.anyio
async def test_home_assistant_may_show_the_pages_in_its_frame(app_ui: UiContext) -> None:
    async with through(app_ui) as client:
        headers = (await client.get("/")).headers
        assert "frame-ancestors 'self'" in headers["content-security-policy"]
        assert headers["x-frame-options"] == "SAMEORIGIN"


@pytest.mark.anyio
async def test_a_form_is_saved_though_the_browser_hides_where_it_came_from(
    app_ui: UiContext, data_dir: Path
) -> None:
    # Home Assistant sends Referrer-Policy: no-referrer with every page, and a browser
    # then posts each form with Origin: null.
    async with through(app_ui, origin="null") as client:
        token = csrf_of(await client.get("/settings"))
        data = {"csrf": token, "contact": "someone@example.com"}
        response = await client.post("/settings/location", data=data)
        assert response.status_code == 200
        assert f'data-next="{PREFIX}/settings"' in response.text
    assert saved(data_dir)[1]["contact"] == {"email": "someone@example.com"}


@pytest.mark.anyio
async def test_a_form_still_needs_its_token_and_its_own_site(
    app_ui: UiContext, data_dir: Path
) -> None:
    data = {"contact": "someone@example.com"}
    async with through(app_ui, origin="null") as client:
        token = csrf_of(await client.get("/settings"))
        assert (await client.post("/settings/location", data=data)).status_code == 403
        wrong = await client.post("/settings/location", data={**data, "csrf": token + "x"})
        assert wrong.status_code == 403
        for site in ("cross-site", "same-site"):
            response = await client.post(
                "/settings/location",
                data={**data, "csrf": token},
                headers={"sec-fetch-site": site},
            )
            assert response.status_code == 403
    assert "contact" not in saved(data_dir)[1]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("origin", "headers", "status"),
    [
        ("http://homeassistant.test", {}, 200),
        # Another program on the same machine, which a browser counts as the same site.
        ("http://homeassistant.test:8099", {}, 403),
        ("https://elsewhere.example.com", {}, 403),
        # A proxy in front of Home Assistant may put its own name in Host.
        ("https://home.example.com", {}, 403),
        ("https://home.example.com", {"x-forwarded-host": "home.example.com"}, 200),
        ("https://home.example.com", {"sec-fetch-site": "same-origin"}, 200),
        ("https://home.example.com", {"sec-fetch-site": "same-site"}, 403),
    ],
)
async def test_a_form_that_says_where_it_came_from_is_checked(
    app_ui: UiContext, origin: str, headers: dict[str, str], status: int
) -> None:
    async with through(app_ui) as client:
        token = csrf_of(await client.get("/settings"))
        response = await client.post(
            "/settings/location", data={"csrf": token}, headers={"origin": origin, **headers}
        )
    assert response.status_code == status


@pytest.mark.anyio
async def test_an_address_with_a_slash_too_many_does_not_leave_the_app(app_ui: UiContext) -> None:
    async with through(app_ui) as client:
        response = await client.get("/settings/")
    assert response.status_code == 404
    assert "location" not in response.headers


@pytest.mark.anyio
async def test_a_trial_beside_another_copy_takes_a_topic_of_its_own(
    app_ui: UiContext, data_dir: Path
) -> None:
    async with through(app_ui) as client:
        token = csrf_of(await client.get("/settings"))
        address = "/settings/mqtt/home-assistant"
        response = await client.post(address, data={"csrf": token, "topic": "Not one"})
        assert response.status_code == 400 and "mqtt.topic" in response.text
        response = await client.post(address, data={"csrf": token, "topic": " storm-trial "})
        assert response.status_code == 200
        found = saved_config(data_dir).mqtt
        assert found is not None and found.topic == "storm-trial"
        # Pressed again with the box empty, as for a login that changed, it stays.
        await client.post(address, data={"csrf": token, "topic": ""})
        found = saved_config(data_dir).mqtt
        assert found is not None and found.topic == "storm-trial"


@pytest.mark.anyio
async def test_the_blueprint_buttons_open_this_home_assistants_own_import_page(
    app_ui: UiContext,
) -> None:
    async with through(app_ui) as client:
        page = (await client.get("/targets")).text
    links = re.findall(r'<a [^>]*href="/_my_redirect/blueprint_import\?[^>]*>', page)
    assert len(links) == 2
    links += re.findall(r'<a [^>]*href="/_my_redirect/blueprints"[^>]*>', page)
    assert len(links) == 3
    # Out of the frame, or Home Assistant would open inside itself.
    assert all('target="_top"' in link for link in links)
    assert "my.home-assistant.io" not in page


# The broker Home Assistant has


@pytest.mark.anyio
async def test_the_broker_and_its_login_come_from_home_assistant(
    app_ui: UiContext, data_dir: Path, supervisor: Supervisor
) -> None:
    async with through(app_ui) as client:
        page = await client.get("/settings")
        assert "Use Home Assistant's broker" in page.text
        response = await client.post("/settings/mqtt/home-assistant", data={"csrf": csrf_of(page)})
        assert response.status_code == 200
        assert BROKER_PASSWORD not in response.text
        assert BROKER_PASSWORD not in (await client.get("/settings")).text
    (asked,) = supervisor.requests
    assert str(asked.url) == "http://supervisor/services/mqtt"
    assert asked.headers["authorization"] == f"Bearer {TOKEN}"
    cfg, secrets = saved(data_dir)
    assert cfg["mqtt"] == {
        "host": "core-mosquitto",
        "port": 1883,
        "security": "none",
        "topic": "stormhook",
        "discovery_prefix": "homeassistant",
    }
    assert secrets["mqtt"] == {"username": "addons", "password": BROKER_PASSWORD}


@pytest.mark.anyio
async def test_asking_again_keeps_the_topic_and_takes_the_new_login(
    app_ui: UiContext, data_dir: Path, supervisor: Supervisor
) -> None:
    (data_dir / config.CONFIG_FILE).write_text(
        CONFIG + '[mqtt]\nhost = "192.0.2.30"\ntopic = "storms"\ndiscovery_prefix = "ha"\n',
        encoding="utf-8",
    )
    supervisor.body["data"] |= {"ssl": True, "port": 8883}
    async with through(app_ui) as client:
        token = csrf_of(await client.get("/settings"))
        assert (
            await client.post("/settings/mqtt/home-assistant", data={"csrf": token})
        ).status_code == 200
        broker = saved(data_dir)[0]["mqtt"]
        assert broker == {
            "host": "core-mosquitto",
            "port": 8883,
            "security": "tls",
            "topic": "storms",
            "discovery_prefix": "ha",
        }
        del supervisor.body["data"]["username"], supervisor.body["data"]["password"]
        await client.post("/settings/mqtt/home-assistant", data={"csrf": token})
    assert "mqtt" not in saved(data_dir)[1]


@pytest.mark.anyio
@pytest.mark.parametrize(("host", "forgotten"), [("192.0.2.30", True), ("core-mosquitto", False)])
async def test_sensors_on_another_broker_are_taken_out_of_it(
    app_ui: UiContext, data_dir: Path, host: str, forgotten: bool
) -> None:
    (data_dir / config.CONFIG_FILE).write_text(
        CONFIG + f'\n[mqtt]\nhost = "{host}"\n', encoding="utf-8"
    )
    service = Service(config.load(data_dir), data_dir, callback_key=b"k" * 32)
    publisher = SimpleNamespace(connected=True, forget=False)
    service.publisher = cast(Publisher, publisher)
    app_ui.service = service
    async with through(app_ui) as client:
        token = csrf_of(await client.get("/settings"))
        await client.post("/settings/mqtt/home-assistant", data={"csrf": token})
    assert publisher.forget is forgotten


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "body", "said"),
    [
        (400, {"result": "error", "message": "Service not enabled"}, "has no MQTT broker to share"),
        (403, {"result": "error", "message": "No access"}, "could not be asked (403)"),
        (200, ["not", "an", "object"], "gave an answer stormhook cannot read"),
        (200, {"result": "ok", "data": {"port": 1883}}, "gave an answer stormhook cannot read"),
        (200, httpx2.ConnectError("made-up detail"), "could not be asked (ConnectError)"),
    ],
)
async def test_a_broker_that_cannot_be_had_changes_nothing_and_says_why(
    app_ui: UiContext,
    data_dir: Path,
    supervisor: Supervisor,
    caplog: pytest.LogCaptureFixture,
    status: int,
    body: Any,
    said: str,
) -> None:
    before = saved(data_dir)
    supervisor.status, supervisor.body = status, body
    async with through(app_ui) as client:
        token = csrf_of(await client.get("/settings"))
        response = await client.post("/settings/mqtt/home-assistant", data={"csrf": token})
    assert response.status_code == 400
    assert said in html.unescape(response.text)
    assert "made-up detail" not in response.text + caplog.text
    assert TOKEN not in response.text + caplog.text
    assert saved(data_dir) == before


@pytest.mark.anyio
async def test_the_token_never_goes_through_a_proxy(
    supervisor: Supervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked_with: list[object] = []
    real = httpx2.AsyncClient

    def noted(**options: Any) -> httpx2.AsyncClient:
        # One set in the environment would be used, unless the client is told not to.
        asked_with.append(options.get("trust_env", True))
        return real(**options)

    monkeypatch.setattr("stormhook.home_assistant.httpx2.AsyncClient", noted)
    await HomeAssistant(
        TOKEN, address=OWN_ADDRESS, transport=httpx2.MockTransport(supervisor)
    ).broker()
    assert asked_with == [False]


@pytest.mark.anyio
async def test_without_a_way_to_ask_only_the_button_fails(
    app_ui: UiContext, supervisor: Supervisor
) -> None:
    app_ui.home_assistant = HomeAssistant(
        None, address=OWN_ADDRESS, transport=httpx2.MockTransport(supervisor)
    )
    async with through(app_ui) as client:
        token = csrf_of(await client.get("/settings"))
        response = await client.post("/settings/mqtt/home-assistant", data={"csrf": token})
    assert response.status_code == 400
    assert "did not let stormhook ask" in response.text
    assert supervisor.requests == []


@pytest.mark.anyio
async def test_the_broker_is_not_asked_for_without_the_forms_token(
    app_ui: UiContext, supervisor: Supervisor
) -> None:
    async with through(app_ui) as client:
        await client.get("/settings")
        assert (await client.post("/settings/mqtt/home-assistant", data={})).status_code == 403
    assert supervisor.requests == []


# The address callbacks come back to


@pytest.mark.anyio
async def test_a_cleared_callback_address_becomes_the_apps_own(
    app_ui: UiContext, data_dir: Path
) -> None:
    async with through(app_ui) as client:
        token = csrf_of(await client.get("/settings"))
        await client.post("/settings/general", data={"csrf": token, "base_url": ""})
        assert saved(data_dir)[0]["callbacks"]["base_url"] == OWN_ADDRESS
        own = "http://192.0.2.77:5002"
        await client.post("/settings/general", data={"csrf": token, "base_url": own})
        assert saved(data_dir)[0]["callbacks"]["base_url"] == own


def test_the_apps_own_address_is_its_name_on_home_assistants_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("socket.gethostname", lambda: "a1b2c3d4-stormhook")
    assert own_address(5002) == "http://a1b2c3d4-stormhook:5002"


def test_the_first_start_fills_the_callback_address_in(tmp_path: Path) -> None:
    fill_address(tmp_path, OWN_ADDRESS)
    assert saved_config(tmp_path).callbacks.base_url == OWN_ADDRESS
    # One already there is left alone: it may be typed in for a reason.
    fill_address(tmp_path, "http://another:5002")
    assert saved_config(tmp_path).callbacks.base_url == OWN_ADDRESS


def test_an_address_that_cannot_be_saved_does_not_stop_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fails(*args: object) -> None:
        raise PermissionError("made-up detail")

    monkeypatch.setattr("stormhook.config.save", fails)
    fill_address(tmp_path, OWN_ADDRESS)
    assert "PermissionError" in caplog.text
    assert "made-up detail" not in caplog.text


@pytest.mark.anyio
async def test_the_targets_page_says_where_home_assistant_is_from_the_app(
    app_ui: UiContext,
) -> None:
    async with through(app_ui) as client:
        page = (await client.get("/targets")).text
        form = (await client.get("/triggers/new")).text
    assert "http://homeassistant:8123/api/webhook/" in page
    assert "local_only: false" in page
    # The target it has goes to another address, which a new one starts from.
    for text in (page, form):
        assert 'data-base="http://192.0.2.20:8123"' in text


@pytest.mark.anyio
async def test_a_first_target_in_the_app_starts_from_home_assistants_own_address(
    app_ui: UiContext, data_dir: Path
) -> None:
    (data_dir / config.CONFIG_FILE).write_text(CONFIG.split("[[targets]]")[0], encoding="utf-8")
    (data_dir / config.SECRETS_FILE).write_text("", encoding="utf-8")
    async with through(app_ui) as client:
        page = (await client.get("/targets")).text
    assert 'data-base="http://homeassistant:8123"' in page


# What Home Assistant is told about the app


FOLDER = Path(__file__).parent.parent / "home-assistant"


def listed(key: str) -> str:
    """Return one plain setting from the app's config.yaml, which nothing here can parse."""
    text = (FOLDER / "config.yaml").read_text(encoding="utf-8")
    found = re.search(rf'^{key}: "?([^"\n]*)"?$', text, re.MULTILINE)
    assert found, f"config.yaml has no {key}"
    return found[1]


def test_home_assistant_looks_where_the_app_listens() -> None:
    assert listed("ingress") == "true"
    assert listed("ingress_port") == str(DEFAULT_PORT)
    # Home Assistant opens the pages once this check passes. NONE never does, and it
    # does not count as having none. Not /health, which fails for a stale source as
    # well: a restart then would only lose the failure email.
    dockerfile = (FOLDER / "Dockerfile").read_text(encoding="utf-8")
    check = re.search(r"^HEALTHCHECK (?:.*\\\n)*.*$", dockerfile, re.MULTILINE)
    assert check
    assert "NONE" not in check[0] and "/health" not in check[0]
    assert f"('127.0.0.1', {DEFAULT_PORT})" in check[0]
    # Nothing for the network at large, and nothing for people who are not administrators.
    text = (FOLDER / "config.yaml").read_text(encoding="utf-8")
    assert not re.search(r"^(ports|host_network|hassio_api|privileged):", text, re.M)
    assert listed("panel_admin") == "true"
    # Home Assistant's own API, for the notifications about stormhook's own failures.
    assert listed("homeassistant_api") == "true"


def test_the_app_makes_notifications_only_with_its_token() -> None:
    address = "http://a1b2c3d4-stormhook:5002"
    assert HomeAssistant(None, address=address).notifier() is None
    assert HomeAssistant("made-up-supervisor-token", address=address).notifier() is not None


def test_home_assistant_lists_the_app_from_this_repository() -> None:
    # Home Assistant refuses a repository without this file, and lists nothing without a name.
    lines = (FOLDER.parent / "repository.yaml").read_text(encoding="utf-8").splitlines()
    assert "name: stormhook" in lines
    assert f"url: {listed('url')}" in lines


MISSES_THE_FIRST_STOP = """
missed=
trap '[ -z "$missed" ] || exit 0; missed=1' TERM
echo serving >> "$SAID"
while :; do sleep 0.05; done
"""
# What uvicorn does: it stops in good order, whether told once or again, then ends by the
# signal it got.
STOPS_IN_ORDER = """
stop() { trap '' TERM; sleep 0.3; echo stopped >> "$SAID"; trap - TERM; kill $$; }
trap stop TERM
echo serving >> "$SAID"
while :; do sleep 0.05; done
"""


@pytest.fixture
def started(tmp_path: Path) -> Iterator[Callable[..., subprocess.Popen[str]]]:
    """Run start.sh as root would, with everything it calls made up but the shell."""
    commands = tmp_path / "commands"
    commands.mkdir()
    noted = 'echo {0} "$@" >> "$SAID"\n'
    made_up = {
        "id": 'echo "${RUNS_AS:-0}"\n',
        "python": noted.format("python"),
        "chown": noted.format("chown"),
        "setpriv": noted.format("setpriv")
        + 'while [ "$1" != --no-new-privs ]; do shift; done\n'
        + 'shift\nRUNS_AS=10001 exec "$@"\n',
    }
    running: list[subprocess.Popen[str]] = []

    def start(
        stormhook: str, script: Path = FOLDER / "start.sh", **others: str
    ) -> subprocess.Popen[str]:
        for name, body in {**made_up, "stormhook": stormhook, **others}.items():
            (commands / name).write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
            (commands / name).chmod(0o755)
        path = f"{commands}{os.pathsep}{os.environ['PATH']}"
        app = subprocess.Popen(
            ["/bin/sh", str(script)],
            env={"PATH": path, "SAID": str(tmp_path / "said")},
            text=True,
            # So that nothing it started is left behind either, should a test fail.
            start_new_session=True,
        )
        running.append(app)
        return app

    yield start
    for app in running:
        if sys.platform != "win32":
            with contextlib.suppress(ProcessLookupError):
                os.killpg(app.pid, signal.SIGKILL)
        app.wait()


def said(tmp_path: Path, last: str) -> list[str]:
    """Return what start.sh and stormhook did, once ``last`` is among it."""
    for _ in range(500):
        with contextlib.suppress(FileNotFoundError):
            lines = (tmp_path / "said").read_text(encoding="utf-8").splitlines()
            if any(line.startswith(last) for line in lines):
                return lines
        time.sleep(0.02)
    pytest.fail(f"it never got to {last}")


needs_a_shell = pytest.mark.skipif(sys.platform == "win32", reason="start.sh runs on Linux only")


@needs_a_shell
def test_the_app_gives_root_up_before_stormhook_runs(
    started: Callable[..., subprocess.Popen[str]], tmp_path: Path
) -> None:
    app = started('echo stormhook "$RUNS_AS" "$@" >> "$SAID"\n')
    assert app.wait(10) == 0
    script = str(FOLDER / "start.sh")
    assert said(tmp_path, "stormhook") == [
        "python -P -m stormhook.home_assistant /config /data",
        "chown -R stormhook:stormhook /data",
        "setpriv --reuid stormhook --regid stormhook --init-groups --no-new-privs"
        f" /bin/sh {script}",
        "stormhook 10001 --home-assistant --host 0.0.0.0 --data-dir /data",
    ]


@needs_a_shell
def test_a_stop_does_not_wait_for_what_comes_before_stormhook(
    started: Callable[..., subprocess.Popen[str]], tmp_path: Path
) -> None:
    app = started('echo stormhook >> "$SAID"\n', python='echo taking >> "$SAID"\nexec sleep 60\n')
    said(tmp_path, "taking")
    app.terminate()
    assert app.wait(5) == 0
    assert (tmp_path / "said").read_text(encoding="utf-8") == "taking\n"


@needs_a_shell
def test_a_stop_as_root_is_given_up_keeps_stormhook_from_starting(
    started: Callable[..., subprocess.Popen[str]], tmp_path: Path
) -> None:
    text = (FOLDER / "start.sh").read_text(encoding="utf-8")
    last = "    exec setpriv"
    assert text.count(last) == 1
    slow = tmp_path / "slow.sh"
    slow.write_text(
        text.replace(last, f'    echo ready >> "$SAID"\n    sleep 0.5\n{last}'), encoding="utf-8"
    )
    app = started('echo stormhook >> "$SAID"\n', slow)
    said(tmp_path, "ready")
    app.terminate()
    assert app.wait(5) == 0
    assert "stormhook" not in said(tmp_path, "ready")


@needs_a_shell
def test_settings_that_cannot_be_taken_in_keep_stormhook_from_starting(
    started: Callable[..., subprocess.Popen[str]], tmp_path: Path
) -> None:
    app = started('echo stormhook >> "$SAID"\n', python='echo taking >> "$SAID"\nexit 1\n')
    assert app.wait(5) == 1
    assert (tmp_path / "said").read_text(encoding="utf-8") == "taking\n"


@needs_a_shell
def test_a_stop_before_stormhook_listens_for_one_is_not_an_error(
    started: Callable[..., subprocess.Popen[str]], tmp_path: Path
) -> None:
    # Home Assistant shows an app that ends by the signal it sent as failed.
    app = started('echo loading >> "$SAID"\nexec sleep 60\n')
    said(tmp_path, "loading")
    app.terminate()
    assert app.wait(10) == 0


@needs_a_shell
def test_a_stop_waits_for_stormhook_and_is_not_an_error(
    started: Callable[..., subprocess.Popen[str]], tmp_path: Path
) -> None:
    app = started(STOPS_IN_ORDER)
    said(tmp_path, "serving")
    app.terminate()
    assert app.wait(10) == 0
    assert "stopped" in (tmp_path / "said").read_text(encoding="utf-8")


@needs_a_shell
def test_a_stop_as_stormhook_is_started_waits_for_it_too(
    started: Callable[..., subprocess.Popen[str]], tmp_path: Path
) -> None:
    text = (FOLDER / "start.sh").read_text(encoding="utf-8")
    assert text.count(" &\n") == 1
    slow = tmp_path / "slow.sh"
    slow.write_text(text.replace(" &\n", " &\nsleep 0.5\n"), encoding="utf-8")
    app = started(STOPS_IN_ORDER, slow)
    said(tmp_path, "serving")
    app.terminate()
    assert app.wait(10) == 0
    assert "stopped" in (tmp_path / "said").read_text(encoding="utf-8")


@needs_a_shell
def test_a_stop_that_went_missing_is_sent_again(
    started: Callable[..., subprocess.Popen[str]], tmp_path: Path
) -> None:
    # As one does that comes while the shell is still becoming the command it runs.
    app = started(MISSES_THE_FIRST_STOP)
    said(tmp_path, "serving")
    app.terminate()
    assert app.wait(5) == 0


@needs_a_shell
def test_stormhook_failing_is_an_error(
    started: Callable[..., subprocess.Popen[str]],
) -> None:
    assert started("exit 3\n").wait(10) == 3


# Bringing settings across


OLD = (
    CONFIG
    + '\n[mqtt]\nhost = "192.0.2.30"\ntopic = "storms"\n'
    + '\n[email]\nsmtp_host = "smtp.example.com"\n'
)
OLD_SECRETS = (
    SECRETS
    + "\n[location]\nlatitude = 35.2226\nlongitude = -97.4395\n"
    + '\n[contact]\nemail = "someone@example.com"\n'
    + '\n[mqtt]\nusername = "storm-user"\npassword = "broker-secret-value"\n'
    + '\n[ui]\npassword_hash = "scrypt$16384$8$1$made$up"\n'
)


@pytest.fixture
def shared(tmp_path: Path) -> Path:
    path = tmp_path / "shared"
    path.mkdir()
    (path / config.CONFIG_FILE).write_text(OLD, encoding="utf-8")
    (path / config.SECRETS_FILE).write_text(OLD_SECRETS, encoding="utf-8")
    return path


@pytest.fixture
def empty(tmp_path: Path) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    return path


def test_copied_settings_are_taken_in_and_the_copies_removed(
    shared: Path, empty: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    take_settings(shared, empty, OWN_ADDRESS)
    assert list(shared.iterdir()) == []
    new = config.load(empty)
    old = config.parse_config(tomllib.loads(OLD))
    assert new.config.triggers == old.triggers
    assert new.config.targets == old.targets
    assert new.config.email == old.email
    assert new.secrets.contact is not None
    assert new.secrets.location is not None
    assert new.target_url("ha") == "http://192.0.2.20:8123/api/webhook/made-up-webhook-id-wxyz"
    # The old address is another machine's, Home Assistant signs people in, and two
    # copies publishing the same sensors would keep cutting each other off.
    assert new.config.callbacks.base_url == OWN_ADDRESS
    assert new.secrets.ui is None
    assert new.config.mqtt is None and new.secrets.mqtt is None
    assert "sensors are off" in caplog.text
    for private in ("35.2226", "someone@example.com", "broker-secret-value", "made-up-webhook"):
        assert private not in caplog.text


def test_settings_are_taken_in_after_a_first_start_with_nothing_set(
    shared: Path, empty: Path
) -> None:
    fill_address(empty, OWN_ADDRESS)
    take_settings(shared, empty, OWN_ADDRESS)
    assert config.load(empty).config.triggers
    assert list(shared.iterdir()) == []


def test_settings_already_there_are_never_replaced(
    shared: Path, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    before = saved(data_dir)
    take_settings(shared, data_dir, OWN_ADDRESS)
    assert saved(data_dir) == before
    assert len(list(shared.iterdir())) == 2
    assert "already has settings" in caplog.text


@pytest.mark.parametrize(
    "callbacks", ["timeout_seconds = 900", 'base_url = "http://192.0.2.77:5002"']
)
def test_what_was_set_for_callbacks_alone_is_not_replaced_either(
    shared: Path, empty: Path, callbacks: str
) -> None:
    (empty / config.CONFIG_FILE).write_text(f"[callbacks]\n{callbacks}\n", encoding="utf-8")
    fill_address(empty, OWN_ADDRESS)
    before = config.load(empty)
    take_settings(shared, empty, OWN_ADDRESS)
    assert config.load(empty) == before
    assert len(list(shared.iterdir())) == 2


@pytest.mark.parametrize("missing", [config.CONFIG_FILE, config.SECRETS_FILE])
def test_one_file_alone_is_not_taken_in(
    shared: Path, empty: Path, caplog: pytest.LogCaptureFixture, missing: str
) -> None:
    (shared / missing).unlink()
    take_settings(shared, empty, OWN_ADDRESS)
    assert list(empty.iterdir()) == []
    assert len(list(shared.iterdir())) == 1
    assert f"{missing} is missing" in caplog.text


@pytest.mark.parametrize("saved_first", [0, 1])
def test_taking_settings_in_starts_over_after_it_was_cut_short(
    shared: Path, empty: Path, monkeypatch: pytest.MonkeyPatch, saved_first: int
) -> None:
    writes = 0

    def full_disk(path: Path, text: str, *, private: bool) -> None:
        nonlocal writes
        if writes == saved_first:
            raise OSError("made-up detail")
        writes += 1
        write_atomic(path, text, private=private)

    with monkeypatch.context() as patched:
        patched.setattr("stormhook.config.write_atomic", full_disk)
        with pytest.raises(OSError, match="made-up"):
            take_settings(shared, empty, OWN_ADDRESS)
    assert len(list(shared.iterdir())) == 2
    take_settings(shared, empty, OWN_ADDRESS)
    assert config.load(empty).config.triggers
    assert config.load(empty).target_url("ha") is not None
    assert list(shared.iterdir()) == []
    assert {p.name for p in empty.iterdir()} == {config.CONFIG_FILE, config.SECRETS_FILE}


def test_what_was_cut_short_is_forgotten_but_said_once_the_copies_are_gone(
    shared: Path, empty: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (empty / UNFINISHED).touch()
    for copy in shared.iterdir():
        copy.rename(empty / copy.name)
    take_settings(shared, empty, OWN_ADDRESS)
    assert not (empty / UNFINISHED).exists()
    assert "cut short" in caplog.text


@pytest.mark.parametrize("missing", [config.CONFIG_FILE, config.SECRETS_FILE])
def test_what_was_cut_short_does_not_run_on_half_of_the_copies(
    shared: Path, empty: Path, missing: str
) -> None:
    # Without its triggers stormhook would watch nothing, and look as if it did.
    (empty / UNFINISHED).touch()
    kept = (shared / missing).rename(empty.parent / missing)
    with pytest.raises(config.ConfigError, match=f"{missing}: is missing"):
        take_settings(shared, empty, OWN_ADDRESS)
    kept.rename(shared / missing)
    take_settings(shared, empty, OWN_ADDRESS)
    assert config.load(empty).config.triggers
    assert not (empty / UNFINISHED).exists()


def test_a_secrets_file_left_behind_is_still_pointed_out(
    shared: Path, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (shared / config.CONFIG_FILE).unlink()
    take_settings(shared, data_dir, OWN_ADDRESS)
    assert "already has settings" in caplog.text
    assert "is missing" not in caplog.text


def test_nothing_shared_says_nothing(
    tmp_path: Path, empty: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    take_settings(tmp_path / "no-such-folder", empty, OWN_ADDRESS)
    assert list(empty.iterdir()) == []
    assert caplog.text == ""


def test_a_copy_that_cannot_be_removed_is_said(
    shared: Path, empty: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real = Path.unlink

    def fails(self: Path, missing_ok: bool = False) -> None:
        if self.parent == shared:
            raise PermissionError("made-up detail")
        real(self, missing_ok)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", fails)
        take_settings(shared, empty, OWN_ADDRESS)
    assert config.load(empty).config.triggers
    assert "secrets.toml" in caplog.text and "delete" in caplog.text


def test_the_copy_with_secrets_is_removed_first(
    shared: Path, empty: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Path.unlink
    removed = []

    def noted(self: Path, missing_ok: bool = False) -> None:
        if self.parent == shared:
            removed.append(self.name)
        real(self, missing_ok)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", noted)
        take_settings(shared, empty, OWN_ADDRESS)
    assert removed == [config.SECRETS_FILE, config.CONFIG_FILE]


def test_copies_that_are_not_valid_stop_the_start_and_stay(shared: Path, empty: Path) -> None:
    (shared / config.CONFIG_FILE).write_text("[callbacks]\ntypo = 1\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "stormhook.home_assistant", str(shared), str(empty)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "the copied config.toml: callbacks.typo" in result.stderr
    assert "Traceback" not in result.stderr
    assert len(list(shared.iterdir())) == 2
    assert list(empty.iterdir()) == []


def test_settings_that_cannot_be_saved_stop_the_start(
    shared: Path, empty: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fails(*args: object) -> None:
        raise PermissionError("made-up detail")

    monkeypatch.setattr("stormhook.config.save", fails)
    monkeypatch.setattr("sys.argv", ["stormhook", str(shared), str(empty)])
    with pytest.raises(SystemExit) as caught:
        prepare()
    assert caught.value.code == 1
    assert "could not be taken in (PermissionError)" in caplog.text
    assert "made-up detail" not in caplog.text
    assert len(list(shared.iterdir())) == 2


def test_the_command_takes_settings_in(shared: Path, empty: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "stormhook.home_assistant", str(shared), str(empty)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert config.load(empty).config.triggers


def test_getting_ready_loads_none_of_the_server(shared: Path, empty: Path) -> None:
    # It runs as root, so it loads no more than it uses.
    code = (
        "import sys; from stormhook.home_assistant import main; main();"
        " print([m for m in ('uvicorn', 'stormhook.__main__', 'stormhook.ui') if m in sys.modules])"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(shared), str(empty)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"
    assert config.load(empty).config.triggers
