"""The HTTP application. For now it answers a health check and nothing else."""

from fastapi import FastAPI

from stormhook import __version__


def create_app() -> FastAPI:
    """Build the application."""
    app = FastAPI(title="stormhook", version=__version__)

    @app.get("/health", summary="Is the service up")
    async def health() -> dict[str, str]:
        """Say the process is up and answering, and which version it is."""
        return {"status": "ok", "version": __version__}

    return app
