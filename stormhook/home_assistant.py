"""stormhook as a Home Assistant app: what it takes from Home Assistant.

Home Assistant shows an app's pages itself, to people it has signed in, and passes each
request on through one proxy at a fixed address, saying which groups the person is in.
So the settings pages have no password. They answer to that proxy alone, wherever a
request says it is from, and only for an administrator (:class:`OnlyHomeAssistant`).
The health check and the callbacks answer everyone on Home Assistant's internal
network.

The app asks the Supervisor for its MQTT broker and that broker's login, and only when
somebody presses the button for it. It also has Home Assistant show a notification while
stormhook itself is failing (:mod:`stormhook.notifications`), which is the one thing it
uses Home Assistant's own API for (:class:`HomeAssistant`).

Run as ``python -m stormhook.home_assistant SHARED DATA`` before stormhook itself, it
takes in settings copied from another stormhook, and fills in the address callbacks
come back to. The app's start script does that, since only root can read what is shared.
"""

from __future__ import annotations

import logging
import re
import socket
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import httpx2
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from stormhook import DEFAULT_PORT, config
from stormhook.config import Config, Secrets, Settings
from stormhook.notifications import Notifier

# Where Home Assistant's proxy asks an app from, always.
PROXY = "172.30.32.2"
# The header in which that proxy names the groups of the person asking, by id with commas
# between, and the id of the group its administrators are in, which it names for the owner
# too. The Supervisor sends the header from 2026.10.4 on, and from then also takes off any
# such header a request brought. An older one names no groups, so the pages open for
# nobody, and it passes on a header made by hand, so the check is worth something only
# from that version on.
_GROUPS = b"x-remote-user-groups"
_ADMINISTRATORS = b"system-admin"
_NOT_HOME_ASSISTANT = "Open stormhook from Home Assistant's sidebar."
_NOT_AN_ADMINISTRATOR = (
    "Only an administrator of Home Assistant can open stormhook. If you are one, update the"
    " Supervisor to 2026.10.4 or later: an older one does not say who is asking."
)
_BROKER_URL = "http://supervisor/services/mqtt"
_TIMEOUT_SECONDS = 10.0
# The path Home Assistant shows the app under. It ends up in pages, redirects and
# cookies, so nothing that is not plainly a path is taken for one.
_PATH = re.compile(r"(?:/(?!\.{1,2}(?:/|$))[A-Za-z0-9._~-]+)+")

# The request scope's key for that path.
SHOWN_UNDER = "stormhook.shown_under"
# In the data directory while copied settings are being saved there, two files one after
# the other. A start that finds it takes them in again from the beginning.
UNFINISHED = "taking-settings-in"

log = logging.getLogger("stormhook.home_assistant")


def own_address(port: int) -> str:
    """Return the address Home Assistant reaches the app at, on its internal network."""
    return f"http://{socket.gethostname()}:{port}"


class BrokerUnknownError(Exception):
    """Home Assistant gave no broker. The text says why, in words fit for the UI."""


class HomeAssistant:
    """The Home Assistant this app runs in."""

    def __init__(
        self, token: str | None, *, address: str, transport: httpx2.AsyncBaseTransport | None = None
    ) -> None:
        """Ask with ``token``, the app's own, and be called back at ``address``.

        Without a token stormhook works all the same. Only :meth:`broker` does not, and
        Home Assistant gets no notifications.
        """
        self._token = token
        self.address = address
        self._transport = transport

    @property
    def has_token(self) -> bool:
        """Whether Home Assistant gave the app the token it asks with."""
        return self._token is not None

    def notifier(self) -> Notifier | None:
        """Return what makes notifications in this Home Assistant, or None without a token."""
        if self._token is None:
            return None
        return Notifier(self._token, transport=self._transport)

    async def broker(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return the broker Home Assistant shares, as ``[mqtt]`` in each file holds it.

        The second is empty for a broker that needs no login. Raises
        :class:`BrokerUnknownError` if there is none, or no telling.
        """
        if self._token is None:
            raise BrokerUnknownError(
                "Home Assistant did not let stormhook ask. Type in the broker's address and login"
            )
        try:
            async with httpx2.AsyncClient(
                transport=self._transport, timeout=_TIMEOUT_SECONDS, trust_env=False
            ) as client:
                answer = await client.get(
                    _BROKER_URL, headers={"Authorization": f"Bearer {self._token}"}
                )
        except httpx2.HTTPError as e:
            raise BrokerUnknownError(
                f"Home Assistant could not be asked ({type(e).__name__})"
            ) from None
        if answer.status_code == 400:
            raise BrokerUnknownError(
                "Home Assistant has no MQTT broker to share. Install and start the Mosquitto"
                " broker app, or type in the address and login of the broker you use"
            )
        if answer.status_code != 200:
            raise BrokerUnknownError(f"Home Assistant could not be asked ({answer.status_code})")
        try:
            found = answer.json()["data"]
            broker = {
                "host": found["host"],
                "port": found["port"],
                "security": "tls" if found.get("ssl") else "none",
            }
            login = {k: found[k] for k in ("username", "password") if found.get(k)}
        except ValueError, KeyError, TypeError, AttributeError:
            raise BrokerUnknownError(
                "Home Assistant gave an answer stormhook cannot read"
            ) from None
        return broker, login


def _administrator(headers: Iterable[tuple[bytes, bytes]]) -> bool:
    """Whether Home Assistant says an administrator is asking, and says it once."""
    said = [value for name, value in headers if name == _GROUPS]
    return len(said) == 1 and _ADMINISTRATORS in (group.strip() for group in said[0].split(b","))


class OnlyHomeAssistant:
    """Middleware that keeps everything but health and callbacks to Home Assistant.

    That Home Assistant asks, it tells by the address the connection comes from, never
    by a header. For whom, it tells by the groups Home Assistant names, and it turns away
    everyone but an administrator. It also tells the application which path it is shown
    under.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Stand in front of ``app``."""
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass a request on, or turn it away."""
        if scope["type"] == "http":
            path, client = scope["path"], scope.get("client")
            proxied = client is not None and client[0] == PROXY
            refused = None
            if path == "/health" or path.startswith("/callbacks/"):
                pass
            elif not proxied:
                refused = _NOT_HOME_ASSISTANT
            elif not _administrator(scope["headers"]):
                refused = _NOT_AN_ADMINISTRATOR
            if refused is not None:
                await PlainTextResponse(refused, 403)(scope, receive, send)
                return
            if proxied:
                under = dict(scope["headers"]).get(b"x-forwarded-prefix", b"").decode("latin-1")
                if _PATH.fullmatch(under):
                    scope = {**scope, SHOWN_UNDER: under}
        await self._app(scope, receive, send)


def _nothing_set(settings: Settings, address: str) -> bool:
    """Whether nobody has set anything up yet: ``address`` is what fills itself in."""
    callbacks = settings.config.callbacks
    if callbacks.base_url == address:
        callbacks = callbacks.model_copy(update={"base_url": None})
    left = settings.config.model_copy(update={"callbacks": callbacks})
    return left == Config() and settings.secrets == Secrets()


def take_settings(shared: Path, directory: Path, address: str) -> None:
    """Take in the ``config.toml`` and ``secrets.toml`` someone copied to ``shared``.

    Only while nothing is set up in ``directory``, so a copy left behind or put back
    never undoes a change. The copies are then removed, since one holds secrets. What
    belongs to the stormhook they came from stays out: its address, its password and its
    MQTT broker, on which the two would keep cutting each other's connection.

    Raises :class:`stormhook.config.ConfigError` for files that are not valid, and
    ``OSError`` if they cannot be saved; the next start then begins again, and raises
    ``ConfigError`` if only one of the copies is left to begin with.
    """
    # The one that must not be left behind comes first, for when they are removed.
    copies = [shared / config.SECRETS_FILE, shared / config.CONFIG_FILE]
    missing = [copy.name for copy in copies if not copy.is_file()]
    unfinished = directory / UNFINISHED
    if len(missing) == len(copies):
        if unfinished.exists():
            log.warning(
                "An earlier start was cut short while it took settings in, and the copies are"
                " gone. Check that every target and trigger is there"
            )
            unfinished.unlink()
        return
    if not unfinished.exists() and not _nothing_set(config.load(directory), address):
        log.warning(
            "stormhook already has settings, so what is in the app's shared folder was not"
            " taken in. Delete config.toml and secrets.toml there: secrets.toml holds secrets"
        )
        return
    if missing and unfinished.exists():
        raise config.ConfigError(
            missing[0],
            [
                "is missing from the app's shared folder, and an earlier start was cut short"
                " while it took settings in. Copy config.toml and secrets.toml there together,"
                " or delete the one that is left to go on without them"
            ],
        )
    if missing:
        log.warning(
            "No settings were taken in: %s is missing from the app's shared folder. Copy"
            " config.toml and secrets.toml there together, then start stormhook again",
            missing[0],
        )
        return
    try:
        old = config.load(shared)
    except config.ConfigError as e:
        raise config.ConfigError(f"the copied {e.file}", e.problems) from None
    callbacks = old.config.callbacks.model_copy(update={"base_url": address})
    unfinished.touch()
    config.save(
        directory,
        Settings(
            old.config.model_copy(update={"callbacks": callbacks, "mqtt": None}),
            old.secrets.model_copy(update={"mqtt": None, "ui": None}),
        ),
    )
    unfinished.unlink()
    log.info("Took in the settings from the app's shared folder")
    if old.config.mqtt is not None:
        log.info(
            "The MQTT sensors are off until you turn them on in the settings. Stop the old"
            " stormhook first: two of them cannot publish the same sensors"
        )
    for copy in copies:
        try:
            copy.unlink()
        except OSError as e:
            log.warning(
                "%s could not be removed from the app's shared folder (%s); delete it yourself",
                copy.name,
                type(e).__name__,
            )


def fill_address(directory: Path, address: str) -> None:
    """Save ``address`` as the one callbacks come back to, if none is set."""
    settings = config.load(directory)
    if settings.config.callbacks.base_url is not None:
        return
    callbacks = settings.config.callbacks.model_copy(update={"base_url": address})
    changed = settings.config.model_copy(update={"callbacks": callbacks})
    try:
        config.save(directory, Settings(changed, settings.secrets))
    except OSError as e:
        log.warning("The callback address could not be saved (%s)", type(e).__name__)


def main() -> None:
    """Get the data directory ready for the app to start."""
    shared, directory = (Path(argument) for argument in sys.argv[1:])
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(message)s")
    # The start script gives stormhook no port, so this is the one it then listens on.
    address = own_address(DEFAULT_PORT)
    try:
        take_settings(shared, directory, address)
        fill_address(directory, address)
    except config.ConfigError as e:
        # The message names the file and the setting, never a value.
        sys.exit(f"stormhook: {e}")
    except OSError as e:
        sys.exit(
            "stormhook: the settings in the app's shared folder could not be taken in"
            f" ({type(e).__name__})"
        )


if __name__ == "__main__":
    main()
