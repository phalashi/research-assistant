from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from app.core.utils import new_id, normalize_whitespace
from app.db.events import EventStore
from app.db.pool import DatabasePool
from app.engine.budget import AtomicBudgetGuard
from app.engine.llm import ToolCall
from app.knowledge.ingestor import (
    ArticleIngestor,
    URLPolicyError,
    canonicalize_and_validate_url,
)
from app.knowledge.retriever import PassageRetriever, RunPassageRegistry
from app.mcp_client import WebToolClient

TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "web_search": {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search the web for relevant articles. Prefer scope='wikipedia' first; "
                "use scope='web' only for gaps not covered by English Wikipedia."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Focused search query."},
                    "scope": {
                        "type": "string",
                        "enum": ["wikipedia", "web"],
                        "description": "Use 'wikipedia' first; 'web' for open-web fallback.",
                    },
                    "rationale": {
                        "type": "string",
                        "description": "Brief reason why this search is needed.",
                    },
                },
                "required": ["query"],
            },
        },
    },
    "ingest_article": {
        "type": "function",
        "function": {
            "name": "ingest_article",
            "description": (
                "Fetch an article URL, extract clean text, and save searchable passages into the "
                "shared PostgreSQL knowledge base. Cached articles are free."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Canonical article URL to ingest.",
                    },
                    "rationale": {
                        "type": "string",
                        "description": "Brief reason for ingesting this article.",
                    },
                },
                "required": ["url"],
            },
        },
    },
    "retrieve_passages": {
        "type": "function",
        "function": {
            "name": "retrieve_passages",
            "description": (
                "Search the shared PostgreSQL article collection using full-text search and "
                "return fenced passages with citable handles (P1, P2, ...). Always free."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Explicit keywords or entity names to retrieve.",
                    },
                    "top_k": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 8,
                        "description": "Number of passages to return (default 6).",
                    },
                    "rationale": {
                        "type": "string",
                        "description": "Brief reason for this retrieval query.",
                    },
                },
                "required": ["query"],
            },
        },
    },
    "submit_final_answer": {
        "type": "function",
        "function": {
            "name": "submit_final_answer",
            "description": (
                "Submit the final evidence-grounded answer. Every claim MUST cite at least one "
                "valid P# handle returned by retrieve_passages during this run."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": "Concise direct answer grounded strictly in evidence.",
                    },
                    "claims": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string"},
                                "citations": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "minItems": 1,
                                },
                            },
                            "required": ["text", "citations"],
                        },
                    },
                    "gaps": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Missing evidence, unanswered parts, or failed URLs.",
                    },
                    "confidence": {
                        "type": "string",
                        "enum": ["high", "medium", "low"],
                    },
                },
                "required": ["summary", "claims", "gaps", "confidence"],
            },
        },
    },
}


def schemas_for(tool_names: list[str]) -> list[dict[str, Any]]:
    """Build OpenAI tool schema list for the currently permitted tool names."""
    return [TOOL_SCHEMAS[name] for name in tool_names if name in TOOL_SCHEMAS]


@dataclass(frozen=True, slots=True)
class ToolExecutionOutput:
    call_id: str
    name: str
    output: dict[str, Any]


class ParallelToolExecutor:
    """Executes up to 3 tool calls concurrently with Semaphore(3) and policy filtering."""

    def __init__(
        self,
        *,
        run_id: str,
        db: DatabasePool,
        event_store: EventStore,
        web_client: WebToolClient,
        ingestor: ArticleIngestor,
        retriever: PassageRetriever,
        budget_guard: AtomicBudgetGuard,
        passage_registry: RunPassageRegistry,
        max_concurrency: int = 3,
    ) -> None:
        self._run_id = run_id
        self._db = db
        self._event_store = event_store
        self._web_client = web_client
        self._ingestor = ingestor
        self._retriever = retriever
        self._budget_guard = budget_guard
        self._registry = passage_registry
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._emitted_handles: set[str] = set()
        self._search_cache: dict[tuple[str, str], dict[str, Any]] = {}

    async def execute_batch(
        self,
        calls: list[ToolCall],
        *,
        turn_number: int,
    ) -> list[ToolExecutionOutput]:
        tasks = [self._execute_one(tc, turn_number=turn_number) for tc in calls]
        return list(await asyncio.gather(*tasks))

    async def _execute_one(
        self,
        tc: ToolCall,
        *,
        turn_number: int,
    ) -> ToolExecutionOutput:
        async with self._semaphore:
            if "_parse_error" in tc.arguments:
                return ToolExecutionOutput(
                    call_id=tc.call_id,
                    name=tc.name,
                    output={"ok": False, "error": tc.arguments["_parse_error"]},
                )

            if tc.name == "web_search":
                out = await self._run_web_search(tc.arguments, turn_number=turn_number)
            elif tc.name == "ingest_article":
                out = await self._run_ingest_article(tc.arguments)
            elif tc.name == "retrieve_passages":
                out = await self._run_retrieve_passages(tc.arguments)
            else:
                out = {"ok": False, "error": f"Unknown or unavailable tool: {tc.name}"}

            return ToolExecutionOutput(call_id=tc.call_id, name=tc.name, output=out)

    async def _run_web_search(
        self,
        args: dict[str, Any],
        *,
        turn_number: int,
    ) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        if not query:
            return {"ok": False, "error": "Search query cannot be empty."}
        scope = str(args.get("scope") or "wikipedia").strip().lower()
        if scope not in {"wikipedia", "web"}:
            scope = "wikipedia"
        rationale = str(args.get("rationale") or "").strip()

        cache_key = (scope, normalize_whitespace(query).lower())
        cached_search = self._search_cache.get(cache_key)
        if cached_search is not None:
            return {**cached_search, "reused_search": True}

        ordinal = await self._budget_guard.reserve_search()
        if ordinal is None:
            return {"ok": False, "error": "Search budget exhausted (max 3 searches per run)."}

        include_domains = ["en.wikipedia.org"] if scope == "wikipedia" else None
        raw = await self._web_client.web_search(
            query,
            include_domains=include_domains,
            max_results=5,
        )

        # Canonicalize & filter disallowed/SSRF/namespace results BEFORE showing to the LLM.
        filtered_results: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for item in raw.get("results", []):
            raw_url = str(item.get("url") or "").strip()
            if not raw_url:
                continue
            try:
                canon = canonicalize_and_validate_url(
                    raw_url, resolve_host=self._ingestor._resolve_host
                )
            except URLPolicyError:
                continue
            if canon.url in seen_urls:
                continue
            seen_urls.add(canon.url)
            filtered_results.append(
                {
                    "title": str(item.get("title") or canon.url),
                    "url": canon.url,
                    "is_wikipedia": canon.is_wikipedia,
                    "snippet": str(item.get("snippet") or "")[:120],
                }
            )
            if len(filtered_results) >= 3:
                break

        status = "OK" if filtered_results else ("ERROR" if raw.get("error") else "EMPTY")
        search_id = new_id("srch")
        async with self._db.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO run_searches (
                    search_id, run_id, search_ordinal, turn_number,
                    query, results_json, result_count, status
                )
                VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8);
                """,
                search_id,
                self._run_id,
                ordinal,
                turn_number,
                query,
                json.dumps(filtered_results),
                len(filtered_results),
                status,
            )

        await self._event_store.append(
            self._run_id,
            "SEARCH_EXECUTED",
            {
                "search_id": search_id,
                "search_ordinal": ordinal,
                "turn_number": turn_number,
                "scope": scope,
                "query": query,
                "rationale": rationale,
                "result_count": len(filtered_results),
                "source": raw.get("source", "unknown"),
                "status": status,
            },
        )
        result_payload = {
            "ok": True,
            "search_ordinal": ordinal,
            "scope": scope,
            "query": query,
            "results": filtered_results,
            "error": raw.get("error") if not filtered_results else None,
        }
        self._search_cache[cache_key] = result_payload
        return result_payload

    async def _run_ingest_article(self, args: dict[str, Any]) -> dict[str, Any]:
        url = str(args.get("url") or "").strip()
        if not url:
            return {"ok": False, "error": "URL cannot be empty."}
        try:
            res = await self._ingestor.ingest(
                run_id=self._run_id,
                requested_url=url,
                reserve_fetch=self._budget_guard.reserve_fetch,
                on_fetch_failure=self._budget_guard.refund_fetch_on_failure,
            )
        except URLPolicyError as exc:
            return {
                "ok": False,
                "policy_rejected": True,
                "code": exc.code,
                "error": exc.message,
            }

        payload: dict[str, Any] = {
            "ok": res.ok,
            "article_id": res.article_id,
            "canonical_url": res.canonical_url,
            "title": res.title,
            "is_wikipedia": res.is_wikipedia,
            "resolution_mode": res.resolution_mode,
            "budget_charged": res.budget_charged,
            "passage_count": res.passage_count,
            "error": res.error,
        }
        if res.ok and res.article_id:
            lead = await self._retriever.get_lead_passage(
                article_id=res.article_id,
                registry=self._registry,
            )
            if lead is not None:
                if lead.handle in self._emitted_handles:
                    payload["lead_passage"] = {
                        "handle": lead.handle,
                        "section_title": lead.section_title,
                        "note": f"Already provided earlier as {lead.handle}.",
                    }
                else:
                    self._emitted_handles.add(lead.handle)
                    payload["lead_passage"] = {
                        "handle": lead.handle,
                        "section_title": lead.section_title,
                        "content": lead.fenced_text,
                    }
        return payload

    async def _run_retrieve_passages(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        if not query:
            return {"ok": False, "error": "Retrieval query cannot be empty."}
        top_k = min(int(args.get("top_k") or 3), 3)
        rationale = str(args.get("rationale") or "").strip()

        passages = await self._retriever.retrieve(
            query=query,
            registry=self._registry,
            top_k=top_k,
        )
        await self._event_store.append(
            self._run_id,
            "PASSAGES_RETRIEVED",
            {
                "query": query,
                "rationale": rationale,
                "handles": [p.handle for p in passages],
                "count": len(passages),
            },
        )
        rendered_passages: list[dict[str, Any]] = []
        for p in passages:
            if p.handle in self._emitted_handles:
                rendered_passages.append(
                    {
                        "handle": p.handle,
                        "title": p.title,
                        "section_title": p.section_title,
                        "note": f"Already provided earlier as {p.handle}; you may cite {p.handle}.",
                    }
                )
            else:
                self._emitted_handles.add(p.handle)
                rendered_passages.append(
                    {
                        "handle": p.handle,
                        "title": p.title,
                        "section_title": p.section_title,
                        "is_wikipedia": p.is_wikipedia,
                        "content": p.fenced_text,
                    }
                )
        return {
            "ok": True,
            "query": query,
            "count": len(passages),
            "passages": rendered_passages,
        }
