"""FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version

from fastapi import FastAPI

from retailagent.api import health
from retailagent.api.errors import register_error_handlers


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.ready = True
    try:
        yield
    finally:
        app.state.ready = False


def create_app() -> FastAPI:
    """Create a new, independent RetailAgent AI application."""
    app = FastAPI(
        title="RetailAgent AI",
        version=version("retailagent-ai"),
        debug=False,
        lifespan=_lifespan,
    )
    app.state.ready = False
    app.include_router(health.router)
    register_error_handlers(app)
    return app
