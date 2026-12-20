from __future__ import annotations

import json
from typing import Any

from app.assessment import ProcessHealthStats, assess_research_run
from app.core.config import Settings
from app.core.utils import canonical_request_hash, new_id
from app.db.events import EventHub, EventStore
from app.db.pool import DatabasePool
from app.engine.llm import LLMResponse, ToolCall
from app.engine.orchestrator import ResearchOrchestrator
from app.knowledge.ingestor import ArticleIngestor
from app.knowledge.retriever import PassageRetriever, RunPassageRegistry


def _make_registry() -> RunPassageRegistry:
    reg = RunPassageRegistry()
    reg.register(
        passage_id="pas_google",
        article_id="art_google",
        canonical_url="https://en.wikipedia.org/wiki/Google",
        title="Google",
        is_wikipedia=True,
        section_title="Founding",
        content=(
            "Google was founded in September 1998 by Larry Page and Sergey Brin "
            "while they were PhD students at Stanford University. Search market share "
            "exceeded 50 percent within a few years."
        ),
        score=0.95,
    )
    reg.register(
        passage_id="pas_web",
        article_id="art_stanford",
        canonical_url="https://cs.stanford.edu/google-history",
        title="Stanford CS History",
        is_wikipedia=False,
        section_title="Origins",
        content="Larry Page and Sergey Brin developed the PageRank algorithm at Stanford in 1998.",
        score=0.82,
    )
    return reg


def test_assessment_clean_multi_source_answer() -> None:
    reg = _make_registry()
    answer = {
        "summary": "Google was founded in 1998 by Larry Page and Sergey Brin at Stanford.",
        "claims": [
            {
                "text": (
                    "Google was founded in 1998 by Larry Page and Sergey Brin at Stanford "
                    "and reached over 50% share."
                ),
                "citations": ["P1", "P2"],
            }
        ],
        "gaps": [],
        "confidence": "high",
    }
    res = assess_research_run(
        question="Who founded Google and when?",
        answer=answer,
        registry=reg,
        stats=ProcessHealthStats(turns_used=3, searches_used=1, fetches_used=2),
    )

    assert res["recommended_status"] == "COMPLETED"
    assert res["confidence"]["system_computed"] == "high"
    assert res["confidence"]["overconfidence_warning"] is False
    assert res["claim_audits"][0]["support_strength"] == "strong"
    assert res["claim_audits"][0]["unsupported_figures"] == []
    assert res["claim_audits"][0]["distinct_sources"] == 2
    assert "SINGLE_SOURCE_CLAIM" not in res["claim_audits"][0]["flags"]
    assert res["source_diversity"]["wikipedia_articles"] == 1
    assert res["source_diversity"]["web_articles"] == 1
    assert res["source_diversity"]["wikipedia_share"] == 0.5


def test_assessment_flags_hallucinated_figures_and_overconfidence() -> None:
    reg = _make_registry()
    answer = {
        "summary": "Google was founded in 1995 with 500 employees.",
        "claims": [
            {
                "text": "Google was founded in 1995 with 500 employees by Larry Page.",
                "citations": ["P1"],
            }
        ],
        "gaps": [],
        "confidence": "high",
    }
    res = assess_research_run(
        question="When was Google founded?",
        answer=answer,
        registry=reg,
        stats=ProcessHealthStats(turns_used=3, searches_used=1, fetches_used=1),
    )

    assert res["recommended_status"] == "COMPLETED_WITH_GAPS"
    audit = res["claim_audits"][0]
    assert audit["unsupported_figures"] == ["1995", "500"]
    assert "UNSUPPORTED_FIGURE" in audit["flags"]
    assert "SINGLE_SOURCE_CLAIM" in audit["flags"]
    assert audit["support_strength"] == "weak"
    assert res["confidence"]["llm_reported"] == "high"
    assert res["confidence"]["system_computed"] in {"medium", "low"}
    assert res["confidence"]["overconfidence_warning"] is True
    assert any("numeric/date" in g for g in res["coverage"]["system_gaps"])


def test_assessment_detects_uncovered_question_terms_but_allows_pronoun_followups() -> None:
    reg = _make_registry()
    partial_answer = {
        "summary": "Google was founded in 1998 by Larry Page and Sergey Brin.",
        "claims": [
            {
                "text": "Google was founded in 1998 by Larry Page and Sergey Brin.",
                "citations": ["P1"],
            }
        ],
        "gaps": [],
        "confidence": "high",
    }

    # Unanswered sub-topics in multi-part question -> system_gaps populated.
    multi_part = assess_research_run(
        question="Who founded Google and what was its 2004 IPO valuation and stock ticker?",
        answer=partial_answer,
        registry=reg,
    )
    assert multi_part["recommended_status"] == "COMPLETED_WITH_GAPS"
    assert len(multi_part["coverage"]["uncovered_question_terms"]) >= 2
    assert any(
        "Question terms not clearly covered" in g for g in multi_part["coverage"]["system_gaps"]
    )

    # Pure pronoun follow-up ("can you give me their exact names") -> no false coverage gap.
    followup = assess_research_run(
        question="can you give me their exact names",
        answer=partial_answer,
        registry=reg,
    )
    assert followup["coverage"]["uncovered_question_terms"] == []
    assert followup["recommended_status"] == "COMPLETED"


def test_assessment_reflects_dropped_claims_and_failed_fetches() -> None:
    reg = _make_registry()
    answer = {
        "summary": "Google was founded by Larry Page and Sergey Brin.",
        "claims": [
            {"text": "Google was founded by Larry Page and Sergey Brin.", "citations": ["P1"]}
        ],
        "gaps": ["One source timed out."],
        "confidence": "high",
    }
    res = assess_research_run(
        question="Who founded Google?",
        answer=answer,
        registry=reg,
        dropped_claims=[{"text": "Unverified revenue claim", "reason": "unknown_handles"}],
        stats=ProcessHealthStats(
            turns_used=6,
            searches_used=2,
            fetches_used=1,
            fetch_failures=2,
            policy_rejections=1,
            citation_repair_used=True,
        ),
    )

    assert res["recommended_status"] == "COMPLETED_WITH_GAPS"
    assert res["confidence"]["overconfidence_warning"] is True
    assert res["process_health"]["fetch_failures"] == 2
    assert res["process_health"]["policy_rejections"] == 1
    assert res["process_health"]["dropped_claim_count"] == 1
    assert len(res["coverage"]["system_gaps"]) >= 3


async def test_orchestrator_persists_assessment_json_and_emits_event(
    db_pool: DatabasePool,
    test_settings: Settings,
) -> None:
    run_id = new_id("run")
    cb = "http://127.0.0.1:8000/_webhook-receiver"
    question = "Who founded Google?"
    async with db_pool.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO research_runs (run_id, request_id, request_hash, question, callback_url)
            VALUES ($1, 'assess-int-1', $2, $3, $4);
            """,
            run_id,
            canonical_request_hash(question=question, callback_url=cb),
            question,
            cb,
        )

    class _StubWeb:
        async def web_search(
            self,
            query: str,
            *,
            include_domains: list[str] | None = None,
            max_results: int = 5,
        ) -> dict[str, Any]:
            return {
                "query": query,
                "source": "tavily",
                "results": [
                    {
                        "title": "Google",
                        "url": "https://en.wikipedia.org/wiki/Google",
                        "snippet": "Google was founded in 1998.",
                    }
                ],
            }

        async def fetch_webpage(self, url: str) -> dict[str, Any]:
            return {
                "requested_url": url,
                "final_url": "https://en.wikipedia.org/wiki/Google",
                "status_code": 200,
                "title": "Google",
                "sections": [
                    {
                        "heading": "Founding",
                        "text": "Google was founded in 1998 by Larry Page and Sergey Brin.",
                    }
                ],
                "text": "Google was founded in 1998 by Larry Page and Sergey Brin.",
            }

    def _tc(cid: str, name: str, args: dict[str, Any]) -> LLMResponse:
        raw = json.dumps(args)
        return LLMResponse(
            content="",
            tool_calls=[ToolCall(call_id=cid, name=name, arguments=args, raw_arguments=raw)],
            raw_assistant_message={
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": cid, "type": "function", "function": {"name": name, "arguments": raw}}
                ],
            },
            model="test-model",
        )

    script = [
        _tc("c1", "ingest_article", {"url": "https://en.wikipedia.org/wiki/Google"}),
        _tc("c2", "retrieve_passages", {"query": "Google founded Larry Page Sergey Brin"}),
        # Hallucinate wrong year (1992 instead of 1998) while claiming high confidence!
        _tc(
            "c3",
            "submit_final_answer",
            {
                "summary": "Google was founded in 1992 by Larry Page and Sergey Brin.",
                "claims": [
                    {
                        "text": "Google was founded in 1992 by Larry Page and Sergey Brin.",
                        "citations": ["P1"],
                    }
                ],
                "gaps": [],
                "confidence": "high",
            },
        ),
    ]

    class _LLM:
        async def complete(
            self,
            *,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]],
            tool_choice: str | dict[str, Any] = "auto",
        ) -> LLMResponse:
            return script.pop(0)

    event_store = EventStore(db_pool, EventHub())
    web = _StubWeb()
    orch = ResearchOrchestrator(
        settings=test_settings,
        db=db_pool,
        event_store=event_store,
        llm_client=_LLM(),
        web_client=web,
        ingestor=ArticleIngestor(
            db_pool, event_store, web, resolve_host=lambda _h: ["198.35.26.96"]
        ),
        retriever=PassageRetriever(db_pool),
    )

    outcome = await orch.execute_run(run_id)
    assert outcome.status == "COMPLETED_WITH_GAPS"
    assert outcome.assessment is not None
    assert outcome.assessment["confidence"]["overconfidence_warning"] is True
    assert outcome.assessment["claim_audits"][0]["unsupported_figures"] == ["1992"]

    async with db_pool.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT status, assessment_json FROM research_runs WHERE run_id = $1;",
            run_id,
        )
    assert row is not None
    assert row["status"] == "COMPLETED_WITH_GAPS"
    persisted = (
        json.loads(row["assessment_json"])
        if isinstance(row["assessment_json"], str)
        else row["assessment_json"]
    )
    assert persisted["confidence"]["overconfidence_warning"] is True

    events = await event_store.list_since(run_id, 0)
    assert any(e.event_type == "ASSESSMENT_COMPUTED" for e in events)
