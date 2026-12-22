import logging
import subprocess
import sys
from pathlib import Path

import pytest

from stormhook import config
from stormhook.__main__ import load_settings, make_service
from stormhook.poller import AlertsPoller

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
    assert result.stderr.strip().startswith("stormhook: secrets.toml: targets.ha.url")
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


def test_stopped_polling_ends_the_process_with_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A failing health check restarts nothing; an error exit is what a restart
    # policy acts on.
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
    assert "polling stopped" in str(caught.value.code)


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


def _serve_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    import stormhook.__main__ as entry
    from stormhook.app import create_app as real_create_app

    seen: dict[str, object] = {}

    def capture(poller: object = None, **kwargs: object) -> object:
        seen.update(kwargs, poller=poller)
        return real_create_app(None)

    class Server:
        def __init__(self, server_config: object) -> None:
            self.should_exit = False
            self.started = True

        def run(self) -> None:
            pass

    monkeypatch.setattr("stormhook.__main__.create_app", capture)
    monkeypatch.setattr("uvicorn.Server", Server)
    entry.main(["--data-dir", str(tmp_path)])
    return seen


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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
    assert "did not start" in str(caught.value.code)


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
