"""The HTTP application: a health check, and the alerts poller running beside it."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

from fastapi import FastAPI, Response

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
        app.state.polling = task
        try:
            yield
        finally:
            task.cancel()
            try:
                # Waits for the task without raising what it ended with, which is
                # its cancellation or was logged by _report_end. A cancellation
                # aimed at this shutdown itself still propagates.
                await asyncio.gather(task, return_exceptions=True)
            finally:
                await poller.aclose()

    app = FastAPI(title="stormhook", version=__version__, lifespan=lifespan)
    app.state.polling = None

    @app.get("/health", summary="Is the service up")
    async def health(response: Response) -> dict[str, str]:
        """Say whether the service is up and polling, and which version it is.

        It answers 503 once polling has stopped, so the image's health check fails
        and Docker can restart the container. Without a poller there is nothing to
        stop, and it answers 200.
        """
        task = app.state.polling
        if task is not None and task.done():
            response.status_code = 503
            return {"status": "polling stopped", "version": __version__}
        return {"status": "ok", "version": __version__}

    return app
