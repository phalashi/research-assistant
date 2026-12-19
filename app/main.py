from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response

from app.api.routes_runs import router as runs_router
from app.api.routes_system import router as system_router
from app.core.config import Settings
from app.core.logging import configure_logging
from app.core.utils import new_id
from app.db.events import EventHub, EventStore
from app.db.pool import DatabasePool


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create an isolated FastAPI application instance wired via lifespan."""
    cfg = settings or Settings()
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = DatabasePool(
            cfg.DATABASE_URL,
            min_size=cfg.DB_POOL_MIN_SIZE,
            max_size=cfg.DB_POOL_MAX_SIZE,
        )
        await db.connect()
        await db.apply_migrations()
        if cfg.RESET_DB_ON_STARTUP:
            await db.reset_database()

        hub = EventHub()
        event_store = EventStore(db, hub)

        app.state.settings = cfg
        app.state.db = db
        app.state.event_hub = hub
        app.state.event_store = event_store

        try:
            yield
        finally:
            await db.close()

    app = FastAPI(
        title="Research Assistant",
        version="0.1.0",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def attach_request_trace_id(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        response.headers["X-Request-Id"] = new_id("http")
        return response

    app.include_router(runs_router)
    app.include_router(system_router)
    return app


app = create_app()
