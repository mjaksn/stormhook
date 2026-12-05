"""The HTTP application: a health check, and the alerts poller running beside it."""

import asyncio
import contextlib
from collections.abc import AsyncIterator

from fastapi import FastAPI

from stormhook import __version__
from stormhook.poller import AlertsPoller


def create_app(poller: AlertsPoller | None = None) -> FastAPI:
    """Build the application, running ``poller`` in the background while it serves."""

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if poller is None:
            yield
            return
        task = asyncio.create_task(poller.run(), name="nws-alerts")
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await poller.aclose()

    app = FastAPI(title="stormhook", version=__version__, lifespan=lifespan)

    @app.get("/health", summary="Is the service up")
    async def health() -> dict[str, str]:
        """Say the process is up and answering, and which version it is."""
        return {"status": "ok", "version": __version__}

    return app
