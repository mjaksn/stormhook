import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
import uvicorn

from stormhook import config, mqtt
from stormhook.__main__ import load_settings, make_service
from stormhook.home_assistant import HomeAssistant
from stormhook.home_assistant import main as prepare
from stormhook.poller import AlertsPoller
from stormhook.ui import UiContext

# Invented, like everything in the configuration tests.
WEBHOOK_ID = "stormhook-test-3f6a9d2e7b1c4085"


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "stormhook", *args], capture_output=True, text=True, check=False
    )


def test_a_missing_data_dir_stops_before_serving(tmp_path: Path) -> None:
    result = run("--data-dir", str(tmp_path / "typo"))
    assert result.returncode == 2
    assert "is not a directory" in result.stderr


def test_a_bad_configuration_stops_with_one_line_and_no_secret(tmp_path: Path) -> None:
    (tmp_path / config.SECRETS_FILE).write_text(
        f'[targets.ha]\nurl = "http://homeassistant.example.com/api/webhook/{WEBHOOK_ID}?x=1"\n',
        encoding="utf-8",
    )
    result = run("--data-dir", str(tmp_path))
    assert result.returncode == 1
    # One line, with its time like every other, since it says why the app is down.
    (line,) = result.stderr.strip().splitlines()
    when = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[+-]\d{4}"
    assert re.match(when + " CRITICAL: stormhook: secrets.toml: targets.ha.url", line)
    assert "Traceback" not in result.stderr
    assert WEBHOOK_ID not in result.stderr


def test_a_first_run_says_so_and_names_what_is_missing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    settings = load_settings(tmp_path)
    assert settings.config.triggers == []
    messages = [r.getMessage() for r in caplog.records]
    assert messages[0].startswith("No configuration in ")
    assert messages[1:] == settings.problems()


def test_loading_logs_problems_but_no_values(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / config.CONFIG_FILE).write_text(
        '[[targets]]\nid = "ha"\nname = "Home Assistant"\n', encoding="utf-8"
    )
    (tmp_path / config.SECRETS_FILE).write_text(
        "[location]\nlatitude = 35.2226\nlongitude = -97.4395\n"
        '[contact]\nemail = "someone@example.com"\n'
        f'[targets.ha]\nurl = "http://homeassistant.example.com/api/webhook/{WEBHOOK_ID}"\n',
        encoding="utf-8",
    )
    caplog.set_level(logging.INFO, logger="stormhook")
    load_settings(tmp_path)
    assert caplog.records[0].getMessage().startswith("Read config.toml and secrets.toml from ")
    assert len(caplog.records) == 1
    for private in (WEBHOOK_ID, "someone@example.com", "35.2226"):
        assert private not in caplog.text


def test_no_service_without_a_location_and_contact(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    assert make_service(load_settings(tmp_path), tmp_path) is None
    assert caplog.records[-1].getMessage() == (
        "Not polling any source until a location and a contact address are set"
    )


def test_a_service_polling_alerts_once_both_are_set(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / config.SECRETS_FILE).write_text(
        "[location]\nlatitude = 35.2226\nlongitude = -97.4395\n"
        '[contact]\nemail = "someone@example.com"\n',
        encoding="utf-8",
    )
    caplog.set_level(logging.INFO, logger="stormhook")
    service = make_service(load_settings(tmp_path), tmp_path)
    assert service is not None
    assert [type(s) for s in service.sources] == [AlertsPoller]
    # The start-up log says which sources are read, so a trigger whose source is not
    # polled shows there.
    assert caplog.records[-1].getMessage() == "Polling nws.alerts"


def test_the_sensors_are_published_only_with_a_broker_set(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / config.SECRETS_FILE).write_text(
        "[location]\nlatitude = 35.2226\nlongitude = -97.4395\n"
        '[contact]\nemail = "someone@example.com"\n'
        '[mqtt]\nusername = "storm-user"\npassword = "broker-secret"\n',
        encoding="utf-8",
    )
    caplog.set_level(logging.INFO, logger="stormhook")
    without = make_service(load_settings(tmp_path), tmp_path)
    assert without is not None and without.publisher is None
    (tmp_path / config.CONFIG_FILE).write_text('[mqtt]\nhost = "192.0.2.30"\n', encoding="utf-8")
    service = make_service(load_settings(tmp_path), tmp_path)
    assert service is not None and service.publisher is not None
    for private in ("192.0.2.30", "storm-user", "broker-secret"):
        assert private not in caplog.text


def test_stopped_polling_ends_the_process_with_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A failing health check restarts nothing; an error exit is what Home Assistant's
    # watchdog acts on.
    import stormhook.__main__ as entry

    stops: list[object] = []
    from stormhook.app import create_app as real_create_app

    def capture(poller: object = None, *, on_stop: object = None, **kwargs: object) -> object:
        stops.append(on_stop)
        return real_create_app(None)

    class Server:
        def __init__(self, server_config: object) -> None:
            self.should_exit = False
            self.started = True

        def run(self) -> None:
            stop = stops[0]
            assert callable(stop)
            stop()
            assert self.should_exit

    monkeypatch.setattr("stormhook.__main__.create_app", capture)
    monkeypatch.setattr("uvicorn.Server", Server)
    with pytest.raises(SystemExit) as caught:
        entry.main(["--data-dir", str(tmp_path)])
    assert caught.value.code == 1
    assert "stormhook: polling stopped; exiting so it can be restarted" in caplog.text


def test_ctrl_c_ends_without_a_traceback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import stormhook.__main__ as entry

    class Server:
        def __init__(self, server_config: object) -> None:
            self.should_exit = False
            self.started = True

        def run(self) -> None:
            # What uvicorn does after a graceful shutdown on SIGINT.
            raise KeyboardInterrupt

    monkeypatch.setattr("uvicorn.Server", Server)
    entry.main(["--data-dir", str(tmp_path)])


# Fixes from the fifteenth review

TORNADO_TRIGGER = """
[[targets]]
id = "ha"
name = "Home Assistant"

[[triggers]]
id = "tornado"
name = "Tornado warning"
target = "ha"
report = ["started"]
source = "nws.alerts"
events = ["Tornado Warning"]
"""


def _serve_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> dict[str, object]:
    import stormhook.__main__ as entry
    from stormhook.app import create_app as real_create_app

    seen: dict[str, object] = {}

    def capture(poller: object = None, **kwargs: object) -> object:
        seen.update(kwargs, poller=poller)
        return real_create_app(None)

    class Server:
        def __init__(self, server_config: object) -> None:
            seen["server"] = server_config
            self.should_exit = False
            self.started = True

        def run(self) -> None:
            pass

    monkeypatch.setattr("stormhook.__main__.create_app", capture)
    monkeypatch.setattr("uvicorn.Server", Server)
    entry.main(["--data-dir", str(tmp_path), *args])
    return seen


def _leftover(directory: Path) -> Path:
    """Make a temporary file as a write cut short an hour ago would have left it."""
    path = directory / ".secrets.toml.0123456789abcdef.tmp"
    path.write_text(f'url = "http://ha.example.com/api/webhook/{WEBHOOK_ID}"\n', encoding="utf-8")
    then = time.time() - 3600
    os.utime(path, (then, then))
    return path


def test_a_start_removes_what_an_earlier_write_left_and_says_how_many(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = _leftover(tmp_path)
    caplog.set_level(logging.INFO, logger="stormhook")
    _serve_once(tmp_path, monkeypatch)
    assert not path.exists()
    said = [r.getMessage() for r in caplog.records if "temporary" in r.getMessage()]
    assert said == ["Removed 1 temporary file an earlier write left behind"]


def test_a_start_says_when_what_an_earlier_write_left_cannot_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("stormhook.__main__.remove_stale", lambda directory: (0, 2))
    seen = _serve_once(tmp_path, monkeypatch)
    assert "poller" in seen
    said = [r for r in caplog.records if "temporary" in r.getMessage()]
    assert [r.levelno for r in said] == [logging.WARNING]
    assert said[0].getMessage().startswith("Could not remove 2 temporary files ")


def test_a_start_goes_on_when_the_directory_cannot_be_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(directory: Path) -> tuple[int, int]:
        raise PermissionError(13, "Permission denied", str(directory))

    monkeypatch.setattr("stormhook.__main__.remove_stale", refuse)
    seen = _serve_once(tmp_path, monkeypatch)
    assert "poller" in seen
    said = [r for r in caplog.records if "temporary" in r.getMessage()]
    assert [r.levelno for r in said] == [logging.WARNING]
    assert "PermissionError" in said[0].getMessage()
    assert str(tmp_path) not in said[0].getMessage()


def test_a_test_email_removes_nothing(tmp_path: Path) -> None:
    import stormhook.__main__ as entry

    # A second process beside the one serving, whose writes are not this one's to judge.
    path = _leftover(tmp_path)
    with pytest.raises(SystemExit):
        entry.main(["--data-dir", str(tmp_path), "--test-email"])
    assert path.exists()


# What a trigger on each source and product says it reads.
READS = [
    'source = "nws.alerts"\nevents = ["Tornado Warning"]',
    'source = "nws.forecast"\nmetric = "min_temperature"\nbelow = 32\nwithin_hours = 24',
    'source = "spc.outlook"\nproduct = "categorical"\nday = "tomorrow"\nat_least = "ENH"',
    'source = "spc.outlook"\nproduct = "tornado"\nday = "tomorrow"\nat_least_percent = 10',
    'source = "spc.md"',
]


@pytest.mark.parametrize("reads", READS)
def test_the_app_is_told_when_a_trigger_needs_polling_that_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reads: str
) -> None:
    text = TORNADO_TRIGGER.replace('source = "nws.alerts"\nevents = ["Tornado Warning"]', reads)
    assert reads in text
    (tmp_path / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    seen = _serve_once(tmp_path, monkeypatch)
    assert seen["poller"] is None
    assert seen["needs_polling"] is True


def test_nothing_needs_polling_without_a_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _serve_once(tmp_path, monkeypatch)["needs_polling"] is False


def test_a_server_that_never_started_exits_with_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import stormhook.__main__ as entry

    class Server:
        def __init__(self, server_config: object) -> None:
            self.should_exit = False
            self.started = False

        def run(self) -> None:
            pass

    monkeypatch.setattr("uvicorn.Server", Server)
    with pytest.raises(SystemExit) as caught:
        entry.main(["--data-dir", str(tmp_path)])
    assert caught.value.code == 1
    assert "stormhook: the server did not start" in caplog.text


def test_a_start_that_fails_inside_uvicorn_exits_with_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Through the real server: an application whose start-up fails is never served,
    # and the process must not end as if it had been.
    import contextlib
    from collections.abc import AsyncIterator

    from fastapi import FastAPI

    import stormhook.__main__ as entry

    @contextlib.asynccontextmanager
    async def broken(app: FastAPI) -> AsyncIterator[None]:
        raise RuntimeError("start-up failed")
        yield

    def build(poller: object = None, **kwargs: object) -> FastAPI:
        return FastAPI(lifespan=broken)

    monkeypatch.setattr("stormhook.__main__.create_app", build)
    with pytest.raises(SystemExit) as caught:
        entry.main(["--data-dir", str(tmp_path), "--port", "0"])
    # uvicorn exits with its own status here; the check in serve backs it up.
    assert caught.value.code not in (0, None)


def test_the_sensors_sign_in_with_the_saved_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / config.CONFIG_FILE).write_text('[mqtt]\nhost = "192.0.2.30"\n', encoding="utf-8")
    (tmp_path / config.SECRETS_FILE).write_text(
        "[location]\nlatitude = 35.2226\nlongitude = -97.4395\n"
        '[contact]\nemail = "someone@example.com"\n'
        '[mqtt]\nusername = "storm-user"\npassword = "broker-secret"\n',
        encoding="utf-8",
    )
    made: list[tuple[object, ...]] = []
    monkeypatch.setattr(mqtt, "PahoLink", lambda *args: made.append(args))
    settings = load_settings(tmp_path)
    service = make_service(settings, tmp_path)
    assert service is not None and service.publisher is not None
    service.publisher._connect()
    assert made == [(settings.config.mqtt, settings.secrets.mqtt, "stormhook/status")]


# The Home Assistant app


def test_the_home_assistant_app_knows_its_own_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    monkeypatch.setenv("SUPERVISOR_TOKEN", "made-up-supervisor-token")
    monkeypatch.setattr("socket.gethostname", lambda: "a1b2c3d4-stormhook")
    seen = _serve_once(tmp_path, monkeypatch, "--home-assistant")
    ui = seen["ui"]
    assert isinstance(ui, UiContext)
    assert ui.home_assistant is not None
    assert ui.home_assistant.address == "http://a1b2c3d4-stormhook:5002"
    assert ui.home_assistant.has_token
    assert "gave stormhook no token" not in caplog.text
    assert "made-up-supervisor-token" not in caplog.text
    # Which address a request comes from is what keeps the pages private, so uvicorn
    # must not take another from a header.
    server = seen["server"]
    assert isinstance(server, uvicorn.Config)
    assert server.proxy_headers is False


def test_the_app_calls_its_own_the_address_its_first_run_filled_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # start.sh runs the two one after the other and gives neither a port. Copied settings
    # are taken in only while the address saved is the one the app calls its own.
    monkeypatch.setattr("socket.gethostname", lambda: "a1b2c3d4-stormhook")
    monkeypatch.setattr("sys.argv", ["stormhook", str(tmp_path / "nothing-shared"), str(tmp_path)])
    prepare()
    filled = config.load(tmp_path).config.callbacks.base_url
    ui = _serve_once(tmp_path, monkeypatch, "--home-assistant")["ui"]
    assert isinstance(ui, UiContext)
    assert ui.home_assistant is not None
    assert filled == ui.home_assistant.address == "http://a1b2c3d4-stormhook:5002"


def test_only_the_home_assistant_app_makes_notifications_there(tmp_path: Path) -> None:
    (tmp_path / config.SECRETS_FILE).write_text(
        "[location]\nlatitude = 35.2226\nlongitude = -97.4395\n"
        '[contact]\nemail = "someone@example.com"\n',
        encoding="utf-8",
    )
    settings = load_settings(tmp_path)
    address = "http://a1b2c3d4-stormhook:5002"
    inside = make_service(
        settings, tmp_path, HomeAssistant("made-up-supervisor-token", address=address)
    )
    assert inside is not None and inside.notifier is not None
    # Home Assistant means to stop giving the token. The weather does not depend on it.
    without = make_service(settings, tmp_path, HomeAssistant(None, address=address))
    assert without is not None and without.notifier is None
    outside = make_service(settings, tmp_path)
    assert outside is not None and outside.notifier is None


def test_the_apps_flag_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The app's start script passes --home-assistant. Without it the pages are Home
    # Assistant's alone all the same, since they have no login of their own.
    monkeypatch.setattr("socket.gethostname", lambda: "a1b2c3d4-stormhook")
    seen = _serve_once(tmp_path, monkeypatch)
    ui = seen["ui"]
    assert isinstance(ui, UiContext)
    assert ui.home_assistant.address == "http://a1b2c3d4-stormhook:5002"
    server = seen["server"]
    assert isinstance(server, uvicorn.Config)
    assert server.proxy_headers is False


def test_the_app_runs_without_its_token_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Home Assistant means to stop giving it. The weather does not depend on it.
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    ui = _serve_once(tmp_path, monkeypatch, "--home-assistant")["ui"]
    assert "Home Assistant gave stormhook no token" in caplog.text
    assert isinstance(ui, UiContext)
    assert ui.home_assistant is not None
