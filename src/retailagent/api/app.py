"""FastAPI application factory."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version

from fastapi import FastAPI

from retailagent.api import health
from retailagent.api.errors import register_error_handlers
from retailagent.infrastructure.db import (
    DatabaseConfigError,
    create_engine,
    database_url_from_env,
    parse_database_url,
)

logger = logging.getLogger(__name__)


def create_app(database_url: str | None = None) -> FastAPI:
    """Create a new, independent RetailAgent AI application.

    ``database_url`` defaults to the ``RETAILAGENT_DATABASE_URL`` environment
    variable. Missing or invalid configuration leaves the app live but never
    ready. The engine is created and disposed by the lifespan; nothing connects
    at import or factory time.
    """
    url = database_url if database_url is not None else database_url_from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if url is None:
            logger.warning("Database URL is not configured; readiness will fail.")
        else:
            try:
                app.state.engine = create_engine(parse_database_url(url))
            except DatabaseConfigError as exc:
                # The message never contains the URL or its credentials.
                logger.error(
                    "Invalid database configuration (%s); readiness will fail.", exc
                )
        app.state.started = True
        try:
            yield
        finally:
            app.state.started = False
            engine, app.state.engine = app.state.engine, None
            if engine is not None:
                await engine.dispose()

    app = FastAPI(
        title="RetailAgent AI",
        version=version("retailagent-ai"),
        debug=False,
        lifespan=lifespan,
    )
    app.state.started = False
    app.state.engine = None
    app.include_router(health.router)
    register_error_handlers(app)
    return app
