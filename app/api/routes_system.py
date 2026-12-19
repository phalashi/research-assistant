from __future__ import annotations

from fastapi import APIRouter, Request

from app.api.schemas import (
    ExecutionSlotItem,
    HealthResponse,
    KBArticleItem,
    KBArticleListResponse,
    SlotListResponse,
)
from app.core.utils import format_ts
from app.db.pool import DatabasePool

router = APIRouter(tags=["system"])


@router.get("/v1/kb/articles", response_model=KBArticleListResponse)
async def list_kb_articles(request: Request) -> KBArticleListResponse:
    db: DatabasePool = request.app.state.db
    async with db.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                a.article_id, a.canonical_url, a.domain, a.is_wikipedia,
                a.title, a.status, a.word_count, a.fetched_at, a.updated_at,
                (SELECT COUNT(*) FROM url_aliases u WHERE u.article_id = a.article_id)
                    AS alias_count,
                (SELECT COUNT(*) FROM passages p WHERE p.article_id = a.article_id)
                    AS passage_count
            FROM articles a
            ORDER BY a.updated_at DESC;
            """
        )
    return KBArticleListResponse(
        articles=[
            KBArticleItem(
                article_id=str(row["article_id"]),
                canonical_url=str(row["canonical_url"]),
                domain=str(row["domain"]),
                is_wikipedia=bool(row["is_wikipedia"]),
                title=str(row["title"]) if row["title"] else None,
                status=str(row["status"]),
                word_count=int(row["word_count"]),
                alias_count=int(row["alias_count"]),
                passage_count=int(row["passage_count"]),
                fetched_at=format_ts(row["fetched_at"]),
                updated_at=format_ts(row["updated_at"]) or "",
            )
            for row in rows
        ]
    )


@router.get("/v1/system/slots", response_model=SlotListResponse)
async def list_execution_slots(request: Request) -> SlotListResponse:
    db: DatabasePool = request.app.state.db
    async with db.pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT slot_id, run_id, worker_id, claimed_at, heartbeat_at, lease_expires_at
            FROM execution_slots
            ORDER BY slot_id ASC;
            """
        )
    return SlotListResponse(
        slots=[
            ExecutionSlotItem(
                slot_id=int(row["slot_id"]),
                run_id=str(row["run_id"]) if row["run_id"] else None,
                worker_id=str(row["worker_id"]) if row["worker_id"] else None,
                claimed_at=format_ts(row["claimed_at"]),
                heartbeat_at=format_ts(row["heartbeat_at"]),
                lease_expires_at=format_ts(row["lease_expires_at"]),
            )
            for row in rows
        ]
    )


@router.get("/healthz", response_model=HealthResponse)
async def healthz(request: Request) -> HealthResponse:
    db: DatabasePool = request.app.state.db
    healthy = await db.check_health()
    async with db.pool.acquire() as conn:
        active_slots = int(
            await conn.fetchval("SELECT COUNT(*) FROM execution_slots WHERE run_id IS NOT NULL;")
            or 0
        )
        queued_runs = int(
            await conn.fetchval("SELECT COUNT(*) FROM research_runs WHERE status = 'QUEUED';") or 0
        )
        kb_ready_articles = int(
            await conn.fetchval("SELECT COUNT(*) FROM articles WHERE status = 'READY';") or 0
        )
    return HealthResponse(
        status="ok" if healthy else "degraded",
        database="ok" if healthy else "error",
        active_slots=active_slots,
        queued_runs=queued_runs,
        kb_ready_articles=kb_ready_articles,
    )
