from __future__ import annotations

import hmac
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes_runs import router as runs_router
from app.api.routes_system import router as system_router
from app.api.routes_webhook_receiver import WebhookReceiverStore
from app.api.routes_webhook_receiver import router as webhook_receiver_router
from app.core.config import Settings
from app.core.logging import configure_logging
from app.core.utils import new_id
from app.db.events import EventHub, EventStore
from app.db.pool import DatabasePool
from app.engine.llm import OpenAICompatLLMClient
from app.engine.orchestrator import ResearchOrchestrator
from app.engine.scheduler import ExecutionSlotScheduler
from app.knowledge.embeddings import build_embedding_provider
from app.knowledge.ingestor import ArticleIngestor
from app.knowledge.retriever import PassageRetriever
from app.mcp_client import MCPWebClient
from app.notifications.outbox import WebhookOutboxWorker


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
        webhook_receiver = WebhookReceiverStore()

        app.state.settings = cfg
        app.state.db = db
        app.state.event_hub = hub
        app.state.event_store = event_store
        app.state.webhook_receiver = webhook_receiver
        app.state.scheduler = None
        app.state.outbox_worker = None
        app.state.mcp_client = None

        mcp_client: MCPWebClient | None = None
        scheduler: ExecutionSlotScheduler | None = None
        outbox_worker: WebhookOutboxWorker | None = None

        if cfg.ENABLE_BACKGROUND_WORKERS:
            mcp_client = MCPWebClient(tavily_api_key=cfg.TAVILY_API_KEY)
            await mcp_client.start()

            outbox_worker = WebhookOutboxWorker(
                settings=cfg,
                db=db,
                event_store=event_store,
            )
            llm_client = OpenAICompatLLMClient.from_settings(cfg)
            embedder = build_embedding_provider(cfg)
            ingestor = ArticleIngestor(db, event_store, mcp_client, embedding_provider=embedder)
            retriever = PassageRetriever(db, embedding_provider=embedder)
            orchestrator = ResearchOrchestrator(
                settings=cfg,
                db=db,
                event_store=event_store,
                llm_client=llm_client,
                web_client=mcp_client,
                ingestor=ingestor,
                retriever=retriever,
                on_run_finalized=outbox_worker.notify,
            )
            scheduler = ExecutionSlotScheduler(
                settings=cfg,
                db=db,
                event_store=event_store,
                run_executor=orchestrator.execute_run,
                on_run_finalized=outbox_worker.notify,
            )
            app.state.mcp_client = mcp_client
            app.state.outbox_worker = outbox_worker
            app.state.scheduler = scheduler

            await outbox_worker.start()
            await scheduler.start()

        try:
            yield
        finally:
            if scheduler is not None:
                await scheduler.stop()
            if outbox_worker is not None:
                await outbox_worker.stop()
            if mcp_client is not None:
                await mcp_client.close()
            await db.close()

    app = FastAPI(
        title="Research Assistant",
        version="0.1.0",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def attach_request_trace_id_and_demo_gate(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        # Optional access gate for public hosted demos (protects LLM & Tavily quotas).
        demo_code = (cfg.DEMO_ACCESS_CODE or "").strip()
        if demo_code and request.method == "POST" and request.url.path == "/v1/runs":
            supplied = (request.headers.get("x-demo-access-code") or "").strip()
            if not hmac.compare_digest(supplied, demo_code):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Valid X-Demo-Access-Code header required."},
                )
        response = await call_next(request)
        response.headers["X-Request-Id"] = new_id("http")
        return response

    app.include_router(runs_router)
    app.include_router(system_router)
    app.include_router(webhook_receiver_router)

    ui_dir = Path(__file__).resolve().parent / "ui"
    if ui_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(ui_dir)), name="static")

        @app.get("/", include_in_schema=False)
        async def serve_dashboard() -> FileResponse:
            return FileResponse(ui_dir / "index.html")

    return app


app = create_app()
