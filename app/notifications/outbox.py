from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

import httpx

from app.core.config import Settings
from app.core.security import sign_hmac_sha256
from app.core.utils import utc_now
from app.db.events import EventStore
from app.db.pool import DatabasePool

logger = logging.getLogger(__name__)


def build_webhook_payload(
    *,
    run_id: str,
    request_id: str,
    session_id: str | None,
    question: str,
    status: str,
    answer: dict[str, Any] | None,
    assessment: dict[str, Any] | None,
    error: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build deterministic outbound webhook notification JSON payload."""
    return {
        "event": "research_run.finished",
        "run_id": run_id,
        "request_id": request_id,
        "session_id": session_id,
        "question": question,
        "status": status,
        "answer": answer,
        "assessment": assessment,
        "error": error,
    }


class WebhookOutboxWorker:
    """Async webhook dispatcher using PostgreSQL FOR UPDATE SKIP LOCKED.

    Signs every outbound payload with HMAC-SHA256, sets ``Idempotency-Key: run_<run_id>``,
    retries failed deliveries on ``OUTBOX_BACKOFF_SECONDS`` (default 2s, 4s, 8s, 12s;
    max 5 attempts), and emits ``NOTIFICATION_UPDATED`` SSE events without ever affecting
    the stored research result.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabasePool,
        event_store: EventStore,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._event_store = event_store
        self._external_client = http_client
        self._wakeup = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def notify(self) -> None:
        self._wakeup.set()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._poll_loop(), name="webhook-outbox-worker")

    async def stop(self) -> None:
        self._stop.set()
        self._wakeup.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _claim_due_notification(self) -> dict[str, Any] | None:
        delivering_timeout = float(self._settings.OUTBOX_DELIVERING_TIMEOUT_SEC)
        async with self._db.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT notification_id, run_id, idempotency_key, target_url,
                           payload_json, signature_header, attempt_count, max_attempts
                    FROM notification_outbox
                    WHERE (
                        status IN ('PENDING', 'RETRYING')
                        AND next_attempt_at <= NOW()
                    ) OR (
                        status = 'DELIVERING'
                        AND updated_at <= NOW() - make_interval(secs => $1)
                    )
                    ORDER BY next_attempt_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1;
                    """,
                    delivering_timeout,
                )
                if row is None:
                    return None
                await conn.execute(
                    """
                    UPDATE notification_outbox
                    SET status = 'DELIVERING', updated_at = NOW()
                    WHERE notification_id = $1;
                    """,
                    row["notification_id"],
                )
        return dict(row)

    async def process_one_due(self) -> bool:
        """Claim and attempt delivery of a single due outbox row. Returns True if work ran."""
        item = await self._claim_due_notification()
        if item is None:
            return False

        notification_id = str(item["notification_id"])
        run_id = str(item["run_id"])
        idempotency_key = str(item["idempotency_key"])
        target_url = str(item["target_url"])
        attempt_count = int(item["attempt_count"]) + 1
        max_attempts = int(item["max_attempts"])

        raw_payload = item["payload_json"]
        parsed_payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
        body_bytes = json.dumps(parsed_payload, separators=(",", ":"), sort_keys=True).encode(
            "utf-8"
        )
        # Always sign the exact canonical bytes sent over the wire (JSONB may normalize spacing).
        signature = sign_hmac_sha256(self._settings.WEBHOOK_HMAC_SECRET, body_bytes)
        headers = {
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
            "X-Webhook-Signature": signature,
        }

        http_status: int | None = None
        error_text: str | None = None
        delivered = False

        async def _post(client: httpx.AsyncClient) -> None:
            nonlocal http_status, error_text, delivered
            try:
                resp = await client.post(target_url, content=body_bytes, headers=headers)
                http_status = resp.status_code
                if 200 <= resp.status_code < 300:
                    delivered = True
                else:
                    error_text = f"HTTP {resp.status_code}: {resp.text[:200]}"
            except httpx.HTTPError as exc:
                error_text = f"Network error: {exc}"

        if self._external_client is not None:
            await _post(self._external_client)
        else:
            async with httpx.AsyncClient(timeout=10.0) as own_client:
                await _post(own_client)

        notif_event: Any = None
        async with self._db.pool.acquire() as conn:
            async with conn.transaction():
                if delivered:
                    new_status = "DELIVERED"
                    await conn.execute(
                        """
                        UPDATE notification_outbox
                        SET status = 'DELIVERED',
                            attempt_count = $2,
                            signature_header = $3,
                            last_http_status = $4,
                            last_error = NULL,
                            delivered_at = NOW(),
                            updated_at = NOW()
                        WHERE notification_id = $1;
                        """,
                        notification_id,
                        attempt_count,
                        signature,
                        http_status,
                    )
                    next_attempt_iso = None
                elif attempt_count >= max_attempts:
                    new_status = "FAILED"
                    await conn.execute(
                        """
                        UPDATE notification_outbox
                        SET status = 'FAILED',
                            attempt_count = $2,
                            signature_header = $3,
                            last_http_status = $4,
                            last_error = $5,
                            updated_at = NOW()
                        WHERE notification_id = $1;
                        """,
                        notification_id,
                        attempt_count,
                        signature,
                        http_status,
                        error_text,
                    )
                    next_attempt_iso = None
                else:
                    new_status = "RETRYING"
                    backoffs = self._settings.OUTBOX_BACKOFF_SECONDS
                    delay_sec = backoffs[min(attempt_count - 1, len(backoffs) - 1)]
                    next_at = utc_now() + timedelta(seconds=delay_sec)
                    next_attempt_iso = next_at.isoformat()
                    await conn.execute(
                        """
                        UPDATE notification_outbox
                        SET status = 'RETRYING',
                            attempt_count = $2,
                            signature_header = $3,
                            next_attempt_at = $4,
                            last_http_status = $5,
                            last_error = $6,
                            updated_at = NOW()
                        WHERE notification_id = $1;
                        """,
                        notification_id,
                        attempt_count,
                        signature,
                        next_at,
                        http_status,
                        error_text,
                    )

                notif_event = await self._event_store.insert_in_tx(
                    conn,
                    run_id=run_id,
                    event_type="NOTIFICATION_UPDATED",
                    payload={
                        "notification_id": notification_id,
                        "status": new_status,
                        "attempt_count": attempt_count,
                        "max_attempts": max_attempts,
                        "last_http_status": http_status,
                        "last_error": error_text,
                        "next_attempt_at": next_attempt_iso,
                    },
                )

        if notif_event is not None:
            self._event_store.hub.publish(notif_event)
        return True

    async def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                while not self._stop.is_set():
                    did_work = await self.process_one_due()
                    if not did_work:
                        break
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error in WebhookOutboxWorker poll loop")

            self._wakeup.clear()
            try:
                await asyncio.wait_for(
                    self._wakeup.wait(),
                    timeout=self._settings.OUTBOX_POLL_INTERVAL_SEC,
                )
            except TimeoutError:
                pass
