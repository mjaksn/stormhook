"""The HTTP application: a health check, the callbacks, the settings UI, and polling.

A callback's token is in its path and is the whole of its authentication. uvicorn's
access log prints every request's path, so :func:`redact_access_log` rewrites a
callback's to ``/callbacks/[redacted]`` before it is written. A callback that comes over
MQTT is taken here too, since a test's token is the settings UI's to know.
"""

import asyncio
import contextlib
import logging
import re
from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING
from urllib.parse import unquote

from fastapi import FastAPI, Request, Response

from stormhook import __version__
from stormhook.callbacks import BODY_LIMIT, Said, read_body
from stormhook.service import Service

if TYPE_CHECKING:
    from stormhook.notifications import Notifier
    from stormhook.ui import UiContext

log = logging.getLogger("stormhook.nws_alerts")

_TOKEN_PATH = re.compile(r"(/callbacks/)[^/?#\s\"]*", re.IGNORECASE)


def _redact(text: str) -> str:
    """Return ``text`` with any callback token in it replaced by ``[redacted]``.

    uvicorn logs the path as it was sent but routes on its unquoted form, so
    ``/callbacks%2F<token>`` reaches the endpoint too. Text that unquotes to a
    callback path is logged unquoted, with the token taken out.
    """
    plain = text
    while (decoded := unquote(plain)) != plain:
        plain = decoded
    if plain != text and _TOKEN_PATH.search(plain):
        text = plain
    return _TOKEN_PATH.sub(r"\1[redacted]", text)


class _RedactTokens(logging.Filter):
    """Rewrites a callback's token, in an access log line, to ``[redacted]``."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_redact(a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = _redact(record.msg)
        return True


def redact_access_log() -> None:
    """Keep callback tokens out of uvicorn's access log.

    Call it after ``uvicorn.Config`` is made, since that sets up uvicorn's loggers.
    """
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _RedactTokens) for f in access.filters):
        access.addFilter(_RedactTokens())


async def _read(request: Request) -> bytes | None:
    """Return the body, or None if it is over :data:`BODY_LIMIT`."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > BODY_LIMIT:
            return None
    return body


def _said(body: bytes) -> tuple[Said, str | None] | None:
    """Read a request's callback body, where none at all says it succeeded."""
    return read_body(body) if body.strip() else ("succeeded", None)


def _report_end(task: asyncio.Task[None]) -> None:
    # Polling is meant to run until shutdown cancels it. Ending any other way is the
    # quiet failure that matters most, so it is logged at once. The type only: the
    # text of an unexpected exception could quote anything.
    if task.cancelled():
        log.error("Polling stopped (cancelled)")
        return
    error = task.exception()
    if error is not None:
        log.error("Polling stopped (%s)", type(error).__name__)
    else:
        log.error("Polling stopped")


def create_app(
    service: Service | None = None,
    *,
    on_stop: Callable[[], None] | None = None,
    needs_polling: bool = False,
    ui: UiContext | None = None,
    notifier: Notifier | None = None,
) -> FastAPI:
    """Build the application, running ``service`` in the background while it serves.

    If polling ends other than at shutdown, the end is logged, ``/health`` answers
    503 from then on, and ``on_stop`` is called. :func:`stormhook.__main__.serve`
    passes one that stops the server and exits with an error, which is what Home
    Assistant's watchdog acts on where it is on; a 503 alone restarts nothing.
    ``needs_polling`` says an enabled trigger reads a source, so that running without a
    service is reported rather than looking healthy. ``ui`` adds the settings pages
    (:mod:`stormhook.ui`). ``notifier`` is for an application with no service: with
    nothing polled, it dismisses what Home Assistant still shows about a source.

    The application can be started once: stopping it closes the service's clients.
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
        async with _polling(app):
            try:
                yield
            finally:
                if ui is not None:
                    # Before the service closes its history, so a test stopped here
                    # still has its entry saved.
                    await ui.probes.aclose()
                    await ui.email_test.aclose()
                    if service is None:
                        await ui.history.aclose()

    @contextlib.asynccontextmanager
    async def _polling(app: FastAPI) -> AsyncIterator[None]:
        nonlocal shutting_down, started
        if service is None:
            if notifier is None:
                yield
                return
            # No source is polled, so each one's notification is dismissed, once.
            dismissing = asyncio.create_task(notifier.run(), name="notifications")
            try:
                yield
            finally:
                dismissing.cancel()
                try:
                    # Whatever it ended with: run catches its own faults, and one that
                    # got past that must not keep the client from being closed. A
                    # cancellation aimed at this shutdown itself still propagates.
                    await asyncio.gather(dismissing, return_exceptions=True)
                finally:
                    await notifier.aclose()
            return
        if started:
            raise RuntimeError("an application with a service can be started only once")
        started = True
        task = asyncio.create_task(service.run(), name="polling")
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
                await service.aclose()

    app = FastAPI(
        title="stormhook",
        version=__version__,
        lifespan=lifespan,
        # The settings UI is at /, and the API documentation pages would load their
        # scripts from a CDN, which the UI never does.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # That redirect would leave out the path Home Assistant shows the app under.
        redirect_slashes=ui is None,
    )
    app.state.polling = None
    if ui is not None:
        from stormhook.ui import mount

        mount(app, ui)

    def awaited(token: str) -> bool:
        """Whether a delivery, or a test from the settings UI, waits for ``token``."""
        return (ui is not None and ui.probes.takes(token)) or (
            service is not None and service.callbacks.known(token)
        )

    async def take(token: str, said: Said, reason: str | None) -> bool:
        """Take a callback for whichever waits for it. Return False if none does."""
        if ui is not None and ui.probes.takes(token):
            return ui.probes.receive(token, said, reason)
        return service is not None and await service.callbacks.receive(token, said, reason)

    async def take_message(token: str, payload: bytes) -> bool:
        """Take a callback that came over MQTT, where only the log can answer.

        Return whether the broker's copy can go: only once what came of it is on disk.
        """
        said = read_body(payload)
        if not awaited(token) or (said is not None and not await take(token, *said)):
            log.info("A callback came over MQTT for nothing that is waited for")
        elif said is None:
            log.warning(
                'A callback over MQTT could not be read; it has to be {"status": "succeeded"},'
                ' or "failed" with an optional reason'
            )
            # Clearing it could take out a corrected message that the broker has yet to
            # send on. The next one that counts clears it, or a later connection does.
            return False
        # Also for one that is used up: what used it up may still be on its way to disk.
        return service is None or await service.callbacks.saved()

    if service is not None and service.publisher is not None:
        service.publisher.take = take_message

    @app.get("/health", summary="Is the service up")
    async def health(response: Response) -> dict[str, str | int | bool | list[str] | None]:
        """Say whether the service is up and polling, and which version it is.

        It answers 503 once polling has stopped, and while any source polled is stale
        (not fetched and read whole for longer than its ``[staleness]`` limit), since a
        stale source looks exactly like calm weather; ``stale_sources`` names the stale
        ones, as items name their source. Without a service it answers 503 if an
        enabled trigger reads a source, which is then not being read, and 200 if none
        does, since there is nothing to stop or go stale.

        With a service it also counts, since the start, the deliveries that have failed
        (after their retries, or at once for an error a retry cannot fix), the
        callbacks that did not come within the timeout, and, if email is set up, the
        failure emails that could not be sent after their retries. With an MQTT broker
        set, ``mqtt_connected`` says whether the sensors are being published to it. In
        the Home Assistant app, ``home_assistant_reached`` is false once Home Assistant
        has not taken a notification, or while the notifier itself fails, true once it
        has taken one, and null while none has been tried.
        None of them changes the status: the service itself is still working.
        """
        status = "ok"
        task = app.state.polling
        if service is None and needs_polling:
            response.status_code = 503
            status = "not polling"
        elif task is not None and task.done():
            response.status_code = 503
            status = "polling stopped"
        elif service is not None and service.stale:
            response.status_code = 503
            status = "stale"
        if service is None:
            idle: dict[str, str | int | bool | list[str] | None] = {
                "status": status,
                "version": __version__,
            }
            if notifier is not None:
                idle["home_assistant_reached"] = notifier.working
            return idle
        body: dict[str, str | int | bool | list[str] | None] = {
            "status": status,
            "version": __version__,
            "stale_sources": service.stale_sources,
            "failed_deliveries": service.failed_deliveries,
            "missed_callbacks": service.callbacks.missed,
        }
        if service.mailer is not None:
            body["failed_emails"] = service.mailer.failed
        if service.publisher is not None:
            body["mqtt_connected"] = service.publisher.connected
        if service.notifier is not None:
            # Null until one has been tried: nothing is known of Home Assistant yet.
            body["home_assistant_reached"] = service.notifier.working
        return body

    @app.post(
        "/callbacks/{token}",
        status_code=204,
        summary="An automation saying it ran",
        responses={404: {"description": "No such token"}, 422: {"description": "Unreadable"}},
    )
    async def callback(token: str, request: Request) -> Response:
        """Take a callback: no body, or ``{"status": "succeeded"}``, or ``"failed"``.

        A failure may carry a ``reason``, plain text, which goes into the failure email
        and Home Assistant's notification, and never into the log. 204 takes it, in time
        or late, and uses the token up.
        404 is a token that is unknown, used, or past its late window, whatever the
        body. 422 is a body that cannot be read; the token is not used up, so a
        corrected call still counts. A test from the settings UI waits at the same
        address with a token of its own (:mod:`stormhook.ui.probes`).
        """
        if not awaited(token):
            return Response(status_code=404)
        body = await _read(request)
        said = None if body is None else _said(body)
        if said is None:
            return Response(status_code=422)
        return Response(status_code=204 if await take(token, *said) else 404)

    return app
