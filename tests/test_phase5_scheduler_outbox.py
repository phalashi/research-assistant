from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx

from app.core.config import Settings
from app.core.security import sign_hmac_sha256
from app.core.utils import canonical_request_hash, new_id, utc_now
from app.db.events import EventHub, EventStore
from app.db.pool import DatabasePool
from app.engine.scheduler import ExecutionSlotScheduler
from app.main import create_app
from app.notifications.outbox import WebhookOutboxWorker, build_webhook_payload


async def _seed_queued_run(
    db: DatabasePool,
    req_id: str,
    question: str = "Test question",
    callback_url: str = "http://testserver/_webhook-receiver",
) -> str:
    run_id = new_id("run")
    h = canonical_request_hash(question=question, callback_url=callback_url)
    async with db.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO research_runs (run_id, request_id, request_hash, question, callback_url)
            VALUES ($1, $2, $3, $4, $5);
            """,
            run_id,
            req_id,
            h,
            question,
            callback_url,
        )
    return run_id


async def test_scheduler_enforces_max_two_active_runs_globally(
    db_pool: DatabasePool,
    test_settings: Settings,
) -> None:
    run_ids = [await _seed_queued_run(db_pool, f"conc-req-{i}", f"Question {i}") for i in range(4)]

    current_active = 0
    max_observed_active = 0
    completed_ids: list[str] = []

    async def fake_executor(run_id: str) -> None:
        nonlocal current_active, max_observed_active
        current_active += 1
        max_observed_active = max(max_observed_active, current_active)
        try:
            await asyncio.sleep(0.12)
            async with db_pool.pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE research_runs
                        SET status = 'COMPLETED', completed_at = NOW(), updated_at = NOW()
                        WHERE run_id = $1;
                        """,
                        run_id,
                    )
                    await conn.execute(
                        """
                        UPDATE execution_slots
                        SET run_id = NULL, worker_id = NULL, claimed_at = NULL,
                            heartbeat_at = NULL, lease_expires_at = NULL
                        WHERE run_id = $1;
                        """,
                        run_id,
                    )
            completed_ids.append(run_id)
        finally:
            current_active -= 1

    fast_settings = test_settings.model_copy(
        update={
            "SCHEDULER_POLL_INTERVAL_SEC": 0.03,
            "SLOT_HEARTBEAT_SEC": 0.05,
            "SLOT_LEASE_SEC": 5.0,
        }
    )
    scheduler = ExecutionSlotScheduler(
        settings=fast_settings,
        db=db_pool,
        event_store=EventStore(db_pool, EventHub()),
        run_executor=fake_executor,
    )
    await scheduler.start()
    try:
        for _ in range(100):
            if len(completed_ids) == 4:
                break
            await asyncio.sleep(0.03)
    finally:
        await scheduler.stop()

    assert set(completed_ids) == set(run_ids)
    assert max_observed_active == 2

    async with db_pool.pool.acquire() as conn:
        busy = await conn.fetchval("SELECT COUNT(*) FROM execution_slots WHERE run_id IS NOT NULL;")
    assert busy == 0


async def test_scheduler_reaps_expired_slot_lease(
    db_pool: DatabasePool,
    test_settings: Settings,
) -> None:
    stale_run = await _seed_queued_run(db_pool, "stale-run-1", "Crashed worker run")
    fresh_run = await _seed_queued_run(db_pool, "fresh-run-1", "Waiting run")

    expired_at = utc_now() - timedelta(seconds=60)
    async with db_pool.pool.acquire() as conn:
        await conn.execute(
            "UPDATE research_runs SET status = 'RUNNING' WHERE run_id = $1;",
            stale_run,
        )
        await conn.execute(
            """
            UPDATE execution_slots
            SET run_id = $1, worker_id = 'dead-wrk', claimed_at = $2,
                heartbeat_at = $2, lease_expires_at = $2
            WHERE slot_id = 1;
            """,
            stale_run,
            expired_at,
        )

    event_store = EventStore(db_pool, EventHub())
    scheduler = ExecutionSlotScheduler(
        settings=test_settings,
        db=db_pool,
        event_store=event_store,
        run_executor=lambda _rid: asyncio.sleep(0),
    )

    reaped = await scheduler.reap_expired_slots()
    assert reaped == [1]

    async with db_pool.pool.acquire() as conn:
        stale_status = await conn.fetchval(
            "SELECT status FROM research_runs WHERE run_id = $1;", stale_run
        )
    assert stale_status == "FAILED"

    claimed = await scheduler.claim_next_slot()
    assert claimed == (1, fresh_run)


async def test_webhook_outbox_retries_hmac_and_fault_isolation(
    test_settings: Settings,
) -> None:
    fast_settings = test_settings.model_copy(
        update={
            "DEFAULT_WEBHOOK_URL": "http://testserver/_webhook-receiver",
            "OUTBOX_BACKOFF_SECONDS": (0.04, 0.04, 0.04, 0.04),
            "OUTBOX_POLL_INTERVAL_SEC": 0.02,
        }
    )
    app = create_app(fast_settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            db: DatabasePool = app.state.db
            event_store: EventStore = app.state.event_store

            # 1. Configure built-in receiver to fail first 2 attempts, then succeed on attempt 3.
            cfg = await client.post(
                "/_webhook-receiver/config",
                json={"mode": "fail_next_n", "fail_count": 2},
            )
            assert cfg.status_code == 200

            # Seed completed run + PENDING outbox row.
            run_id = await _seed_queued_run(db, "wh-retry-1", "Test webhook retries")
            answer = {"summary": "Verified answer.", "claims": [], "citations": [], "gaps": []}
            assessment = {"recommended_status": "COMPLETED", "confidence": {"score": 1.0}}
            payload = build_webhook_payload(
                run_id=run_id,
                request_id="wh-retry-1",
                session_id=None,
                question="Test webhook retries",
                status="COMPLETED",
                answer=answer,
                assessment=assessment,
                error=None,
            )
            payload_str = json.dumps(payload, separators=(",", ":"), sort_keys=True)
            sig = sign_hmac_sha256(fast_settings.WEBHOOK_HMAC_SECRET, payload_str.encode("utf-8"))

            async with db.pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE research_runs
                    SET status = 'COMPLETED', answer_json = $2::jsonb,
                        assessment_json = $3::jsonb, completed_at = NOW()
                    WHERE run_id = $1;
                    """,
                    run_id,
                    json.dumps(answer),
                    json.dumps(assessment),
                )
                await conn.execute(
                    """
                    INSERT INTO notification_outbox (
                        notification_id, run_id, idempotency_key, target_url,
                        payload_json, signature_header, status, max_attempts
                    )
                    VALUES ($1, $2, $3, $4, $5::jsonb, $6, 'PENDING', 5);
                    """,
                    new_id("ntf"),
                    run_id,
                    f"run_{run_id}",
                    "http://testserver/_webhook-receiver",
                    payload_str,
                    sig,
                )

            worker = WebhookOutboxWorker(
                settings=fast_settings,
                db=db,
                event_store=event_store,
                http_client=client,
            )
            await worker.start()
            try:
                for _ in range(80):
                    detail = (await client.get(f"/v1/runs/{run_id}")).json()
                    if detail["notification"]["status"] == "DELIVERED":
                        break
                    await asyncio.sleep(0.03)
            finally:
                await worker.stop()

            detail = (await client.get(f"/v1/runs/{run_id}")).json()
            assert detail["notification"]["status"] == "DELIVERED"
            assert detail["notification"]["attempt_count"] == 3
            assert detail["notification"]["idempotency_key"] == f"run_{run_id}"

            deliveries = (await client.get("/_webhook-receiver/deliveries")).json()["deliveries"]
            assert len(deliveries) == 3
            assert all(d["signature_valid"] is True for d in deliveries)
            assert all(d["idempotency_key"] == f"run_{run_id}" for d in deliveries)

            events = await event_store.list_since(run_id, 0)
            notif_statuses = [
                e.payload["status"] for e in events if e.event_type == "NOTIFICATION_UPDATED"
            ]
            assert notif_statuses == ["RETRYING", "RETRYING", "DELIVERED"]

            # 2. Terminal failure (always_fail -> 5 attempts -> FAILED) leaves answer intact!
            await client.post("/_webhook-receiver/config", json={"mode": "always_fail"})
            run2 = await _seed_queued_run(db, "wh-fail-1", "Test fault isolation")
            async with db.pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE research_runs
                    SET status = 'COMPLETED', answer_json = $2::jsonb,
                        assessment_json = $3::jsonb, completed_at = NOW()
                    WHERE run_id = $1;
                    """,
                    run2,
                    json.dumps(answer),
                    json.dumps(assessment),
                )
                await conn.execute(
                    """
                    INSERT INTO notification_outbox (
                        notification_id, run_id, idempotency_key, target_url,
                        payload_json, signature_header, status, max_attempts
                    )
                    VALUES ($1, $2, $3, $4, $5::jsonb, $6, 'PENDING', 5);
                    """,
                    new_id("ntf"),
                    run2,
                    f"run_{run2}",
                    "http://testserver/_webhook-receiver",
                    payload_str,
                    sig,
                )

            await worker.start()
            try:
                for _ in range(120):
                    d2 = (await client.get(f"/v1/runs/{run2}")).json()
                    if d2["notification"]["status"] == "FAILED":
                        break
                    await asyncio.sleep(0.03)
            finally:
                await worker.stop()

            d2 = (await client.get(f"/v1/runs/{run2}")).json()
            assert d2["notification"]["status"] == "FAILED"
            assert d2["notification"]["attempt_count"] == 5
            # Research result & assessment remain 100% available despite webhook failure!
            assert d2["status"] == "COMPLETED"
            assert d2["answer"]["summary"] == "Verified answer."
            assert d2["assessment"]["recommended_status"] == "COMPLETED"

            # 3. Manual retry succeeds once receiver becomes healthy again.
            await client.post("/_webhook-receiver/config", json={"mode": "healthy"})
            retry_resp = await client.post(f"/v1/runs/{run2}/notifications/retry")
            assert retry_resp.status_code == 200
            assert retry_resp.json()["status"] == "PENDING"

            assert await worker.process_one_due() is True
            d2_after = (await client.get(f"/v1/runs/{run2}")).json()
            assert d2_after["notification"]["status"] == "DELIVERED"
