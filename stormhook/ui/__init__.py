"""The settings UI: server-rendered pages behind a password, with htmx for live parts.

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

from stormhook.history import History
from stormhook.ui.auth import Throttle
from stormhook.ui.email_test import EmailTest
from stormhook.ui.probes import Probes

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


def mount(app: FastAPI, ui: UiContext) -> None:
    """Add the UI's pages and its static files to ``app``."""
    from fastapi.staticfiles import StaticFiles

    from stormhook.ui.routes import error_page, router

    app.state.ui = ui
    app.include_router(router)
    app.add_exception_handler(StarletteHTTPException, error_page)
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
