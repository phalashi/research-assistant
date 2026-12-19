from __future__ import annotations

import asyncio
import json

import asyncpg
import httpx
import pytest

from app.core.config import Settings
from app.core.security import (
    SSRFValidationError,
    sign_hmac_sha256,
    validate_outbound_url,
    verify_hmac_sha256,
)
from app.core.utils import canonical_request_hash, new_id
from app.db.events import EventStore
from app.db.pool import DatabasePool
from app.main import create_app

# ---------------------------------------------------------------------------
# 1. Core Security & Utility Tests
# ---------------------------------------------------------------------------


def test_ssrf_blocks_private_loopback_metadata_and_bad_schemes() -> None:
    blocked = [
        "ftp://example.com/hook",
        "file:///etc/passwd",
        "http://localhost:8000/hook",
        "http://127.0.0.1:8000/hook",
        "http://10.0.0.5/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://user:pass@example.com/hook",
    ]
    for url in blocked:
        with pytest.raises(SSRFValidationError):
            validate_outbound_url(url)

    # DNS resolving to private IP must also be rejected.
    with pytest.raises(SSRFValidationError):
        validate_outbound_url(
            "https://internal.example.com/hook",
            resolve_host=lambda _host: ["192.168.1.25"],
        )

    # Explicit local receiver allowlist succeeds.
    local_hook = "http://127.0.0.1:8000/_webhook-receiver"
    assert validate_outbound_url(local_hook, allow_local_urls={local_hook}) == local_hook

    # Public URL succeeds.
    assert (
        validate_outbound_url(
            "https://hooks.example.org/research",
            resolve_host=lambda _host: ["93.184.216.34"],
        )
        == "https://hooks.example.org/research"
    )


def test_hmac_sign_and_verify() -> None:
    body = b'{"run_id":"run_123","status":"COMPLETED"}'
    sig = sign_hmac_sha256("super-secret", body)
    assert sig.startswith("sha256=")
    assert verify_hmac_sha256("super-secret", body, sig)
    assert not verify_hmac_sha256("wrong-secret", body, sig)
    assert not verify_hmac_sha256("super-secret", body + b"!", sig)


# ---------------------------------------------------------------------------
# 2. PostgreSQL 9-Table Schema, Constraints, Cascades & Native FTS Tests
# ---------------------------------------------------------------------------


async def test_schema_constraints_cascades_and_native_tsvector(db_pool: DatabasePool) -> None:
    async with db_pool.pool.acquire() as conn:
        # Pre-seeded 2 execution slots.
        slot_ids = [
            r["slot_id"]
            for r in await conn.fetch("SELECT slot_id FROM execution_slots ORDER BY slot_id;")
        ]
        assert slot_ids == [1, 2]

        # 3rd slot rejected by CHECK (slot_id IN (1, 2)).
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("INSERT INTO execution_slots (slot_id) VALUES (3);")

        # Insert a valid research_run.
        run_id = new_id("run")
        req_hash = canonical_request_hash(
            question="Who was Alan Turing?",
            callback_url="http://127.0.0.1:8000/_webhook-receiver",
        )
        await conn.execute(
            """
            INSERT INTO research_runs (run_id, request_id, request_hash, question, callback_url)
            VALUES ($1, 'req-schema-1', $2, 'Who was Alan Turing?', 'http://127.0.0.1:8000/_webhook-receiver');
            """,
            run_id,
            req_hash,
        )

        # Budget CHECK bounds enforced at DB level.
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "UPDATE research_runs SET searches_used = 4 WHERE run_id = $1;",
                run_id,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "UPDATE research_runs SET fetches_used = 4 WHERE run_id = $1;",
                run_id,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "UPDATE research_runs SET fetch_failures = 4 WHERE run_id = $1;",
                run_id,
            )

        # run_searches enforces 1..3 via search_ordinal.
        for ordinal in (1, 2, 3):
            await conn.execute(
                """
                INSERT INTO run_searches (search_id, run_id, search_ordinal, query)
                VALUES ($1, $2, $3, $4);
                """,
                new_id("srch"),
                run_id,
                ordinal,
                f"query {ordinal}",
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                """
                INSERT INTO run_searches (search_id, run_id, search_ordinal, query)
                VALUES ($1, $2, 4, 'query 4');
                """,
                new_id("srch"),
                run_id,
            )

        # Insert article, alias, passage (auto-indexed by tsv), and composite run_articles.
        article_id = new_id("art")
        await conn.execute(
            """
            INSERT INTO articles (article_id, canonical_url, title, status)
            VALUES ($1, 'https://en.wikipedia.org/wiki/Alan_Turing', 'Alan Turing', 'READY');
            """,
            article_id,
        )
        await conn.execute(
            """
            INSERT INTO url_aliases (alias_url, article_id, alias_type)
            VALUES ('https://en.m.wikipedia.org/wiki/Alan_Turing', $1, 'MOBILE');
            """,
            article_id,
        )
        await conn.execute(
            """
            INSERT INTO passages (passage_id, article_id, chunk_index, section_title, content)
            VALUES (
                $1, $2, 0, 'Bletchley Park',
                'Alan Turing led Hut 8 and broke the naval Enigma cipher.'
            );
            """,
            new_id("pas"),
            article_id,
        )

        # Native Postgres tsvector full-text search works immediately with zero triggers.
        hits = await conn.fetch(
            """
            SELECT passage_id, ts_rank_cd(tsv, websearch_to_tsquery('english', $1)) AS rank
            FROM passages
            WHERE tsv @@ websearch_to_tsquery('english', $1)
            ORDER BY rank DESC;
            """,
            "Enigma cipher Hut 8",
        )
        assert len(hits) == 1

        # Composite PK (run_id, article_id) prevents duplicate join rows.
        await conn.execute(
            """
            INSERT INTO run_articles (
                run_id, article_id, requested_url, resolution_mode, budget_charged
            )
            VALUES ($1, $2, 'https://en.wikipedia.org/wiki/Alan_Turing', 'FETCHED_NEW', TRUE);
            """,
            run_id,
            article_id,
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                """
                INSERT INTO run_articles (run_id, article_id, requested_url, resolution_mode)
                VALUES ($1, $2, 'https://en.wikipedia.org/wiki/Alan_Turing', 'REUSED_CACHE');
                """,
                run_id,
                article_id,
            )

        # Attach slot 1 to run_id and add notification_outbox row.
        await conn.execute(
            "UPDATE execution_slots SET run_id = $1 WHERE slot_id = 1;",
            run_id,
        )
        await conn.execute(
            """
            INSERT INTO notification_outbox (
                notification_id, run_id, idempotency_key, target_url, payload_json
            )
            VALUES ($1, $2, $3, 'http://127.0.0.1:8000/_webhook-receiver', '{}'::jsonb);
            """,
            new_id("ntf"),
            run_id,
            f"run_{run_id}",
        )
        # UNIQUE(run_id) on notification_outbox enforced.
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                """
                INSERT INTO notification_outbox (
                    notification_id, run_id, idempotency_key, target_url, payload_json
                )
                VALUES ($1, $2, $3, 'http://127.0.0.1:8000/_webhook-receiver', '{}'::jsonb);
                """,
                new_id("ntf"),
                run_id,
                f"run_{run_id}_dup",
            )

        # Deleting research_run sets execution_slots.run_id = NULL and cascades children.
        await conn.execute("DELETE FROM research_runs WHERE run_id = $1;", run_id)
        slot_run = await conn.fetchval("SELECT run_id FROM execution_slots WHERE slot_id = 1;")
        assert slot_run is None
        assert await conn.fetchval("SELECT COUNT(*) FROM run_searches;") == 0
        assert await conn.fetchval("SELECT COUNT(*) FROM run_articles;") == 0
        assert await conn.fetchval("SELECT COUNT(*) FROM notification_outbox;") == 0


# ---------------------------------------------------------------------------
# 3. Intake API, Stripe-Style Idempotency & Concurrency Tests
# ---------------------------------------------------------------------------


async def test_stripe_style_idempotency_replay_and_mismatch(client: httpx.AsyncClient) -> None:
    payload = {
        "request_id": "ext-req-001",
        "question": "How did Alan Turing contribute to breaking Enigma?",
    }

    # First submission creates run.
    r1 = await client.post("/v1/runs", json=payload)
    assert r1.status_code == 202
    assert r1.headers.get("idempotent-replayed") is None
    assert "x-request-id" in r1.headers
    d1 = r1.json()
    assert d1["status"] == "QUEUED"
    assert d1["replayed"] is False
    run_id = d1["run_id"]

    # Identical retry (with extra whitespace) replays exact same run_id.
    r2 = await client.post(
        "/v1/runs",
        json={
            "request_id": "ext-req-001",
            "question": "  How did Alan Turing   contribute to breaking Enigma? ",
        },
    )
    assert r2.status_code == 202
    assert r2.headers.get("idempotent-replayed") == "true"
    d2 = r2.json()
    assert d2["run_id"] == run_id
    assert d2["replayed"] is True

    # Same request_id with DIFFERENT payload fails fast with 409 Conflict.
    r3 = await client.post(
        "/v1/runs",
        json={
            "request_id": "ext-req-001",
            "question": "Completely different question",
        },
    )
    assert r3.status_code == 409
    err = r3.json()["error"]
    assert err["code"] == "IDEMPOTENCY_PAYLOAD_MISMATCH"
    assert err["existing_run_id"] == run_id
    assert err["existing_status"] == "QUEUED"
    assert err["status_url"] == f"/v1/runs/{run_id}"

    # Verify strictly 1 run row exists and RUN_CREATED event was persisted.
    runs_resp = await client.get("/v1/runs")
    assert runs_resp.status_code == 200
    assert len(runs_resp.json()["runs"]) == 1

    detail = await client.get(f"/v1/runs/{run_id}")
    assert detail.status_code == 200
    assert detail.json()["request_id"] == "ext-req-001"


async def test_idempotency_key_header_and_concurrent_burst(client: httpx.AsyncClient) -> None:
    # 20 concurrent identical submissions via Idempotency-Key header create strictly 1 run.
    async def submit() -> httpx.Response:
        return await client.post(
            "/v1/runs",
            headers={"Idempotency-Key": "burst-req-999"},
            json={"question": "What is CRISPR-Cas9?"},
        )

    responses = await asyncio.gather(*(submit() for _ in range(20)))
    assert all(r.status_code == 202 for r in responses)
    run_ids = {r.json()["run_id"] for r in responses}
    assert len(run_ids) == 1

    runs_resp = await client.get("/v1/runs")
    assert len(runs_resp.json()["runs"]) == 1


async def test_ssrf_rejection_and_system_endpoints(client: httpx.AsyncClient) -> None:
    bad = await client.post(
        "/v1/runs",
        json={
            "request_id": "ssrf-req-1",
            "question": "Test SSRF callback",
            "callback_url": "http://169.254.169.254/latest/meta-data/",
        },
    )
    assert bad.status_code == 422

    health = await client.get("/healthz")
    assert health.status_code == 200
    assert health.json() == {
        "status": "ok",
        "database": "ok",
        "active_slots": 0,
        "queued_runs": 0,
        "kb_ready_articles": 0,
    }

    slots = await client.get("/v1/system/slots")
    assert slots.status_code == 200
    assert [s["slot_id"] for s in slots.json()["slots"]] == [1, 2]

    kb = await client.get("/v1/kb/articles")
    assert kb.status_code == 200
    assert kb.json()["articles"] == []


# ---------------------------------------------------------------------------
# 4. Simplex SSE Streaming, Last-Event-ID Replay & Keep-Alive Tests
# ---------------------------------------------------------------------------


async def test_sse_replay_live_events_and_keepalive(test_settings: Settings) -> None:
    import socket

    import uvicorn

    # Bind an ephemeral free localhost port so httpx streams real chunked SSE over TCP.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    app = create_app(test_settings)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)

    base_url = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as live_client:
            r = await live_client.post(
                "/v1/runs",
                json={"request_id": "sse-req-1", "question": "Explain quantum entanglement"},
            )
            assert r.status_code == 202
            run_id = r.json()["run_id"]
            event_store: EventStore = app.state.event_store

            # Add a second historical event before connecting.
            evt2 = await event_store.append(
                run_id, "SEARCH_EXECUTED", {"query": "quantum entanglement"}
            )

            # Stream from seq 0 -> receives RUN_CREATED, SEARCH_EXECUTED, live event, keep-alive.
            frames: list[str] = []

            async def publish_live() -> None:
                await asyncio.sleep(0.05)
                await event_store.append(
                    run_id, "ARTICLE_INGESTED", {"title": "Quantum entanglement"}
                )

            pub_task = asyncio.create_task(publish_live())
            async with live_client.stream("GET", f"/v1/runs/{run_id}/events") as resp:
                assert resp.status_code == 200
                assert "text/event-stream" in resp.headers["content-type"]
                assert resp.headers["x-accel-buffering"] == "no"
                assert resp.headers["cache-control"] == "no-cache"

                async for line in resp.aiter_lines():
                    if line:
                        frames.append(line)
                    if ": keep-alive" in line:
                        break

            await pub_task
            joined = "\n".join(frames)
            assert "event: RUN_CREATED" in joined
            assert "event: SEARCH_EXECUTED" in joined
            assert "event: ARTICLE_INGESTED" in joined
            assert ": keep-alive" in joined

            # Reconnecting with Last-Event-ID = evt2.seq_id skips RUN_CREATED & SEARCH_EXECUTED.
            replayed_events: list[str] = []
            async with live_client.stream(
                "GET",
                f"/v1/runs/{run_id}/events",
                headers={"Last-Event-ID": str(evt2.seq_id)},
            ) as resp:
                async for line in resp.aiter_lines():
                    if line.startswith("data: "):
                        replayed_events.append(json.loads(line[6:])["event_type"])
                    if ": keep-alive" in line:
                        break

            assert replayed_events == ["ARTICLE_INGESTED"]
    finally:
        server.should_exit = True
        await server_task


# ---------------------------------------------------------------------------
# 5. Programmatic RESET_DB_ON_STARTUP Verification
# ---------------------------------------------------------------------------


async def test_reset_db_on_startup_clears_previous_data(test_settings: Settings) -> None:
    # Seed a run with RESET_DB_ON_STARTUP=False.
    app1 = create_app(test_settings.model_copy(update={"RESET_DB_ON_STARTUP": False}))
    async with app1.router.lifespan_context(app1):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app1), base_url="http://testserver"
        ) as c1:
            r = await c1.post(
                "/v1/runs",
                json={"request_id": "persist-check-1", "question": "Check startup reset"},
            )
            assert r.status_code == 202
            assert len((await c1.get("/v1/runs")).json()["runs"]) >= 1

    # Boot new server with RESET_DB_ON_STARTUP=True -> DB starts completely clean.
    app2 = create_app(test_settings.model_copy(update={"RESET_DB_ON_STARTUP": True}))
    async with app2.router.lifespan_context(app2):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app2), base_url="http://testserver"
        ) as c2:
            assert (await c2.get("/v1/runs")).json()["runs"] == []
            assert [s["slot_id"] for s in (await c2.get("/v1/system/slots")).json()["slots"]] == [
                1,
                2,
            ]
