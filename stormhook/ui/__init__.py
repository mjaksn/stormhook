"""The settings UI: server-rendered pages behind a password, with htmx for live parts.

In the Home Assistant app there is no password: Home Assistant signs people in, and only
its proxy reaches the pages, for an administrator (:mod:`stormhook.home_assistant`).

:func:`mount` adds the pages to the application. They read both configuration files
from disk on every request and write them back whole through
:func:`stormhook.config.save`; a save that changes what is polled or delivered then
asks for a restart, which :func:`stormhook.__main__.main` does in the same process.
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
from stormhook.ui.auth import Throttle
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

    from stormhook.service import Service


@dataclass
class SetupState:
    """The one-time setup code, kept across in-process restarts.

    ``code`` is None while a password is set, and once one has been set with it.
    """

    code: str | None = None


@dataclass
class UiContext:
    """What the pages need from the process that serves them.

    ``setup`` holds the one-time code that lets the first password be set.
    ``restart`` asks the process to start again with the saved settings. ``boot``
    names this start, so a page waiting for a restart can tell it happened.
    ``service`` is what is polling, if anything, for the status and history pages.
    ``home_assistant`` is set when this is the Home Assistant app, where the pages have
    no password of their own.
    """

    data_dir: Path
    key: bytes
    restart: Callable[[], None] | None = None
    setup: SetupState = field(default_factory=SetupState)
    boot: str = ""
    service: Service | None = None
    throttle: Throttle = field(default_factory=Throttle)
    probes: Probes = field(default_factory=Probes)
    email_test: EmailTest = field(default_factory=EmailTest)
    home_assistant: HomeAssistant | None = None
    # One save at a time, since each reads both files, changes them and writes them
    # back; at most two password checks, since each takes 16 MiB; and at most two
    # reads of the files for pages, since each takes a thread the pollers share. All
    # three belong to this start's event loop, which a restart replaces.
    saving: asyncio.Lock = field(default_factory=asyncio.Lock)
    checking: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))
    loading: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))
    _history: History | None = None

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
    """Add the UI's pages and its static files to ``app``."""
    from fastapi.staticfiles import StaticFiles

    from stormhook.ui.routes import app_router, error_page, password_router, router

    app.state.ui = ui
    app.include_router(router)
    if ui.home_assistant is None:
        app.include_router(password_router)
    else:
        app.include_router(app_router)
        app.add_middleware(OnlyHomeAssistant)
    app.add_exception_handler(StarletteHTTPException, error_page)
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
