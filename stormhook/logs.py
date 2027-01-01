"""How every line in the container's log is written.

Each says when, then how bad, then what: ``2026-12-05 17:00:07-0600 WARNING:  ...``. So
does the line stormhook ends with an error on (:func:`stop`). Home
Assistant's log viewer shows the lines as they are and adds no time of its own, so one
without a time cannot be set beside the weather or beside Home Assistant's own log.

The time is the container's own, with its offset from UTC written out. Where Home
Assistant gives the container its time zone that is local time, and where it does not
the offset says ``+0000``, so the time is never taken for another zone's.
"""

import copy
import logging
from typing import Any, NoReturn

DATE = "%Y-%m-%d %H:%M:%S%z"
FORMAT = "%(asctime)s %(levelprefix)s %(message)s"
# The longest level name and its colon, so what is said starts in the same column.
_WIDTH = len("CRITICAL:")


class _Line(logging.Formatter):
    """Writes the level as uvicorn does, so stormhook's lines and its server's align."""

    def format(self, record: logging.LogRecord) -> str:
        """Return the line for ``record``, which is left as it was."""
        line = copy.copy(record)
        line.levelprefix = f"{record.levelname}:".ljust(_WIDTH)
        return super().format(line)


def formatter() -> logging.Formatter:
    """Return what writes one of stormhook's own lines."""
    return _Line(FORMAT, DATE)


def set_up() -> None:
    """Send everything logged at INFO or above to standard error, one line each."""
    handler = logging.StreamHandler()
    handler.setFormatter(formatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def stop(message: str) -> NoReturn:
    """End the process with an error, saying why in a line with its time.

    Text given to ``sys.exit`` goes to standard error as it is, with no time, and the
    line that says why the app is down is the one most worth setting a time to.
    """
    logging.getLogger("stormhook").critical(message)
    raise SystemExit(1)


def for_uvicorn() -> dict[str, Any]:
    """Return uvicorn's logging settings, with the time before each of its lines.

    A copy: uvicorn's own are a module's, shared by whatever else reads them. uvicorn
    is loaded here and not above, since the step that gets the data directory ready
    runs as root and loads none of the server.
    """
    from uvicorn.config import LOGGING_CONFIG

    settings: dict[str, Any] = copy.deepcopy(LOGGING_CONFIG)
    for written in settings["formatters"].values():
        written["fmt"] = f"%(asctime)s {written['fmt']}"
        written["datefmt"] = DATE
    return settings
