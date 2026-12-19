"""The HTTP application: a health check, and the alerts poller running beside it."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable

from fastapi import FastAPI, Response

from stormhook import __version__
from stormhook.poller import AlertsPoller

log = logging.getLogger("stormhook.nws_alerts")


def _report_end(task: asyncio.Task[None]) -> None:
    # Polling is meant to run until shutdown cancels it. Ending any other way is the
    # quiet failure that matters most, so it is logged at once. The type only: the
    # text of an unexpected exception could quote anything.
    if task.cancelled():
        log.error("NWS alerts polling stopped (cancelled)")
        return
    error = task.exception()
    if error is not None:
        log.error("NWS alerts polling stopped (%s)", type(error).__name__)
    else:
        log.error("NWS alerts polling stopped")


def create_app(
    poller: AlertsPoller | None = None,
    *,
    on_stop: Callable[[], None] | None = None,
    needs_polling: bool = False,
) -> FastAPI:
    """Build the application, running ``poller`` in the background while it serves.

    If polling ends other than at shutdown, the end is logged, ``/health`` answers
    503 from then on, and ``on_stop`` is called. :func:`stormhook.__main__.main`
    passes one that stops the server and exits with an error, which is what a
    container's restart policy acts on; a failing health check alone restarts
    nothing. ``needs_polling`` says a trigger watches NWS alerts, so that running
    without a poller is reported rather than looking healthy.

    The application can be started once: stopping it closes the poller's client.
    """
    shutting_down = False
    started = False

    def ended(task: asyncio.Task[None]) -> None:
        # Only the lifespan's own cancel at shutdown is a clean end; anything else,
        # a stray cancellation included, is polling having stopped.
        if shutting_down:
            return
        _report_end(task)
        if on_stop is not None:
            on_stop()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        nonlocal shutting_down, started
        if poller is None:
            yield
            return
        if started:
            raise RuntimeError("an application with a poller can be started only once")
        started = True
        task = asyncio.create_task(poller.run(), name="nws-alerts")
        task.add_done_callback(ended)
        app.state.polling = task
        try:
            yield
        finally:
            shutting_down = True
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
    async def health(response: Response) -> dict[str, str | int]:
        """Say whether the service is up and polling, and which version it is.

        It answers 503 once polling has stopped, and while the alerts are stale (no
        successful fetch for longer than ``staleness.nws_alerts_minutes``), since
        stale alerts look exactly like calm weather. Without a poller it answers 503
        if a trigger watches NWS alerts, which are then not being read, and 200 if
        none does, since there is nothing to stop or go stale.

        With a poller it also counts the deliveries that have failed since the start,
        after their retries or at once for an error a retry cannot fix, and, if email
        is set up, the failure emails that could not be sent after theirs. Neither
        changes the status: the service itself is still working.
        """
        if poller is None and needs_polling:
            response.status_code = 503
            return {"status": "not polling", "version": __version__}
        status = "ok"
        task = app.state.polling
        if task is not None and task.done():
            response.status_code = 503
            status = "polling stopped"
        elif poller is not None and poller.stale:
            response.status_code = 503
            status = "stale"
        if poller is None:
            return {"status": status, "version": __version__}
        body: dict[str, str | int] = {
            "status": status,
            "version": __version__,
            "failed_deliveries": poller.sender.failed,
        }
        if poller.mailer is not None:
            body["failed_emails"] = poller.mailer.failed
        return body

    return app
