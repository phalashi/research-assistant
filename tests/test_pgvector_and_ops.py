from __future__ import annotations

import json
from typing import Any

import httpx

from app.core.config import Settings
from app.core.utils import canonical_request_hash, new_id
from app.db.events import EventHub, EventStore
from app.db.pool import DatabasePool
from app.engine.llm import LLMResponse, ToolCall
from app.engine.orchestrator import ResearchOrchestrator
from app.knowledge.ingestor import ArticleIngestor
from app.knowledge.retriever import PassageRetriever, RunPassageRegistry
from app.notifications.outbox import WebhookOutboxWorker


async def test_pgvector_embeddings_and_hybrid_rrf_typo_recall(db_pool: DatabasePool) -> None:
    """Ingesting an article stores 384-dim pgvector embeddings; hybrid RRF recalls typo queries."""
    run_id = new_id("run")
    cb = "http://127.0.0.1:8000/_webhook-receiver"
    async with db_pool.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO research_runs (run_id, request_id, request_hash, question, callback_url)
            VALUES ($1, 'pgvec-test-1', $2, 'Quantum computing', $3);
            """,
            run_id,
            canonical_request_hash(question="Quantum computing", callback_url=cb),
            cb,
        )

    class _StubWeb:
        async def web_search(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"results": []}

        async def fetch_webpage(self, url: str) -> dict[str, Any]:
            return {
                "requested_url": url,
                "final_url": "https://en.wikipedia.org/wiki/Quantum_computing",
                "status_code": 200,
                "title": "Quantum computing",
                "sections": [
                    {
                        "heading": "Overview",
                        "text": (
                            "Quantum computers harness superposition and entanglement using "
                            "qubits to accelerate certain cryptographic and simulation workloads."
                        ),
                    }
                ],
                "text": (
                    "Quantum computers harness superposition and entanglement using qubits "
                    "to accelerate certain cryptographic and simulation workloads."
                ),
            }

    event_store = EventStore(db_pool, EventHub())
    ingestor = ArticleIngestor(
        db_pool,
        event_store,
        _StubWeb(),
        resolve_host=lambda _h: ["198.35.26.96"],
    )
    res = await ingestor.ingest(
        run_id=run_id,
        requested_url="https://en.wikipedia.org/wiki/Quantum_computing",
    )
    assert res.ok is True

    # Confirm pgvector column is populated with 384-dim vector in PostgreSQL.
    async with db_pool.pool.acquire() as conn:
        vec_dims = await conn.fetchval(
            "SELECT vector_dims(embedding) FROM passages WHERE article_id = $1 LIMIT 1;",
            res.article_id,
        )
    assert vec_dims == 384

    # Query with a typo ("quantm superpositon entanglemnt") that misses exact lexical FTS;
    # pgvector cosine similarity over char-trigram/word vectors must still recall it!
    retriever = PassageRetriever(db_pool)
    reg = RunPassageRegistry()
    hits = await retriever.retrieve(
        query="quantm superpositon entanglemnt",
        registry=reg,
        top_k=3,
    )
    assert len(hits) >= 1
    assert "Quantum" in hits[0].title


async def test_outbox_reclaims_stale_delivering_notification(
    db_pool: DatabasePool,
    test_settings: Settings,
) -> None:
    """A notification stuck in DELIVERING past timeout (worker crash) is reclaimed and delivered."""
    run_id = new_id("run")
    ntf_id = new_id("ntf")
    cb = "https://receiver.example.com/hook"
    async with db_pool.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO research_runs (run_id, request_id, request_hash, question, callback_url)
            VALUES ($1, 'stale-deliv-1', $2, 'Test', $3);
            """,
            run_id,
            canonical_request_hash(question="Test", callback_url=cb),
            cb,
        )
        await conn.execute(
            """
            INSERT INTO notification_outbox (
                notification_id, run_id, idempotency_key, target_url,
                payload_json, status, updated_at
            )
            VALUES (
                $1, $2, $3, $4,
                '{"event":"research_run.finished"}'::jsonb,
                'DELIVERING',
                NOW() - INTERVAL '120 seconds'
            );
            """,
            ntf_id,
            run_id,
            f"run_{run_id}",
            cb,
        )

    received: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        received.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    cfg = test_settings.model_copy(update={"OUTBOX_DELIVERING_TIMEOUT_SEC": 30.0})
    event_store = EventStore(db_pool, EventHub())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        worker = WebhookOutboxWorker(
            settings=cfg,
            db=db_pool,
            event_store=event_store,
            http_client=client,
        )
        did_work = await worker.process_one_due()

    assert did_work is True
    assert received == [cb]
    async with db_pool.pool.acquire() as conn:
        status = await conn.fetchval(
            "SELECT status FROM notification_outbox WHERE notification_id = $1;",
            ntf_id,
        )
    assert status == "DELIVERED"


async def test_debug_capture_prompts_flag_controls_llm_turn_snapshot(
    db_pool: DatabasePool,
    test_settings: Settings,
) -> None:
    """When DEBUG_CAPTURE_PROMPTS=True, LLM_TURN events include prompt_messages."""
    run_id = new_id("run")
    cb = "http://127.0.0.1:8000/_webhook-receiver"
    async with db_pool.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO research_runs (run_id, request_id, request_hash, question, callback_url)
            VALUES ($1, 'dbg-prompt-1', $2, 'Who is Ada Lovelace?', $3);
            """,
            run_id,
            canonical_request_hash(question="Who is Ada Lovelace?", callback_url=cb),
            cb,
        )

    class _StubWeb:
        async def web_search(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"results": []}

        async def fetch_webpage(self, url: str) -> dict[str, Any]:
            return {
                "requested_url": url,
                "final_url": url,
                "status_code": 200,
                "title": "Ada Lovelace",
                "sections": [{"heading": "Bio", "text": "Ada Lovelace wrote the first algorithm."}],
                "text": "Ada Lovelace wrote the first algorithm.",
            }

    args_submit = {
        "summary": "Ada Lovelace wrote the first algorithm.",
        "claims": [],
        "gaps": ["No passages retrieved."],
        "confidence": "low",
    }

    class _OneShotLLM:
        async def complete(self, **kwargs: Any) -> LLMResponse:
            raw = json.dumps(args_submit)
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        call_id="c1",
                        name="submit_final_answer",
                        arguments=args_submit,
                        raw_arguments=raw,
                    )
                ],
                raw_assistant_message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "submit_final_answer", "arguments": raw},
                        }
                    ],
                },
                model="test-model",
            )

    cfg = test_settings.model_copy(update={"DEBUG_CAPTURE_PROMPTS": True})
    event_store = EventStore(db_pool, EventHub())
    orch = ResearchOrchestrator(
        settings=cfg,
        db=db_pool,
        event_store=event_store,
        llm_client=_OneShotLLM(),
        web_client=_StubWeb(),
        ingestor=ArticleIngestor(db_pool, event_store, _StubWeb()),
        retriever=PassageRetriever(db_pool),
    )
    await orch.execute_run(run_id)

    events = await event_store.list_since(run_id, 0)
    llm_events = [e for e in events if e.event_type == "LLM_TURN"]
    assert llm_events
    assert "prompt_messages" in llm_events[0].payload
    assert llm_events[0].payload["prompt_messages"][0]["role"] == "system"
