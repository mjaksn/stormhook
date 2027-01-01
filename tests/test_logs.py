"""How the lines in the container's log are written."""

import logging
import re
import time
from pathlib import Path

import pytest
import uvicorn
from test_main import _serve_once

from stormhook import logs
from stormhook.app import create_app

# The 5th of December 2026 at 23:00:07 UTC, made up.
THEN = 1796511607.25
WHEN = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[+-]\d{4} ")


def record(name: str, level: int, message: str, *args: object) -> logging.LogRecord:
    made = logging.LogRecord(name, level, "made-up.py", 1, message, args, None)
    made.created = THEN
    return made


def stamp() -> str:
    """Return ``THEN`` as this computer's clock would show it, with its offset from UTC."""
    return time.strftime("%Y-%m-%d %H:%M:%S%z", time.localtime(THEN))


@pytest.mark.parametrize(
    ("level", "prefix"),
    [
        (logging.INFO, "INFO:     "),
        (logging.WARNING, "WARNING:  "),
        (logging.ERROR, "ERROR:    "),
    ],
)
def test_a_line_says_when_and_how_bad_before_what(level: int, prefix: str) -> None:
    made = record("stormhook.spc_poller", level, "The SPC %s outlook is read again", "hail")
    line = logs.formatter().format(made)
    assert line == f"{stamp()} {prefix}The SPC hail outlook is read again"
    # The offset from UTC is written out, so the time is not taken for another zone's.
    assert WHEN.match(line)
    # The record is left as it was, for any other handler it goes to.
    assert not hasattr(made, "levelprefix")


def test_setting_up_gives_every_logger_that_line() -> None:
    root = logging.getLogger()
    before = root.handlers[:]
    for handler in before:
        root.removeHandler(handler)
    try:
        logs.set_up()
        (handler,) = root.handlers
        assert root.level == logging.INFO
        made = record("stormhook", logging.INFO, "Polling started")
        assert handler.format(made) == f"{stamp()} INFO:     Polling started"
    finally:
        for handler in root.handlers[:]:
            root.removeHandler(handler)
        for handler in before:
            root.addHandler(handler)


def test_the_servers_own_lines_say_when_too() -> None:
    uvicorn.Config(create_app(None), log_config=logs.for_uvicorn())
    (own,) = logging.getLogger("uvicorn").handlers
    made = record("uvicorn.error", logging.INFO, "Application startup complete.")
    assert own.format(made) == f"{stamp()} INFO:     Application startup complete."
    (access,) = logging.getLogger("uvicorn.access").handlers
    asked = record(
        "uvicorn.access",
        logging.INFO,
        '%s - "%s %s HTTP/%s" %d',
        "192.0.2.77:40000",
        "GET",
        "/health",
        "1.1",
        200,
    )
    assert access.format(asked).startswith(f'{stamp()} INFO:     192.0.2.77:40000 - "GET /health')
    # uvicorn's own settings are a module's, shared by whatever else reads them.
    assert "asctime" not in uvicorn.config.LOGGING_CONFIG["formatters"]["default"]["fmt"]


def test_the_server_is_started_with_those_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _serve_once(tmp_path, monkeypatch)["server"]
    assert isinstance(server, uvicorn.Config)
    (own,) = logging.getLogger("uvicorn").handlers
    assert WHEN.match(own.format(record("uvicorn.error", logging.INFO, "Started")))
