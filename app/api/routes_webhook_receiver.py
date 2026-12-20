from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.core.config import Settings
from app.core.security import verify_hmac_sha256
from app.core.utils import utc_now_iso

router = APIRouter(prefix="/_webhook-receiver", tags=["webhook-receiver"])


@dataclass
class WebhookReceiverStore:
    """Lightweight in-memory webhook sink for demoing HMAC verification & retry backoff."""

    mode: str = "healthy"  # healthy | fail_next_n | always_fail
    remaining_failures: int = 0
    deliveries: list[dict[str, Any]] = field(default_factory=list)
    seen_idempotency_keys: set[str] = field(default_factory=set)

    def configure(self, *, mode: str, fail_count: int = 0) -> None:
        self.mode = mode
        self.remaining_failures = max(0, fail_count) if mode == "fail_next_n" else 0

    def reset(self) -> None:
        self.mode = "healthy"
        self.remaining_failures = 0
        self.deliveries.clear()
        self.seen_idempotency_keys.clear()


class ReceiverConfigRequest(BaseModel):
    mode: str = Field(pattern="^(healthy|fail_next_n|always_fail)$")
    fail_count: int = Field(default=0, ge=0, le=20)


@router.post("")
async def receive_webhook(request: Request) -> JSONResponse:
    settings: Settings = request.app.state.settings
    store: WebhookReceiverStore = request.app.state.webhook_receiver

    raw_body = await request.body()
    sig_header = request.headers.get("x-webhook-signature", "")
    idem_key = request.headers.get("idempotency-key", "")
    sig_valid = verify_hmac_sha256(settings.WEBHOOK_HMAC_SECRET, raw_body, sig_header)

    try:
        parsed_body: Any = json.loads(raw_body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        parsed_body = {"raw": raw_body.decode("utf-8", errors="replace")}

    should_fail = False
    if store.mode == "always_fail":
        should_fail = True
    elif store.mode == "fail_next_n" and store.remaining_failures > 0:
        should_fail = True
        store.remaining_failures -= 1
        if store.remaining_failures == 0:
            store.mode = "healthy"

    duplicate = bool(idem_key and idem_key in store.seen_idempotency_keys)
    status_code = 500 if should_fail else 200
    if not should_fail and idem_key:
        store.seen_idempotency_keys.add(idem_key)

    record = {
        "received_at": utc_now_iso(),
        "idempotency_key": idem_key,
        "signature_valid": sig_valid,
        "duplicate": duplicate,
        "http_status": status_code,
        "run_id": parsed_body.get("run_id") if isinstance(parsed_body, dict) else None,
        "run_status": parsed_body.get("status") if isinstance(parsed_body, dict) else None,
    }
    store.deliveries.insert(0, record)
    del store.deliveries[100:]

    if should_fail:
        return JSONResponse(
            status_code=500,
            content={"ok": False, "error": "Simulated receiver failure", "record": record},
        )
    return JSONResponse(status_code=200, content={"ok": True, "record": record})


@router.get("/deliveries")
async def list_deliveries(request: Request) -> dict[str, Any]:
    store: WebhookReceiverStore = request.app.state.webhook_receiver
    return {
        "mode": store.mode,
        "remaining_failures": store.remaining_failures,
        "deliveries": store.deliveries,
    }


@router.post("/config")
async def configure_receiver(request: Request, payload: ReceiverConfigRequest) -> dict[str, Any]:
    store: WebhookReceiverStore = request.app.state.webhook_receiver
    store.configure(mode=payload.mode, fail_count=payload.fail_count)
    return {"mode": store.mode, "remaining_failures": store.remaining_failures}
