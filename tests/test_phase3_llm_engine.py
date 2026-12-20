from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from app.core.config import Settings
from app.core.utils import canonical_request_hash, new_id
from app.db.events import EventHub, EventStore
from app.db.pool import DatabasePool
from app.engine.budget import AtomicBudgetGuard
from app.engine.llm import LLMResponse, OpenAICompatLLMClient, ToolCall
from app.engine.orchestrator import ResearchOrchestrator
from app.engine.verifier import CitationVerifier
from app.knowledge.ingestor import ArticleIngestor
from app.knowledge.retriever import PassageRetriever, RunPassageRegistry


async def _seed_run(
    db: DatabasePool,
    request_id: str,
    question: str,
    *,
    session_id: str | None = None,
) -> str:
    run_id = new_id("run")
    cb = "http://127.0.0.1:8000/_webhook-receiver"
    req_hash = canonical_request_hash(question=question, callback_url=cb, session_id=session_id)
    async with db.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO research_runs (
                run_id, request_id, request_hash, session_id, question, callback_url
            )
            VALUES ($1, $2, $3, $4, $5, $6);
            """,
            run_id,
            request_id,
            req_hash,
            session_id,
            question,
            cb,
        )
    return run_id


# ---------------------------------------------------------------------------
# 1. OpenAICompatLLMClient: Tool Parsing, 429 Retry & Fallback Tests
# ---------------------------------------------------------------------------


async def test_llm_client_tool_parsing_429_retry_and_fallback() -> None:
    attempts = {"primary": 0, "fallback": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "primary.example/v1" in url:
            attempts["primary"] += 1
            if attempts["primary"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0.01"}, text="Rate limited")
            return httpx.Response(503, text="Upstream outage")
        if "fallback.example/v1" in url:
            attempts["fallback"] += 1
            return httpx.Response(
                200,
                json={
                    "model": "fallback-model",
                    "usage": {"prompt_tokens": 120, "completion_tokens": 35},
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "web_search",
                                            "arguments": '{"query": "Google founders"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAICompatLLMClient(
            base_url="https://primary.example/v1",
            api_key="key-1",
            model="primary-model",
            fallback_base_url="https://fallback.example/v1",
            fallback_api_key="key-2",
            fallback_model="fallback-model",
            rpm_limit=0,
            max_retries=1,
            http_client=http,
        )
        resp = await client.complete(
            messages=[{"role": "user", "content": "Who founded Google?"}],
            tools=[],
        )

    assert attempts["primary"] == 2
    assert attempts["fallback"] == 1
    assert resp.used_fallback is True
    assert resp.model == "fallback-model"
    assert resp.tokens_in == 120
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].name == "web_search"
    assert resp.tool_calls[0].arguments == {"query": "Google founders"}
    assert resp.raw_assistant_message["role"] == "assistant"
    assert len(resp.raw_assistant_message["tool_calls"]) == 1


async def test_llm_client_recovers_from_groq_tool_use_failed() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "tool_use_failed",
                        "message": "attempted to call tool 'commentary' which was not in tools",
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "openai/gpt-oss-120b",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_ok",
                                    "type": "function",
                                    "function": {
                                        "name": "submit_final_answer",
                                        "arguments": json.dumps(
                                            {
                                                "summary": "OK",
                                                "claims": [],
                                                "gaps": [],
                                                "confidence": "high",
                                            }
                                        ),
                                    },
                                }
                            ],
                        }
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAICompatLLMClient(
            base_url="https://api.groq.com/openai/v1",
            api_key="gsk-test",
            model="openai/gpt-oss-120b",
            rpm_limit=0,
            max_retries=2,
            http_client=http,
        )
        resp = await client.complete(
            messages=[{"role": "user", "content": "Test"}],
            tools=[{"type": "function", "function": {"name": "submit_final_answer"}}],
        )

    assert calls == 2
    assert resp.tool_calls[0].name == "submit_final_answer"


# ---------------------------------------------------------------------------
# 2. AtomicBudgetGuard: Race-Free Bounds & Failed Fetch Refund Tests
# ---------------------------------------------------------------------------


async def test_atomic_budget_guard_bounds_and_failed_fetch_refund(db_pool: DatabasePool) -> None:
    run_id = await _seed_run(db_pool, "budget-req-1", "Test budgets")
    guard = AtomicBudgetGuard(db_pool, run_id, refund_failed_fetches=True)

    # 10 concurrent search reservations yield strictly 3 ordinals (1, 2, 3).
    search_results = await asyncio.gather(*(guard.reserve_search() for _ in range(10)))
    ordinals = sorted(r for r in search_results if r is not None)
    assert ordinals == [1, 2, 3]

    # Failed fetch refunds fetches_used and never touches searches_used.
    assert await guard.reserve_fetch() is True
    await guard.refund_fetch_on_failure()
    snap = await guard.get_snapshot()
    assert snap.searches_used == 3
    assert snap.fetches_used == 0
    assert snap.fetch_failures == 1

    # Circuit breaker stops further fetches after 3 failures.
    for _ in range(2):
        assert await guard.reserve_fetch() is True
        await guard.refund_fetch_on_failure()

    snap_capped = await guard.get_snapshot()
    assert snap_capped.fetch_failures == 3
    assert snap_capped.fetches_remaining == 0
    assert await guard.reserve_fetch() is False


# ---------------------------------------------------------------------------
# 3. CitationVerifier: Validation, Repair Feedback & Graceful Degradation
# ---------------------------------------------------------------------------


def test_citation_verifier_hydration_and_degrade() -> None:
    registry = RunPassageRegistry()
    registry.register(
        passage_id="pas_1",
        article_id="art_1",
        canonical_url="https://en.wikipedia.org/wiki/Google",
        title="Google",
        is_wikipedia=True,
        section_title="History",
        content="Google was founded by Larry Page and Sergey Brin in September 1998.",
        score=0.9,
    )
    verifier = CitationVerifier()

    # Invalid handle fails first check with actionable repair feedback.
    bad_payload = {
        "summary": "Google was founded by Larry Page and Sergey Brin.",
        "claims": [
            {"text": "Google was founded in 1998.", "citations": ["P1"]},
            {"text": "Fabricated claim.", "citations": ["P99"]},
        ],
        "gaps": [],
        "confidence": "high",
    }
    v1 = verifier.verify_and_hydrate(bad_payload, registry, allow_degrade=False)
    assert v1.ok is False
    assert "P99" in (v1.repair_feedback or "")
    assert "P1" in (v1.repair_feedback or "")

    # In degrade mode (post-repair), P99 claim is dropped to gaps while P1 survives & hydrates.
    v2 = verifier.verify_and_hydrate(bad_payload, registry, allow_degrade=True)
    assert v2.ok is True
    assert v2.hydrated_answer is not None
    assert len(v2.hydrated_answer["claims"]) == 1
    assert len(v2.dropped_claims) == 1
    assert any("Fabricated claim" in g for g in v2.hydrated_answer["gaps"])
    assert v2.hydrated_answer["citations"][0]["canonical_url"] == (
        "https://en.wikipedia.org/wiki/Google"
    )


# ---------------------------------------------------------------------------
# 4. Orchestrator End-to-End: Citation Repair + Continuous 2-Turn Chat Session
# ---------------------------------------------------------------------------


class _StubWebClient:
    def __init__(self) -> None:
        self.search_calls: list[str] = []
        self.fetch_calls: list[str] = []

    async def web_search(
        self,
        query: str,
        *,
        include_domains: list[str] | None = None,
        max_results: int = 5,
    ) -> dict[str, Any]:
        self.search_calls.append(query)
        return {
            "query": query,
            "source": "tavily",
            "results": [
                {
                    "title": "Google",
                    "url": "https://en.wikipedia.org/wiki/Google",
                    "snippet": "Google was founded by Larry Page and Sergey Brin.",
                },
                {
                    "title": "Portal:Google",
                    "url": "https://en.wikipedia.org/wiki/Portal:Google",
                    "snippet": "Should be filtered out before LLM sees it.",
                },
            ],
        }

    async def fetch_webpage(self, url: str) -> dict[str, Any]:
        self.fetch_calls.append(url)
        return {
            "requested_url": url,
            "final_url": "https://en.wikipedia.org/wiki/Google",
            "status_code": 200,
            "title": "Google",
            "sections": [
                {
                    "heading": "History",
                    "text": (
                        "Google was founded on September 4, 1998, by American computer "
                        "scientists Lawrence Edward Page (Larry Page) and Sergey Mikhaylovich "
                        "Brin (Sergey Brin) while they were PhD students at Stanford University."
                    ),
                }
            ],
            "text": (
                "Google was founded on September 4, 1998, by Lawrence Edward Page "
                "(Larry Page) and Sergey Mikhaylovich Brin (Sergey Brin)."
            ),
        }


class _ScriptedLLM:
    def __init__(self, script: list[LLMResponse]) -> None:
        self._script = list(script)
        self.seen_messages: list[list[dict[str, Any]]] = []
        self.seen_tool_names: list[list[str]] = []

    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str | dict[str, Any] = "auto",
    ) -> LLMResponse:
        self.seen_messages.append(messages)
        self.seen_tool_names.append([t["function"]["name"] for t in tools])
        return self._script.pop(0)


def _mk_tool_resp(call_id: str, name: str, args: dict[str, Any]) -> LLMResponse:
    raw_args = json.dumps(args)
    return LLMResponse(
        content="",
        tool_calls=[ToolCall(call_id=call_id, name=name, arguments=args, raw_arguments=raw_args)],
        raw_assistant_message={
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": raw_args},
                }
            ],
        },
        model="scripted-test-model",
        latency_ms=10,
    )


async def test_continuous_two_turn_chat_session_and_citation_repair(
    db_pool: DatabasePool,
    test_settings: Settings,
) -> None:
    session_id = "sess_google_founders"
    run1_id = await _seed_run(
        db_pool,
        "chat-turn-1",
        "who are the founders of google",
        session_id=session_id,
    )

    event_store = EventStore(db_pool, EventHub())
    web = _StubWebClient()
    ingestor = ArticleIngestor(db_pool, event_store, web, resolve_host=lambda _h: ["198.35.26.96"])
    retriever = PassageRetriever(db_pool)

    # Turn 1 script: search -> ingest -> retrieve -> bad citation P99 -> repair P1!
    llm_turn1 = _ScriptedLLM(
        [
            _mk_tool_resp(
                "c1", "web_search", {"query": "founders of Google", "scope": "wikipedia"}
            ),
            _mk_tool_resp("c2", "ingest_article", {"url": "https://en.wikipedia.org/wiki/Google"}),
            _mk_tool_resp("c3", "retrieve_passages", {"query": "Google founded Larry Sergey"}),
            _mk_tool_resp(
                "c4",
                "submit_final_answer",
                {
                    "summary": "Google was founded by Larry Page and Sergey Brin.",
                    "claims": [
                        {
                            "text": "Google was founded by Larry Page and Sergey Brin.",
                            "citations": ["P99"],
                        }
                    ],
                    "gaps": [],
                    "confidence": "high",
                },
            ),
            _mk_tool_resp(
                "c5",
                "submit_final_answer",
                {
                    "summary": "Google was founded by Larry Page and Sergey Brin.",
                    "claims": [
                        {
                            "text": "Google was founded by Larry Page and Sergey Brin.",
                            "citations": ["P1"],
                        }
                    ],
                    "gaps": [],
                    "confidence": "high",
                },
            ),
        ]
    )

    orch1 = ResearchOrchestrator(
        settings=test_settings,
        db=db_pool,
        event_store=event_store,
        llm_client=llm_turn1,
        web_client=web,
        ingestor=ingestor,
        retriever=retriever,
    )
    outcome1 = await orch1.execute_run(run1_id)
    assert outcome1.status == "COMPLETED"
    assert outcome1.repair_used is True
    assert outcome1.answer is not None
    assert "Larry Page" in outcome1.answer["summary"]
    assert outcome1.answer["citations"][0]["canonical_url"] == (
        "https://en.wikipedia.org/wiki/Google"
    )
    # Portal:Google search result was filtered before reaching the LLM.
    search_tool_msg = next(m for m in llm_turn1.seen_messages[1] if m.get("role") == "tool")
    assert "Portal:Google" not in search_tool_msg["content"]

    # Turn 2 in the SAME session: follow-up with pronoun "their" -> zero external searches/fetches!
    run2_id = await _seed_run(
        db_pool,
        "chat-turn-2",
        "can you give me their exact names",
        session_id=session_id,
    )
    llm_turn2 = _ScriptedLLM(
        [
            _mk_tool_resp(
                "c2_1",
                "retrieve_passages",
                {"query": "Lawrence Edward Page Sergey Mikhaylovich Brin Google"},
            ),
            _mk_tool_resp(
                "c2_2",
                "submit_final_answer",
                {
                    "summary": (
                        "The founders' full names are Lawrence Edward Page (Larry Page) "
                        "and Sergey Mikhaylovich Brin (Sergey Brin)."
                    ),
                    "claims": [
                        {
                            "text": (
                                "Google was founded by Lawrence Edward Page (Larry Page) and "
                                "Sergey Mikhaylovich Brin (Sergey Brin)."
                            ),
                            "citations": ["P1"],
                        }
                    ],
                    "gaps": [],
                    "confidence": "high",
                },
            ),
        ]
    )
    orch2 = ResearchOrchestrator(
        settings=test_settings,
        db=db_pool,
        event_store=event_store,
        llm_client=llm_turn2,
        web_client=web,
        ingestor=ingestor,
        retriever=retriever,
    )
    outcome2 = await orch2.execute_run(run2_id)
    assert outcome2.status == "COMPLETED"
    assert outcome2.answer is not None
    assert "Lawrence Edward Page" in outcome2.answer["summary"]
    assert "Sergey Mikhaylovich Brin" in outcome2.answer["summary"]
    # Verify Turn 2 received Turn 1's conversation history in messages!
    turn2_roles = [m["role"] for m in llm_turn2.seen_messages[0]]
    assert turn2_roles == ["system", "user", "assistant", "user"]
    assert "founders of google" in llm_turn2.seen_messages[0][1]["content"].lower()
    assert "Larry Page" in llm_turn2.seen_messages[0][2]["content"]
    # Zero additional web searches or fetches needed on Turn 2!
    assert len(web.search_calls) == 1
    assert len(web.fetch_calls) == 1
    # Runtime state on Turn 2 lists the persisted KB article title ("Google").
    assert "KB ready articles: 1 (Google)" in llm_turn2.seen_messages[0][0]["content"]


async def test_duplicate_search_dedup_and_ingest_lead_passage(
    db_pool: DatabasePool,
    test_settings: Settings,
) -> None:
    run_id = await _seed_run(db_pool, "dedup-lead-1", "Who founded Google?")
    event_store = EventStore(db_pool, EventHub())
    web = _StubWebClient()
    ingestor = ArticleIngestor(db_pool, event_store, web, resolve_host=lambda _h: ["198.35.26.96"])
    retriever = PassageRetriever(db_pool)

    # Duplicate web_search -> 0 extra budget; ingest_article -> returns P1 lead_passage directly!
    llm = _ScriptedLLM(
        [
            _mk_tool_resp("s1", "web_search", {"query": "Google founders", "scope": "wikipedia"}),
            _mk_tool_resp(
                "s2", "web_search", {"query": "  google   FOUNDERS ", "scope": "wikipedia"}
            ),
            _mk_tool_resp("i1", "ingest_article", {"url": "https://en.wikipedia.org/wiki/Google"}),
            # Submit directly citing P1 from ingest_article's lead_passage (no retrieve_passages)!
            _mk_tool_resp(
                "f1",
                "submit_final_answer",
                {
                    "summary": "Google was founded in 1998 by Larry Page and Sergey Brin.",
                    "claims": [
                        {
                            "text": (
                                "Google was founded on September 4, 1998, by Lawrence Edward "
                                "Page (Larry Page) and Sergey Mikhaylovich Brin (Sergey Brin)."
                            ),
                            "citations": ["P1"],
                        }
                    ],
                    "gaps": [],
                    "confidence": "high",
                },
            ),
        ]
    )

    orch = ResearchOrchestrator(
        settings=test_settings,
        db=db_pool,
        event_store=event_store,
        llm_client=llm,
        web_client=web,
        ingestor=ingestor,
        retriever=retriever,
    )
    outcome = await orch.execute_run(run_id)
    assert outcome.status == "COMPLETED"
    assert len(web.search_calls) == 1
    assert len(web.fetch_calls) == 1
    # Verify only 1 search was charged in DB despite 2 identical web_search calls.
    async with db_pool.pool.acquire() as conn:
        searches_used = await conn.fetchval(
            "SELECT searches_used FROM research_runs WHERE run_id = $1;", run_id
        )
    assert searches_used == 1
