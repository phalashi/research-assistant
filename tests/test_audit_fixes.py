from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from app.assessment import ProcessHealthStats, assess_research_run
from app.core.config import Settings
from app.core.utils import canonical_request_hash, new_id
from app.db.events import EventHub, EventStore
from app.db.pool import DatabasePool
from app.engine.llm import OpenAICompatLLMClient
from app.engine.orchestrator import ResearchOrchestrator
from app.engine.scheduler import ExecutionSlotScheduler
from app.knowledge.ingestor import ArticleIngestor, chunk_article
from app.knowledge.retriever import PassageRetriever, RunPassageRegistry
from mcp_servers.web_tools_server import _extract_html_readable, fetch_generic_webpage


async def test_llm_fast_failover_on_long_429() -> None:
    """When primary returns 429 with >5s retry-after and fallback exists, fail over immediately."""
    calls: list[str] = []
    rate_events: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body["model"])
        if body["model"] == "primary-model":
            return httpx.Response(
                429,
                headers={"retry-after": "20"},
                json={"error": {"message": "Rate limit reached. Please try again in 20s."}},
            )
        return httpx.Response(
            200,
            json={
                "model": "fallback-model",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10},
            },
        )

    async def on_rl(info: dict[str, Any]) -> None:
        rate_events.append(info)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = OpenAICompatLLMClient(
            base_url="https://api.example.com/v1",
            api_key="k1",
            model="primary-model",
            fallback_base_url="https://api.example.com/v1",
            fallback_api_key="k2",
            fallback_model="fallback-model",
            rpm_limit=0,
            http_client=http_client,
        )
        resp = await client.complete(
            messages=[{"role": "user", "content": "hello"}],
            tools=[],
            on_rate_limit=on_rl,
        )

    assert resp.used_fallback is True
    assert resp.model == "fallback-model"
    assert calls == ["primary-model", "fallback-model"]
    assert rate_events and rate_events[0]["action"] == "failover"


def test_redirect_hop_ssrf_blocked() -> None:
    """A 302 redirect to AWS/GCP cloud metadata IP must be blocked before following."""

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://public.example.com/start":
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            )
        raise AssertionError(f"Should never have requested private target: {request.url}")

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http:
        res = fetch_generic_webpage("https://public.example.com/start", api_key="", client=http)

    assert res["status_code"] == 403
    assert "SSRF" in res["error"]


def test_html_boilerplate_stripped_and_chunk_overlap_works() -> None:
    html = """
    <html><head><title>News Article</title></head><body>
      <article>
        <div class="ad-banner">ADVERTISEMENT Buy now</div>
        <p>ADVERTISEMENT Birla AI Labs launched in New Delhi to build enterprise AI systems.</p>
        <p>Subscribe now</p>
        <p>The lab announced a dual mandate spanning research and industrial deployment.</p>
      </article>
    </body></html>
    """
    title, sections, text = _extract_html_readable(html, "https://news.example.com/birla")
    assert title == "News Article"
    assert "ADVERTISEMENT" not in text
    assert "Subscribe now" not in text
    assert "Birla AI Labs launched" in text

    # Unpunctuated blob > max_chars should hard-split, and multi-sentence sections should overlap.
    long_blob = " ".join(f"word{i}" for i in range(180))
    chunks = chunk_article(
        sections=[{"heading": "Body", "text": long_blob}],
        fallback_text="",
        max_chars=250,
        overlap_chars=50,
    )
    assert len(chunks) >= 3
    assert all(len(c.content) <= 250 for c in chunks)


def test_assessment_absence_misattribution_units_and_summary() -> None:
    reg = RunPassageRegistry()
    reg.register(
        passage_id="pas_1",
        article_id="art_1",
        canonical_url="https://en.wikipedia.org/wiki/Example",
        title="Example Corp",
        is_wikipedia=True,
        section_title="Overview",
        content="Example Corp raised $120 billion and has three co-founders.",
        score=0.9,
    )
    reg.register(
        passage_id="pas_2",
        article_id="art_2",
        canonical_url="https://news.example.com/example",
        title="Example News",
        is_wikipedia=False,
        section_title="Leadership",
        content="Example Corp was incorporated in 2024.",
        score=0.85,
    )

    answer = {
        "summary": "Example Corp raised $120B with 3 co-founders and launched in 2024.",
        "claims": [
            # Unit & small-number word normalization ($120B <-> $120 billion, 3 <-> three)
            {
                "text": "Example Corp raised $120B and has 3 co-founders.",
                "citations": ["P1"],
            },
            # Absence claim mentioning 2029 should NOT be flagged as UNSUPPORTED_FIGURE
            {
                "text": "No reliable source provides 2029 revenue figures for Example Corp.",
                "citations": ["P1"],
            },
            # Misattributed figure: 2024 is in P2, not P1
            {
                "text": "Example Corp was incorporated in 2024.",
                "citations": ["P1"],
            },
        ],
        "gaps": [],
        "confidence": "high",
    }

    res = assess_research_run(
        question="Tell me about Example Corp",
        answer=answer,
        registry=reg,
        stats=ProcessHealthStats(turns_used=3, searches_used=1, fetches_used=2),
    )

    assert res["claim_audits"][0]["unsupported_figures"] == []
    assert res["claim_audits"][0]["support_strength"] == "strong"
    assert res["claim_audits"][1]["unsupported_figures"] == []
    assert "ABSENCE_STATEMENT" in res["claim_audits"][1]["flags"]
    assert res["claim_audits"][2]["unsupported_figures"] == []
    assert res["claim_audits"][2]["misattributed_figures"] == [{"figure": "2024", "found_in": "P2"}]
    assert "MISATTRIBUTED_CITATION" in res["claim_audits"][2]["flags"]

    # Summary introducing a brand-new unsupported figure (9999) should be caught.
    bad_summary_answer = {
        "summary": "Example Corp raised $120B with 9999 employees.",
        "claims": [
            {"text": "Example Corp raised $120B and has 3 co-founders.", "citations": ["P1"]}
        ],
        "gaps": [],
        "confidence": "high",
    }
    res2 = assess_research_run(
        question="Tell me about Example Corp",
        answer=bad_summary_answer,
        registry=reg,
    )
    assert res2["coverage"]["summary_unsupported_figures"] == ["9999"]
    assert res2["recommended_status"] == "COMPLETED_WITH_GAPS"


async def test_scheduler_timeout_enqueues_outbox_notification(
    db_pool: DatabasePool,
    test_settings: Settings,
) -> None:
    """Timed-out runs must still enqueue a FAILED notification_outbox row atomically."""
    run_id = new_id("run")
    cb = "http://127.0.0.1:8000/_webhook-receiver"
    async with db_pool.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO research_runs (run_id, request_id, request_hash, question, callback_url)
            VALUES ($1, 'timeout-outbox-1', $2, 'Slow query', $3);
            """,
            run_id,
            canonical_request_hash(question="Slow query", callback_url=cb),
            cb,
        )

    fast_timeout = test_settings.model_copy(update={"RUN_TIMEOUT_SEC": 0.15})
    notified = False

    def _on_final() -> None:
        nonlocal notified
        notified = True

    async def _slow_exec(_rid: str) -> None:
        await asyncio.sleep(2.0)

    event_store = EventStore(db_pool, EventHub())
    scheduler = ExecutionSlotScheduler(
        settings=fast_timeout,
        db=db_pool,
        event_store=event_store,
        run_executor=_slow_exec,
        on_run_finalized=_on_final,
    )
    await scheduler.start()
    try:
        for _ in range(40):
            async with db_pool.pool.acquire() as conn:
                status = await conn.fetchval(
                    "SELECT status FROM research_runs WHERE run_id = $1;",
                    run_id,
                )
            if status == "FAILED":
                break
            await asyncio.sleep(0.05)
    finally:
        await scheduler.stop()

    assert notified is True
    async with db_pool.pool.acquire() as conn:
        outbox = await conn.fetchrow(
            "SELECT status, idempotency_key FROM notification_outbox WHERE run_id = $1;",
            run_id,
        )
    assert outbox is not None
    assert outbox["status"] == "PENDING"
    assert outbox["idempotency_key"] == f"run_{run_id}"


async def test_session_history_includes_recent_failed_turn(
    db_pool: DatabasePool,
    test_settings: Settings,
) -> None:
    """After a FAILED run, a follow-up 'try again.' should still see the prior question."""
    session_id = new_id("sess")
    failed_id = new_id("run")
    retry_id = new_id("run")
    cb = "http://127.0.0.1:8000/_webhook-receiver"
    async with db_pool.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO research_runs (
                run_id, request_id, request_hash, session_id, question, status, callback_url
            )
            VALUES ($1, 'fail-turn-1', $2, $3, 'what is birla ai', 'FAILED', $4);
            """,
            failed_id,
            canonical_request_hash(question="what is birla ai", callback_url=cb),
            session_id,
            cb,
        )

    event_store = EventStore(db_pool, EventHub())

    class _DummyWeb:
        async def web_search(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"results": []}

        async def fetch_webpage(self, url: str) -> dict[str, Any]:
            return {"status_code": 404, "text": ""}

    class _DummyLLM:
        async def complete(self, **kwargs: Any) -> Any:
            raise NotImplementedError

    orch = ResearchOrchestrator(
        settings=test_settings,
        db=db_pool,
        event_store=event_store,
        llm_client=_DummyLLM(),
        web_client=_DummyWeb(),
        ingestor=ArticleIngestor(db_pool, event_store, _DummyWeb()),
        retriever=PassageRetriever(db_pool),
    )
    hist = await orch._load_session_history(session_id=session_id, current_run_id=retry_id)
    assert len(hist) == 2
    assert hist[0] == {"role": "user", "content": "what is birla ai"}
    assert "Prior research attempt failed" in hist[1]["content"]
