"""stormhook as a Home Assistant app: its pages under the path Home Assistant gives them."""

import html
import logging
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from starlette.types import Receive, Scope, Send

from stormhook import config
from stormhook.__main__ import DEFAULT_PORT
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
from stormhook.storage import write_atomic
from stormhook.ui import SetupState, UiContext, auth

CODE = "12345-67890"
PASSWORD = "a long enough password"
# Made up, in the shape of the path Home Assistant shows an app under.
PREFIX = "/api/hassio_ingress/made-up_token"
TOKEN = "made-up-supervisor-token"
BROKER_PASSWORD = "made-up-broker-password"
OWN_ADDRESS = "http://a1b2c3d4-stormhook:5002"

ADDRESS = re.compile(r'\b(?:href|src|action|hx-get|hx-post|data-next|data-boot-url)="([^"]*)"')
PAGES = (
    "/",
    "/settings",
    "/targets",
    "/triggers",
    "/triggers/new",
    "/triggers/tornado/edit",
    "/history",
    "/account",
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
        key=auth.session_key(b"k" * 32),
        restart=lambda: None,
        setup=SetupState(CODE),
        boot="first",
    )


def csrf_of(response: httpx2.Response) -> str:
    found = re.search(r'name="csrf" value="([^"]+)"', response.text)
    assert found, response.text
    return found.group(1)


def alone(ui: UiContext) -> httpx2.AsyncClient:
    """Return a client of the UI as the container serves it, at the root."""
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=create_app(None, ui=ui)),
        base_url="http://stormhook.test",
        headers={"accept": "text/html"},
        follow_redirects=False,
    )


def addresses(response: httpx2.Response) -> Iterator[str]:
    found = ADDRESS.findall(response.text)
    assert found, response.text
    yield from found


# Pages at the root, and under a path


@pytest.mark.anyio
async def test_every_address_on_the_containers_pages_is_at_the_root(data_dir: Path) -> None:
    async with alone(ui_for(data_dir)) as client:
        token = csrf_of(await client.get("/setup"))
        response = await client.post(
            "/setup", data={"csrf": token, "code": CODE, "password": PASSWORD, "again": PASSWORD}
        )
        assert (response.status_code, response.headers["location"]) == (303, "/")
        for path in PAGES:
            for address in addresses(await client.get(path)):
                assert re.match(r"/(?!static/static|api)", address), (path, address)
        assert {cookie.path for cookie in client.cookies.jar} == {"/"}


def test_no_page_or_script_has_an_address_of_its_own() -> None:
    """Every address in a template starts with the path, and no script names one."""
    ui = Path(__file__).parent.parent / "stormhook" / "ui"
    for template in sorted((ui / "templates").glob("*.html")):
        text = template.read_text(encoding="utf-8")
        for address in ADDRESS.findall(text):
            assert address.startswith(("{{ root }}/", "{{ next }}")), (template.name, address)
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
    ui: UiContext, *, peer: str = PROXY, prefix: str | None = PREFIX, **headers: str
) -> httpx2.AsyncClient:
    """Return a client whose requests come from ``peer``, as Home Assistant passes them on.

    It takes its own path off each address and says what that was in a header.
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
        for path in PAGES[:-3]:  # Not the password page, nor what is not there.
            response = await client.get(path)
            assert response.status_code == 200, path
            for address in addresses(response):
                assert address.startswith(f"{PREFIX}/"), (path, address)
        assert (await client.get("/static/style.css")).status_code == 200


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
    # Home Assistant and its other apps share one address, and so its cookies, and a
    # stormhook in Docker on the same machine sends its own for the whole of it.
    async with through(app_ui) as client:
        client.cookies.set(auth.CSRF_COOKIE, "the-containers", domain="homeassistant.test")
        token = csrf_of(await client.get("/settings"))
        assert token != "the-containers"
        paths = {cookie.name: cookie.path for cookie in client.cookies.jar}
        assert paths == {auth.CSRF_COOKIE: "/", auth.APP_CSRF_COOKIE: PREFIX}
        response = await client.post("/settings/location", data={"csrf": token})
        assert response.status_code == 200


@pytest.mark.anyio
async def test_the_password_pages_are_gone_inside_home_assistant(app_ui: UiContext) -> None:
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


@pytest.mark.anyio
async def test_the_health_check_and_callbacks_answer_everyone(app_ui: UiContext) -> None:
    async with through(app_ui, peer="172.30.32.1", prefix=None) as client:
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
async def test_home_assistant_may_show_the_pages_in_its_frame(
    app_ui: UiContext, data_dir: Path
) -> None:
    async with through(app_ui) as client:
        headers = (await client.get("/")).headers
        assert "frame-ancestors 'self'" in headers["content-security-policy"]
        assert headers["x-frame-options"] == "SAMEORIGIN"
    async with alone(ui_for(data_dir)) as client:
        headers = (await client.get("/setup")).headers
        assert "frame-ancestors 'none'" in headers["content-security-policy"]
        assert headers["x-frame-options"] == "DENY"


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


@pytest.mark.anyio
async def test_the_container_has_no_broker_to_ask_for(data_dir: Path) -> None:
    async with alone(ui_for(data_dir)) as client:
        token = csrf_of(await client.get("/setup"))
        await client.post(
            "/setup", data={"csrf": token, "code": CODE, "password": PASSWORD, "again": PASSWORD}
        )
        assert "Use Home Assistant's broker" not in (await client.get("/settings")).text
        response = await client.post("/settings/mqtt/home-assistant", data={"csrf": token})
        assert response.status_code == 404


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
    assert "http://homeassistant:8123/api/webhook/" in page
    assert "local_only: false" in page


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
    # Not /health, which fails for a stale source as well: a restart then would only
    # lose the failure email.
    assert listed("watchdog") == f"tcp://[HOST]:[PORT:{DEFAULT_PORT}]"
    dockerfile = (FOLDER / "Dockerfile").read_text(encoding="utf-8")
    assert "HEALTHCHECK NONE" in dockerfile
    # Nothing for the network at large, and nothing for people who are not administrators.
    text = (FOLDER / "config.yaml").read_text(encoding="utf-8")
    assert not re.search(
        r"^(ports|host_network|homeassistant_api|hassio_api|privileged):", text, re.M
    )
    assert listed("panel_admin") == "true"


def test_the_app_gives_root_up_and_runs_as_the_app() -> None:
    script = (FOLDER / "start.sh").read_text(encoding="utf-8")
    assert "\r" not in script
    last = " ".join(script.partition("\nexec ")[2].replace("\\\n", "").split())
    user, _, command = last.partition(" stormhook --home-assistant ")
    assert user == ("setpriv --reuid stormhook --regid stormhook --init-groups --no-new-privs")
    assert command == "--host 0.0.0.0 --data-dir /data"
    # Stopped while it is still getting ready, it has not failed either.
    assert script.index("trap 'exit 0' TERM") < script.index("python -P")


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


def test_what_was_cut_short_is_forgotten_once_the_copies_are_gone(
    shared: Path, empty: Path, data_dir: Path
) -> None:
    (empty / UNFINISHED).touch()
    for copy in shared.iterdir():
        copy.rename(empty / copy.name)
    take_settings(shared, empty, OWN_ADDRESS)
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
    shared: Path, empty: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails(*args: object) -> None:
        raise PermissionError("made-up detail")

    monkeypatch.setattr("stormhook.config.save", fails)
    monkeypatch.setattr("sys.argv", ["stormhook", str(shared), str(empty)])
    with pytest.raises(SystemExit) as caught:
        prepare()
    assert "PermissionError" in str(caught.value.code)
    assert "made-up detail" not in str(caught.value.code)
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
