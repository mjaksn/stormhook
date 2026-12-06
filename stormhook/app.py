"""The HTTP application: a health check, and the alerts poller running beside it."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

from fastapi import FastAPI

from stormhook import __version__
from stormhook.poller import AlertsPoller

log = logging.getLogger("stormhook.nws_alerts")


def _report_end(task: "asyncio.Task[None]") -> None:
    # Polling is meant to run until shutdown cancels it. Ending any other way is the
    # quiet failure that matters most, so it is logged at once. The type only: the
    # text of an unexpected exception could quote anything.
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        log.error("NWS alerts polling stopped (%s)", type(error).__name__)
    else:
        log.error("NWS alerts polling stopped")


def create_app(poller: AlertsPoller | None = None) -> FastAPI:
    """Build the application, running ``poller`` in the background while it serves."""

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if poller is None:
            yield
            return
        task = asyncio.create_task(poller.run(), name="nws-alerts")
        task.add_done_callback(_report_end)
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                # Cancelled at shutdown, or already logged by _report_end.
                pass
            finally:
                await poller.aclose()

    app = FastAPI(title="stormhook", version=__version__, lifespan=lifespan)

    @app.get("/health", summary="Is the service up")
    async def health() -> dict[str, str]:
        """Say the process is up and answering, and which version it is."""
        return {"status": "ok", "version": __version__}

    return app
