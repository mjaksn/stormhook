"""The settings UI: server-rendered pages, with htmx for live parts.

The pages have no login of their own. Home Assistant signs people in, and only its proxy
reaches the pages, for an administrator (:mod:`stormhook.home_assistant`).

:func:`mount` adds the pages to the application. They read both configuration files
from disk on every request and write them back whole through
:func:`stormhook.config.save`; every save then asks for a restart, which
:func:`stormhook.__main__.main` does in the same process.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from starlette.exceptions import HTTPException as StarletteHTTPException

from stormhook import forecast_poller, md_poller, poller, spc_poller
from stormhook.history import History
from stormhook.home_assistant import HomeAssistant, OnlyHomeAssistant
from stormhook.polled import saved_owed
from stormhook.ui.email_test import EmailTest
from stormhook.ui.probes import Probes

# Where each source keeps what it has started and what is still to be sent.
STATE_FILES = (
    poller.STATE_FILE,
    forecast_poller.STATE_FILE,
    spc_poller.STATE_FILE,
    md_poller.STATE_FILE,
)

if TYPE_CHECKING:
    from fastapi import FastAPI

    from stormhook.notifications import Notifier
    from stormhook.service import Service


@dataclass
class UiContext:
    """What the pages need from the process that serves them.

    ``home_assistant`` is the Home Assistant the app runs in, which the pages ask for
    its MQTT broker. ``restart`` asks the process to start again with the saved
    settings. ``boot`` names this start, so a page waiting for a restart can tell it
    happened. ``service`` is what is polling, if anything, for the status and history
    pages. ``idle_notifier`` is what dismisses Home Assistant's notifications while
    nothing polls, if Home Assistant gave a token.
    """

    data_dir: Path
    home_assistant: HomeAssistant
    restart: Callable[[], None] | None = None
    boot: str = ""
    service: Service | None = None
    idle_notifier: Notifier | None = None
    probes: Probes = field(default_factory=Probes)
    email_test: EmailTest = field(default_factory=EmailTest)
    # One save at a time, since each reads both files, changes them and writes them
    # back; and at most two reads of the files for pages, since each takes a thread
    # the pollers share. Both belong to this start's event loop, which a restart
    # replaces.
    saving: asyncio.Lock = field(default_factory=asyncio.Lock)
    loading: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))
    _history: History | None = None

    @property
    def notifier(self) -> Notifier | None:
        """What tells Home Assistant now: the service's, or the one for when nothing polls."""
        return self.idle_notifier if self.service is None else self.service.notifier

    @property
    def history(self) -> History:
        """The delivery history: the service's, or the saved one while nothing polls."""
        if self.service is not None:
            return self.service.history
        if self._history is None:
            self._history = History(self.data_dir)
        return self._history

    @property
    def owed(self) -> set[str]:
        """The ids of the targets that something is still to be sent to.

        While nothing polls, those in the saved state, whatever location it is for:
        polling goes on from it once there is a location and a contact address again.
        """
        if self.service is not None:
            return self.service.owed
        return set().union(*(saved_owed(self.data_dir / name) for name in STATE_FILES))


def mount(app: FastAPI, ui: UiContext) -> None:
    """Add the UI's pages and its static files to ``app``, for Home Assistant alone."""
    from fastapi.staticfiles import StaticFiles

    from stormhook.ui.routes import error_page, router

    app.state.ui = ui
    app.include_router(router)
    app.add_middleware(OnlyHomeAssistant)
    app.add_exception_handler(StarletteHTTPException, error_page)
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
