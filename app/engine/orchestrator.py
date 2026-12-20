from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.assessment import ProcessHealthStats, assess_research_run
from app.core.config import Settings
from app.core.security import sign_hmac_sha256
from app.core.utils import new_id
from app.db.events import EventStore
from app.db.pool import DatabasePool
from app.engine.budget import AtomicBudgetGuard
from app.engine.llm import LLMClient, OpenAICompatLLMClient
from app.engine.tools import ParallelToolExecutor, schemas_for
from app.engine.verifier import CitationVerifier
from app.knowledge.ingestor import ArticleIngestor
from app.knowledge.retriever import PassageRetriever, RunPassageRegistry
from app.mcp_client import WebToolClient
from app.notifications.outbox import build_webhook_payload

DEFAULT_PROMPT_PATH = Path(__file__).resolve().parents[2] / "prompts" / "research_agent.md"


@dataclass(frozen=True, slots=True)
class RunOutcome:
    run_id: str
    status: str  # COMPLETED | COMPLETED_WITH_GAPS | FAILED
    turns_used: int
    answer: dict[str, Any] | None
    assessment: dict[str, Any] | None
    dropped_claims: list[dict[str, Any]]
    repair_used: bool
    error: dict[str, Any] | None = None


class ResearchOrchestrator:
    """Bounded multi-turn research engine supporting continuous chat sessions."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabasePool,
        event_store: EventStore,
        llm_client: LLMClient,
        web_client: WebToolClient,
        ingestor: ArticleIngestor,
        retriever: PassageRetriever,
        verifier: CitationVerifier | None = None,
        prompt_path: Path = DEFAULT_PROMPT_PATH,
        session_history_limit: int = 5,
        on_run_finalized: Callable[[], None] | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._event_store = event_store
        self._llm = llm_client
        self._web_client = web_client
        self._ingestor = ingestor
        self._retriever = retriever
        self._verifier = verifier or CitationVerifier()
        self._prompt_text = prompt_path.read_text(encoding="utf-8")
        self._session_history_limit = session_history_limit
        self._on_run_finalized = on_run_finalized

    @staticmethod
    def _compact_turn_messages(
        *,
        system_content: str,
        body_messages: list[dict[str, Any]],
        max_chars: int = 10000,
    ) -> list[dict[str, Any]]:
        """Keep total prompt size safely below free-tier token caps (e.g. Groq 7k-8k TPM)."""
        msgs = [{"role": "system", "content": system_content}, *body_messages]
        total_chars = sum(len(str(m.get("content") or "")) for m in msgs)
        if total_chars <= max_chars:
            return msgs

        compacted: list[dict[str, Any]] = [msgs[0]]
        # Keep the newest 4 messages untouched; trim verbose older tool payloads.
        cutoff = max(1, len(msgs) - 4)
        for idx, msg in enumerate(msgs[1:], start=1):
            if idx < cutoff and msg.get("role") == "tool":
                raw = str(msg.get("content") or "")
                if len(raw) > 360:
                    compacted.append(
                        {**msg, "content": raw[:340] + "... [compacted older tool output]"}
                    )
                    continue
            compacted.append(msg)
        return compacted

    async def _get_ready_articles_info(self, limit: int = 20) -> tuple[int, list[str]]:
        async with self._db.pool.acquire() as conn:
            total = int(
                await conn.fetchval("SELECT COUNT(*) FROM articles WHERE status = 'READY';") or 0
            )
            rows = await conn.fetch(
                """
                SELECT title
                FROM articles
                WHERE status = 'READY' AND title IS NOT NULL
                ORDER BY updated_at DESC
                LIMIT $1;
                """,
                limit,
            )
        return total, [str(r["title"]) for r in rows]

    async def _load_session_history(
        self,
        *,
        session_id: str | None,
        current_run_id: str,
    ) -> list[dict[str, Any]]:
        """Load recent completed turns from the same chat session for conversational continuity."""
        if not session_id:
            return []

        async with self._db.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT question, status, answer_json
                FROM research_runs
                WHERE session_id = $1
                  AND run_id != $2
                  AND (
                    (status IN ('COMPLETED', 'COMPLETED_WITH_GAPS') AND answer_json IS NOT NULL)
                    OR status = 'FAILED'
                  )
                ORDER BY created_at DESC
                LIMIT $3;
                """,
                session_id,
                current_run_id,
                self._session_history_limit,
            )

        messages: list[dict[str, Any]] = []
        for row in reversed(rows):
            if str(row["status"]) == "FAILED":
                messages.append({"role": "user", "content": str(row["question"])})
                messages.append(
                    {
                        "role": "assistant",
                        "content": (
                            "[Prior research attempt failed before completing. "
                            "If the user asks to retry, answer the prior question above.]"
                        ),
                    }
                )
                continue
            raw_ans = row["answer_json"]
            ans = json.loads(raw_ans) if isinstance(raw_ans, str) else (raw_ans or {})
            summary = str(ans.get("summary") or "").strip()
            sources = [
                f"{c.get('title', '')} ({c.get('canonical_url', '')})"
                for c in ans.get("citations", [])
                if isinstance(c, dict)
            ]
            assistant_text = summary
            if sources:
                assistant_text += "\n[Prior verified sources in KB: " + "; ".join(sources[:5]) + "]"
            messages.append({"role": "user", "content": str(row["question"])})
            messages.append({"role": "assistant", "content": assistant_text})
        return messages

    async def execute_run(self, run_id: str) -> RunOutcome:
        """Execute a single research run from start to persisted answer."""
        async with self._db.pool.acquire() as conn:
            run_row = await conn.fetchrow(
                """
                SELECT run_id, question, session_id
                FROM research_runs
                WHERE run_id = $1;
                """,
                run_id,
            )
            if run_row is None:
                raise RuntimeError(f"Run '{run_id}' not found.")
            await conn.execute(
                """
                UPDATE research_runs
                SET status = 'RUNNING',
                    started_at = COALESCE(started_at, NOW()),
                    updated_at = NOW()
                WHERE run_id = $1;
                """,
                run_id,
            )

        question = str(run_row["question"])
        session_id = str(run_row["session_id"]) if run_row["session_id"] else None

        await self._event_store.append(
            run_id,
            "RUN_STARTED",
            {"question": question, "session_id": session_id},
        )

        budget_guard = AtomicBudgetGuard(
            self._db,
            run_id,
            max_searches=self._settings.MAX_SEARCHES_PER_RUN,
            max_fetches=self._settings.MAX_FETCHES_PER_RUN,
            max_fetch_failures=self._settings.MAX_FETCH_FAILURES_PER_RUN,
            refund_failed_fetches=self._settings.REFUND_FAILED_FETCHES,
        )
        registry = RunPassageRegistry()
        executor = ParallelToolExecutor(
            run_id=run_id,
            db=self._db,
            event_store=self._event_store,
            web_client=self._web_client,
            ingestor=self._ingestor,
            retriever=self._retriever,
            budget_guard=budget_guard,
            passage_registry=registry,
            max_concurrency=3,
        )

        history_msgs = await self._load_session_history(
            session_id=session_id,
            current_run_id=run_id,
        )
        messages: list[dict[str, Any]] = [{"role": "system", "content": self._prompt_text}]
        messages.extend(history_msgs)
        messages.append({"role": "user", "content": question})

        max_turns = self._settings.MAX_TURNS
        repair_used = False
        turns_used = 0
        previous_pruned: set[str] = set()
        run_started_mono = time.monotonic()
        soft_deadline_sec = max(
            15.0,
            self._settings.RUN_TIMEOUT_SEC - self._settings.SOFT_DEADLINE_BUFFER_SEC,
        )

        async def _emit_rate_limit(info: dict[str, Any]) -> None:
            await self._event_store.append(
                run_id,
                "LLM_RATE_LIMITED",
                {"turn_number": turns_used, **info},
            )

        async def _call_llm(
            *,
            turn_msgs: list[dict[str, Any]],
            tool_schemas: list[dict[str, Any]],
            choice: str | dict[str, Any],
        ) -> Any:
            if isinstance(self._llm, OpenAICompatLLMClient):
                return await self._llm.complete(
                    messages=turn_msgs,
                    tools=tool_schemas,
                    tool_choice=choice,
                    on_rate_limit=_emit_rate_limit,
                )
            return await self._llm.complete(
                messages=turn_msgs,
                tools=tool_schemas,
                tool_choice=choice,
            )

        try:
            for turn in range(1, max_turns + 1):
                turns_used = turn
                snap = await budget_guard.get_snapshot()
                collection_count, kb_titles = await self._get_ready_articles_info()
                elapsed_sec = time.monotonic() - run_started_mono
                deadline_wrapup = bool(elapsed_sec >= soft_deadline_sec and registry.valid_handles)

                if turn == max_turns or deadline_wrapup:
                    available_names = ["submit_final_answer"]
                    tool_choice: str | dict[str, Any] = {
                        "type": "function",
                        "function": {"name": "submit_final_answer"},
                    }
                else:
                    available_names = ["retrieve_passages", "submit_final_answer"]
                    if snap.searches_remaining > 0:
                        available_names.insert(0, "web_search")
                    if snap.fetches_remaining > 0:
                        insert_at = 1 if "web_search" in available_names else 0
                        available_names.insert(insert_at, "ingest_article")
                    tool_choice = "auto"

                # Emit TOOL_PRUNED events once when a budget exhausts.
                for bounded_tool in ("web_search", "ingest_article"):
                    if (
                        turn < max_turns
                        and bounded_tool not in available_names
                        and bounded_tool not in previous_pruned
                    ):
                        previous_pruned.add(bounded_tool)
                        await self._event_store.append(
                            run_id,
                            "TOOL_PRUNED",
                            {
                                "turn_number": turn,
                                "tool": bounded_tool,
                                "searches_used": snap.searches_used,
                                "fetches_used": snap.fetches_used,
                                "fetch_failures": snap.fetch_failures,
                            },
                        )

                async with self._db.pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE research_runs
                        SET turns_used = $2, updated_at = NOW()
                        WHERE run_id = $1;
                        """,
                        run_id,
                        turns_used,
                    )

                # Attach compact runtime state note to system message copy for this turn.
                kb_label = (
                    f"{collection_count} ({', '.join(kb_titles)})"
                    if kb_titles
                    else str(collection_count)
                )
                deadline_note = (
                    " | DEADLINE APPROACHING: Call submit_final_answer now with existing handles."
                    if deadline_wrapup
                    else ""
                )
                turn_state_note = (
                    f"\n\n[Runtime State — Turn {turn}/{max_turns} | "
                    f"KB ready articles: {kb_label} | "
                    f"Searches remaining: {snap.searches_remaining}/{snap.searches_max} | "
                    f"Fetches remaining: {snap.fetches_remaining}/{snap.fetches_max} | "
                    f"Fetch failures: {snap.fetch_failures}/{snap.fetch_failures_max} | "
                    f"Issued handles: {', '.join(sorted(registry.valid_handles)) or 'none'}"
                    f"{deadline_note}]"
                )
                turn_messages = self._compact_turn_messages(
                    system_content=self._prompt_text + turn_state_note,
                    body_messages=messages[1:],
                    max_chars=10000,
                )

                response = await _call_llm(
                    turn_msgs=turn_messages,
                    tool_schemas=schemas_for(available_names),
                    choice=tool_choice,
                )

                llm_turn_payload: dict[str, Any] = {
                    "turn_number": turn,
                    "model": response.model,
                    "latency_ms": response.latency_ms,
                    "tokens_in": response.tokens_in,
                    "tokens_out": response.tokens_out,
                    "used_fallback": response.used_fallback,
                    "rate_limit_retries": response.rate_limit_retries,
                    "tools_offered": available_names,
                    "tools_called": [
                        {"name": tc.name, "arguments": tc.arguments} for tc in response.tool_calls
                    ],
                }
                if self._settings.DEBUG_CAPTURE_PROMPTS:
                    llm_turn_payload["prompt_messages"] = turn_messages
                await self._event_store.append(run_id, "LLM_TURN", llm_turn_payload)

                # Append strictly OpenAI-valid assistant message before any tool outputs.
                if response.raw_assistant_message:
                    messages.append(response.raw_assistant_message)
                elif response.content:
                    messages.append({"role": "assistant", "content": response.content})

                if not response.tool_calls:
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "You must invoke a research tool or call submit_final_answer "
                                "with verified P# citations."
                            ),
                        }
                    )
                    continue

                submit_call = next(
                    (tc for tc in response.tool_calls if tc.name == "submit_final_answer"),
                    None,
                )
                if submit_call is not None:
                    verification = self._verifier.verify_and_hydrate(
                        submit_call.arguments,
                        registry,
                        allow_degrade=repair_used,
                    )
                    if verification.ok and verification.hydrated_answer is not None:
                        return await self._persist_success(
                            run_id=run_id,
                            question=question,
                            turns_used=turns_used,
                            answer=verification.hydrated_answer,
                            registry=registry,
                            dropped_claims=verification.dropped_claims,
                            repair_used=repair_used,
                            model_name=response.model,
                        )

                    # Grant at most 1 citation repair turn.
                    repair_used = True
                    await self._event_store.append(
                        run_id,
                        "CITATION_REPAIR_REQUESTED",
                        {"turn_number": turn, "errors": verification.errors},
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": submit_call.call_id,
                            "content": json.dumps(
                                {
                                    "ok": False,
                                    "error": verification.repair_feedback
                                    or "Fix invalid citations.",
                                }
                            ),
                        }
                    )
                    # If we were already on the final turn or deadline wrap-up, perform 1 repair.
                    if turn == max_turns or deadline_wrapup:
                        repair_resp = await _call_llm(
                            turn_msgs=turn_messages + messages[-2:],
                            tool_schemas=schemas_for(["submit_final_answer"]),
                            choice={
                                "type": "function",
                                "function": {"name": "submit_final_answer"},
                            },
                        )
                        repair_submit = next(
                            (
                                tc
                                for tc in repair_resp.tool_calls
                                if tc.name == "submit_final_answer"
                            ),
                            None,
                        )
                        if repair_submit is not None:
                            v2 = self._verifier.verify_and_hydrate(
                                repair_submit.arguments,
                                registry,
                                allow_degrade=True,
                            )
                            if v2.ok and v2.hydrated_answer is not None:
                                return await self._persist_success(
                                    run_id=run_id,
                                    question=question,
                                    turns_used=turns_used,
                                    answer=v2.hydrated_answer,
                                    registry=registry,
                                    dropped_claims=v2.dropped_claims,
                                    repair_used=True,
                                    model_name=repair_resp.model,
                                )
                        break
                    continue

                # Execute all non-submit tool calls in parallel (Semaphore 3).
                allowed_calls = [tc for tc in response.tool_calls if tc.name in available_names]
                disallowed_calls = [
                    tc for tc in response.tool_calls if tc.name not in available_names
                ]
                outputs = await executor.execute_batch(allowed_calls, turn_number=turn)
                output_by_id = {o.call_id: o for o in outputs}

                for tc in response.tool_calls:
                    if tc.call_id in output_by_id:
                        content_str = json.dumps(output_by_id[tc.call_id].output)
                    else:
                        content_str = json.dumps(
                            {
                                "ok": False,
                                "error": f"Tool '{tc.name}' is not available on this turn.",
                            }
                        )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.call_id,
                            "content": content_str,
                        }
                    )
                _ = disallowed_calls

            err = {"code": "MAX_TURNS_EXHAUSTED", "message": "Run finished without a valid answer."}
            return await self._persist_failure(run_id=run_id, turns_used=turns_used, error=err)
        except Exception as exc:
            err = {"code": "ORCHESTRATOR_ERROR", "message": str(exc)}
            return await self._persist_failure(run_id=run_id, turns_used=turns_used, error=err)

    async def _collect_process_health(
        self,
        *,
        run_id: str,
        turns_used: int,
        repair_used: bool,
    ) -> ProcessHealthStats:
        async with self._db.pool.acquire() as conn:
            run_counts = await conn.fetchrow(
                """
                SELECT searches_used, fetches_used, fetch_failures
                FROM research_runs
                WHERE run_id = $1;
                """,
                run_id,
            )
            art_modes = await conn.fetch(
                """
                SELECT resolution_mode, COUNT(*) AS cnt
                FROM run_articles
                WHERE run_id = $1
                GROUP BY resolution_mode;
                """,
                run_id,
            )
            policy_rejections = int(
                await conn.fetchval(
                    """
                    SELECT COUNT(*)
                    FROM run_events
                    WHERE run_id = $1 AND event_type = 'URL_POLICY_REJECTED';
                    """,
                    run_id,
                )
                or 0
            )
        mode_map = {str(r["resolution_mode"]): int(r["cnt"]) for r in art_modes}
        return ProcessHealthStats(
            turns_used=turns_used,
            searches_used=int(run_counts["searches_used"]) if run_counts else 0,
            fetches_used=int(run_counts["fetches_used"]) if run_counts else 0,
            fetch_failures=int(run_counts["fetch_failures"]) if run_counts else 0,
            cache_hits=mode_map.get("REUSED_CACHE", 0),
            singleflight_waits=mode_map.get("WAITED_SINGLEFLIGHT", 0),
            policy_rejections=policy_rejections,
            citation_repair_used=repair_used,
        )

    async def _enqueue_outbox_and_release_slot_in_tx(
        self,
        conn: Any,
        *,
        run_id: str,
        status: str,
        answer: dict[str, Any] | None,
        assessment: dict[str, Any] | None,
        error: dict[str, Any] | None,
    ) -> None:
        """Atomically insert notification_outbox row and release execution_slots."""
        run_meta = await conn.fetchrow(
            """
            SELECT request_id, session_id, question, callback_url
            FROM research_runs
            WHERE run_id = $1;
            """,
            run_id,
        )
        if run_meta is not None:
            payload = build_webhook_payload(
                run_id=run_id,
                request_id=str(run_meta["request_id"]),
                session_id=str(run_meta["session_id"]) if run_meta["session_id"] else None,
                question=str(run_meta["question"]),
                status=status,
                answer=answer,
                assessment=assessment,
                error=error,
            )
            payload_str = json.dumps(payload, separators=(",", ":"), sort_keys=True)
            signature = sign_hmac_sha256(
                self._settings.WEBHOOK_HMAC_SECRET,
                payload_str.encode("utf-8"),
            )
            await conn.execute(
                """
                INSERT INTO notification_outbox (
                    notification_id, run_id, idempotency_key, target_url,
                    payload_json, signature_header, status, max_attempts
                )
                VALUES ($1, $2, $3, $4, $5::jsonb, $6, 'PENDING', 5)
                ON CONFLICT (run_id) DO NOTHING;
                """,
                new_id("ntf"),
                run_id,
                f"run_{run_id}",
                str(run_meta["callback_url"]),
                payload_str,
                signature,
            )

        await conn.execute(
            """
            UPDATE execution_slots
            SET run_id = NULL,
                worker_id = NULL,
                claimed_at = NULL,
                heartbeat_at = NULL,
                lease_expires_at = NULL
            WHERE run_id = $1;
            """,
            run_id,
        )

    async def _persist_success(
        self,
        *,
        run_id: str,
        question: str,
        turns_used: int,
        answer: dict[str, Any],
        registry: RunPassageRegistry,
        dropped_claims: list[dict[str, Any]],
        repair_used: bool,
        model_name: str,
    ) -> RunOutcome:
        stats = await self._collect_process_health(
            run_id=run_id,
            turns_used=turns_used,
            repair_used=repair_used,
        )
        assessment = assess_research_run(
            question=question,
            answer=answer,
            registry=registry,
            dropped_claims=dropped_claims,
            stats=stats,
        )
        status = str(assessment["recommended_status"])
        async with self._db.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    UPDATE research_runs
                    SET status = $2,
                        turns_used = $3,
                        llm_model = COALESCE(NULLIF($4, ''), llm_model),
                        answer_json = $5::jsonb,
                        assessment_json = $6::jsonb,
                        completed_at = NOW(),
                        updated_at = NOW()
                    WHERE run_id = $1;
                    """,
                    run_id,
                    status,
                    turns_used,
                    model_name,
                    json.dumps(answer),
                    json.dumps(assessment),
                )
                await self._enqueue_outbox_and_release_slot_in_tx(
                    conn,
                    run_id=run_id,
                    status=status,
                    answer=answer,
                    assessment=assessment,
                    error=None,
                )
                assess_evt = await self._event_store.insert_in_tx(
                    conn,
                    run_id=run_id,
                    event_type="ASSESSMENT_COMPUTED",
                    payload={
                        "recommended_status": status,
                        "llm_confidence": assessment["confidence"]["llm_reported"],
                        "system_confidence": assessment["confidence"]["system_computed"],
                        "score": assessment["confidence"]["score"],
                        "overconfidence_warning": assessment["confidence"][
                            "overconfidence_warning"
                        ],
                        "system_gap_count": len(assessment["coverage"]["system_gaps"]),
                    },
                )
                done_evt = await self._event_store.insert_in_tx(
                    conn,
                    run_id=run_id,
                    event_type="RUN_COMPLETED",
                    payload={
                        "status": status,
                        "turns_used": turns_used,
                        "claim_count": len(answer.get("claims", [])),
                        "citation_count": len(answer.get("citations", [])),
                        "gap_count": len(answer.get("gaps", []))
                        + len(assessment["coverage"]["system_gaps"]),
                    },
                )
        self._event_store.hub.publish(assess_evt)
        self._event_store.hub.publish(done_evt)
        if self._on_run_finalized is not None:
            self._on_run_finalized()
        return RunOutcome(
            run_id=run_id,
            status=status,
            turns_used=turns_used,
            answer=answer,
            assessment=assessment,
            dropped_claims=dropped_claims,
            repair_used=repair_used,
        )

    async def _persist_failure(
        self,
        *,
        run_id: str,
        turns_used: int,
        error: dict[str, Any],
    ) -> RunOutcome:
        async with self._db.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    UPDATE research_runs
                    SET status = 'FAILED',
                        turns_used = $2,
                        error_json = $3::jsonb,
                        completed_at = NOW(),
                        updated_at = NOW()
                    WHERE run_id = $1;
                    """,
                    run_id,
                    turns_used,
                    json.dumps(error),
                )
                await self._enqueue_outbox_and_release_slot_in_tx(
                    conn,
                    run_id=run_id,
                    status="FAILED",
                    answer=None,
                    assessment=None,
                    error=error,
                )
                fail_evt = await self._event_store.insert_in_tx(
                    conn,
                    run_id=run_id,
                    event_type="RUN_FAILED",
                    payload=error,
                )
        self._event_store.hub.publish(fail_evt)
        if self._on_run_finalized is not None:
            self._on_run_finalized()
        return RunOutcome(
            run_id=run_id,
            status="FAILED",
            turns_used=turns_used,
            answer=None,
            assessment=None,
            dropped_claims=[],
            repair_used=False,
            error=error,
        )
