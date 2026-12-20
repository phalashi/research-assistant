from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.api.schemas import (
    CreateRunRequest,
    CreateRunResponse,
    NotificationSummary,
    RunArticleItem,
    RunBudgets,
    RunDetailResponse,
    RunLinks,
    RunListResponse,
    RunSearchItem,
    RunSummaryItem,
)
from app.core.config import Settings
from app.core.security import SSRFValidationError, validate_outbound_url
from app.core.utils import canonical_request_hash, format_ts, new_id
from app.db.events import EventStore, RunEvent
from app.db.pool import DatabasePool

router = APIRouter(prefix="/v1/runs", tags=["runs"])


def _links_for(run_id: str) -> RunLinks:
    return RunLinks(
        status_url=f"/v1/runs/{run_id}",
        events_url=f"/v1/runs/{run_id}/events",
    )


def _decode_jsonb(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    return None


def _resolve_request_id(request: Request, payload: CreateRunRequest) -> str:
    """Resolve sender-supplied request_id from body or Idempotency-Key header."""
    header_key = (request.headers.get("idempotency-key") or "").strip()
    body_key = (payload.request_id or "").strip()
    if body_key and header_key and body_key != header_key:
        raise HTTPException(
            status_code=422,
            detail="Body 'request_id' and 'Idempotency-Key' header must match when both are sent.",
        )
    resolved = body_key or header_key
    if not resolved:
        raise HTTPException(
            status_code=422,
            detail="A unique 'request_id' (in body or 'Idempotency-Key' header) is required.",
        )
    if len(resolved) > 200:
        raise HTTPException(status_code=422, detail="request_id must be at most 200 characters.")
    return resolved


def _resolve_callback_url(payload: CreateRunRequest, settings: Settings) -> str:
    target = (payload.callback_url or settings.DEFAULT_WEBHOOK_URL).strip()
    allow_local = {settings.DEFAULT_WEBHOOK_URL} if settings.ALLOW_LOCAL_CALLBACK else set()
    try:
        return validate_outbound_url(target, allow_local_urls=allow_local)
    except SSRFValidationError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid callback_url: {exc}") from exc


def _replay_response(
    request_id: str,
    existing_run_id: str,
    existing_status: str,
    existing_session_id: str | None = None,
) -> JSONResponse:
    body = CreateRunResponse(
        run_id=existing_run_id,
        request_id=request_id,
        session_id=existing_session_id,
        status=existing_status,
        replayed=True,
        links=_links_for(existing_run_id),
    ).model_dump()
    return JSONResponse(
        status_code=202,
        content=body,
        headers={"Idempotent-Replayed": "true"},
    )


def _mismatch_response(request_id: str, existing_run_id: str, existing_status: str) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={
            "error": {
                "code": "IDEMPOTENCY_PAYLOAD_MISMATCH",
                "message": (
                    f"request_id '{request_id}' was already used with a different "
                    "question or callback_url."
                ),
                "existing_run_id": existing_run_id,
                "existing_status": existing_status,
                "status_url": f"/v1/runs/{existing_run_id}",
            }
        },
    )


@router.post("", status_code=202, response_model=CreateRunResponse)
async def create_run(request: Request, payload: CreateRunRequest) -> Any:
    settings: Settings = request.app.state.settings
    db: DatabasePool = request.app.state.db
    event_store: EventStore = request.app.state.event_store

    request_id = _resolve_request_id(request, payload)
    callback_url = _resolve_callback_url(payload, settings)
    question = payload.question.strip()
    session_id = payload.session_id.strip() if payload.session_id else None
    req_hash = canonical_request_hash(
        question=question,
        callback_url=callback_url,
        session_id=session_id,
    )
    new_run_id = new_id("run")

    created_event: RunEvent | None = None

    async with db.pool.acquire() as conn:
        async with conn.transaction():
            # Check queue depth only if this is not an existing request_id replay.
            existing = await conn.fetchrow(
                """
                SELECT run_id, status, request_hash, session_id
                FROM research_runs
                WHERE request_id = $1;
                """,
                request_id,
            )
            if existing is not None:
                existing_run_id = str(existing["run_id"])
                existing_status = str(existing["status"])
                existing_session = str(existing["session_id"]) if existing["session_id"] else None
                if str(existing["request_hash"]) == req_hash:
                    return _replay_response(
                        request_id, existing_run_id, existing_status, existing_session
                    )
                return _mismatch_response(request_id, existing_run_id, existing_status)

            queued_count = int(
                await conn.fetchval("SELECT COUNT(*) FROM research_runs WHERE status = 'QUEUED';")
                or 0
            )
            if queued_count >= settings.MAX_QUEUE_DEPTH:
                return JSONResponse(
                    status_code=429,
                    content={
                        "error": {
                            "code": "QUEUE_FULL",
                            "message": f"Queue limit ({settings.MAX_QUEUE_DEPTH}) reached.",
                        }
                    },
                    headers={"Retry-After": str(settings.QUEUE_FULL_RETRY_AFTER_SEC)},
                )

            # Atomic ON CONFLICT guards concurrent identical submissions.
            inserted = await conn.fetchrow(
                """
                INSERT INTO research_runs (
                    run_id, request_id, request_hash, session_id, question, status,
                    llm_model, callback_url
                )
                VALUES ($1, $2, $3, $4, $5, 'QUEUED', $6, $7)
                ON CONFLICT (request_id) DO NOTHING
                RETURNING run_id, status;
                """,
                new_run_id,
                request_id,
                req_hash,
                session_id,
                question,
                settings.LLM_MODEL,
                callback_url,
            )

            if inserted is None:
                # Lost race against concurrent duplicate request_id.
                winner = await conn.fetchrow(
                    """
                    SELECT run_id, status, request_hash, session_id
                    FROM research_runs
                    WHERE request_id = $1;
                    """,
                    request_id,
                )
                assert winner is not None
                winner_id = str(winner["run_id"])
                winner_status = str(winner["status"])
                winner_session = str(winner["session_id"]) if winner["session_id"] else None
                if str(winner["request_hash"]) == req_hash:
                    return _replay_response(request_id, winner_id, winner_status, winner_session)
                return _mismatch_response(request_id, winner_id, winner_status)

            # Guarantee 1:1..N on run_events inside the exact same transaction.
            created_event = await event_store.insert_in_tx(
                conn,
                run_id=new_run_id,
                event_type="RUN_CREATED",
                payload={
                    "request_id": request_id,
                    "session_id": session_id,
                    "question": question,
                    "status": "QUEUED",
                },
            )

    if created_event is not None:
        event_store.hub.publish(created_event)

    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        scheduler.notify()

    return CreateRunResponse(
        run_id=new_run_id,
        request_id=request_id,
        session_id=session_id,
        status="QUEUED",
        replayed=False,
        links=_links_for(new_run_id),
    )


@router.get("", response_model=RunListResponse)
async def list_runs(
    request: Request,
    session_id: str | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
) -> RunListResponse:
    db: DatabasePool = request.app.state.db
    async with db.pool.acquire() as conn:
        if session_id:
            rows = await conn.fetch(
                """
                SELECT
                    r.run_id, r.request_id, r.session_id, r.question, r.status,
                    r.searches_used, r.fetches_used, r.fetch_failures, r.turns_used,
                    r.created_at, r.completed_at,
                    n.status AS notification_status
                FROM research_runs r
                LEFT JOIN notification_outbox n ON n.run_id = r.run_id
                WHERE r.session_id = $1
                ORDER BY r.created_at ASC
                LIMIT $2;
                """,
                session_id.strip(),
                limit,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT
                    r.run_id, r.request_id, r.session_id, r.question, r.status,
                    r.searches_used, r.fetches_used, r.fetch_failures, r.turns_used,
                    r.created_at, r.completed_at,
                    n.status AS notification_status
                FROM research_runs r
                LEFT JOIN notification_outbox n ON n.run_id = r.run_id
                ORDER BY r.created_at DESC
                LIMIT $1;
                """,
                limit,
            )
    return RunListResponse(
        runs=[
            RunSummaryItem(
                run_id=str(row["run_id"]),
                request_id=str(row["request_id"]),
                session_id=str(row["session_id"]) if row["session_id"] else None,
                question=str(row["question"]),
                status=str(row["status"]),
                searches_used=int(row["searches_used"]),
                fetches_used=int(row["fetches_used"]),
                fetch_failures=int(row["fetch_failures"]),
                turns_used=int(row["turns_used"]),
                notification_status=(
                    str(row["notification_status"]) if row["notification_status"] else None
                ),
                created_at=format_ts(row["created_at"]) or "",
                completed_at=format_ts(row["completed_at"]),
            )
            for row in rows
        ]
    )


@router.get("/{run_id}", response_model=RunDetailResponse)
async def get_run(request: Request, run_id: str) -> RunDetailResponse:
    settings: Settings = request.app.state.settings
    db: DatabasePool = request.app.state.db

    async with db.pool.acquire() as conn:
        run_row = await conn.fetchrow(
            "SELECT * FROM research_runs WHERE run_id = $1;",
            run_id,
        )
        if run_row is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")

        search_rows = await conn.fetch(
            """
            SELECT search_id, search_ordinal, turn_number, query, result_count, status, created_at
            FROM run_searches
            WHERE run_id = $1
            ORDER BY search_ordinal ASC;
            """,
            run_id,
        )
        article_rows = await conn.fetch(
            """
            SELECT
                ra.article_id, ra.requested_url, ra.resolution_mode,
                ra.budget_charged, ra.error_detail, ra.created_at,
                a.canonical_url, a.title, a.is_wikipedia
            FROM run_articles ra
            JOIN articles a ON a.article_id = ra.article_id
            WHERE ra.run_id = $1
            ORDER BY ra.created_at ASC;
            """,
            run_id,
        )
        notif_row = await conn.fetchrow(
            """
            SELECT notification_id, idempotency_key, target_url, status,
                   attempt_count, max_attempts, next_attempt_at,
                   last_http_status, last_error, delivered_at
            FROM notification_outbox
            WHERE run_id = $1;
            """,
            run_id,
        )

    notification = (
        NotificationSummary(
            notification_id=str(notif_row["notification_id"]),
            idempotency_key=str(notif_row["idempotency_key"]),
            target_url=str(notif_row["target_url"]),
            status=str(notif_row["status"]),
            attempt_count=int(notif_row["attempt_count"]),
            max_attempts=int(notif_row["max_attempts"]),
            next_attempt_at=format_ts(notif_row["next_attempt_at"]),
            last_http_status=(
                int(notif_row["last_http_status"])
                if notif_row["last_http_status"] is not None
                else None
            ),
            last_error=str(notif_row["last_error"]) if notif_row["last_error"] else None,
            delivered_at=format_ts(notif_row["delivered_at"]),
        )
        if notif_row is not None
        else None
    )

    return RunDetailResponse(
        run_id=str(run_row["run_id"]),
        request_id=str(run_row["request_id"]),
        session_id=str(run_row["session_id"]) if run_row["session_id"] else None,
        question=str(run_row["question"]),
        status=str(run_row["status"]),
        budgets=RunBudgets(
            searches_used=int(run_row["searches_used"]),
            searches_max=settings.MAX_SEARCHES_PER_RUN,
            fetches_used=int(run_row["fetches_used"]),
            fetches_max=settings.MAX_FETCHES_PER_RUN,
            fetch_failures=int(run_row["fetch_failures"]),
            fetch_failures_max=settings.MAX_FETCH_FAILURES_PER_RUN,
            turns_used=int(run_row["turns_used"]),
            turns_max=settings.MAX_TURNS,
        ),
        llm_model=str(run_row["llm_model"]),
        answer=_decode_jsonb(run_row["answer_json"]),
        assessment=_decode_jsonb(run_row["assessment_json"]),
        error=_decode_jsonb(run_row["error_json"]),
        callback_url=str(run_row["callback_url"]),
        searches=[
            RunSearchItem(
                search_id=str(r["search_id"]),
                search_ordinal=int(r["search_ordinal"]),
                turn_number=int(r["turn_number"]),
                query=str(r["query"]),
                result_count=int(r["result_count"]),
                status=str(r["status"]),
                created_at=format_ts(r["created_at"]) or "",
            )
            for r in search_rows
        ],
        articles=[
            RunArticleItem(
                article_id=str(r["article_id"]),
                requested_url=str(r["requested_url"]),
                canonical_url=str(r["canonical_url"]) if r["canonical_url"] else None,
                title=str(r["title"]) if r["title"] else None,
                is_wikipedia=bool(r["is_wikipedia"]),
                resolution_mode=str(r["resolution_mode"]),
                budget_charged=bool(r["budget_charged"]),
                error_detail=str(r["error_detail"]) if r["error_detail"] else None,
                created_at=format_ts(r["created_at"]) or "",
            )
            for r in article_rows
        ],
        notification=notification,
        created_at=format_ts(run_row["created_at"]) or "",
        started_at=format_ts(run_row["started_at"]),
        completed_at=format_ts(run_row["completed_at"]),
        updated_at=format_ts(run_row["updated_at"]) or "",
    )


def _parse_last_event_id(request: Request, query_last_event_id: int | None) -> int:
    raw = request.headers.get("last-event-id")
    if raw is not None:
        try:
            return max(0, int(raw.strip()))
        except ValueError:
            return 0
    return max(0, query_last_event_id or 0)


@router.get("/{run_id}/events")
async def stream_run_events(
    request: Request,
    run_id: str,
    last_event_id: int | None = Query(default=None, ge=0),
) -> StreamingResponse:
    settings: Settings = request.app.state.settings
    db: DatabasePool = request.app.state.db
    event_store: EventStore = request.app.state.event_store

    async with db.pool.acquire() as conn:
        exists = await conn.fetchval(
            "SELECT 1 FROM research_runs WHERE run_id = $1;",
            run_id,
        )
    if not exists:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")

    start_after = _parse_last_event_id(request, last_event_id)

    async def event_generator() -> AsyncIterator[str]:
        # Subscribe BEFORE replaying DB rows to prevent race/gap loss.
        queue = event_store.hub.subscribe(run_id)
        last_sent = start_after
        try:
            historical = await event_store.list_since(run_id, after_seq_id=start_after)
            for evt in historical:
                if evt.seq_id <= last_sent:
                    continue
                last_sent = evt.seq_id
                yield evt.to_sse_frame()

            while True:
                if await request.is_disconnected():
                    break
                try:
                    live_evt = await asyncio.wait_for(
                        queue.get(), timeout=settings.SSE_KEEPALIVE_SEC
                    )
                except TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                if live_evt.seq_id <= last_sent:
                    continue
                last_sent = live_evt.seq_id
                yield live_evt.to_sse_frame()
        finally:
            event_store.hub.unsubscribe(run_id, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{run_id}/debug")
async def get_run_debug(request: Request, run_id: str) -> dict[str, Any]:
    """Return full chronological run_events timeline (LLM turns + guard decisions) for debugging."""
    db: DatabasePool = request.app.state.db
    event_store: EventStore = request.app.state.event_store

    async with db.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT run_id, request_id, session_id, question, status, llm_model,
                   searches_used, fetches_used, fetch_failures, turns_used
            FROM research_runs
            WHERE run_id = $1;
            """,
            run_id,
        )
    if row is None:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")

    events = await event_store.list_since(run_id, after_seq_id=0)
    return {
        "run": dict(row),
        "events": [
            {
                "seq_id": e.seq_id,
                "event_type": e.event_type,
                "payload": e.payload,
                "created_at": e.created_at,
            }
            for e in events
        ],
    }


@router.post("/{run_id}/notifications/retry", response_model=NotificationSummary)
async def retry_notification(request: Request, run_id: str) -> NotificationSummary:
    db: DatabasePool = request.app.state.db
    event_store: EventStore = request.app.state.event_store

    async with db.pool.acquire() as conn:
        async with conn.transaction():
            notif = await conn.fetchrow(
                "SELECT * FROM notification_outbox WHERE run_id = $1 FOR UPDATE;",
                run_id,
            )
            if notif is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"No notification found for run '{run_id}'.",
                )
            if str(notif["status"]) == "DELIVERED":
                raise HTTPException(
                    status_code=409,
                    detail="Notification has already been delivered.",
                )
            refreshed = await conn.fetchrow(
                """
                UPDATE notification_outbox
                SET status = 'PENDING',
                    attempt_count = 0,
                    next_attempt_at = NOW(),
                    last_error = NULL,
                    updated_at = NOW()
                WHERE run_id = $1
                RETURNING *;
                """,
                run_id,
            )
            assert refreshed is not None
            evt = await event_store.insert_in_tx(
                conn,
                run_id=run_id,
                event_type="NOTIFICATION_UPDATED",
                payload={
                    "notification_id": str(refreshed["notification_id"]),
                    "status": "PENDING",
                    "attempt_count": 0,
                    "max_attempts": int(refreshed["max_attempts"]),
                    "manual_retry": True,
                },
            )

    event_store.hub.publish(evt)
    outbox_worker = getattr(request.app.state, "outbox_worker", None)
    if outbox_worker is not None:
        outbox_worker.notify()

    return NotificationSummary(
        notification_id=str(refreshed["notification_id"]),
        idempotency_key=str(refreshed["idempotency_key"]),
        target_url=str(refreshed["target_url"]),
        status=str(refreshed["status"]),
        attempt_count=int(refreshed["attempt_count"]),
        max_attempts=int(refreshed["max_attempts"]),
        next_attempt_at=format_ts(refreshed["next_attempt_at"]),
        last_http_status=(
            int(refreshed["last_http_status"])
            if refreshed["last_http_status"] is not None
            else None
        ),
        last_error=str(refreshed["last_error"]) if refreshed["last_error"] else None,
        delivered_at=format_ts(refreshed["delivered_at"]),
    )
