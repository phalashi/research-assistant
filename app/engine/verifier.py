from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.knowledge.retriever import RunPassageRegistry


@dataclass(frozen=True, slots=True)
class VerificationResult:
    ok: bool
    hydrated_answer: dict[str, Any] | None = None
    errors: list[str] = field(default_factory=list)
    dropped_claims: list[dict[str, Any]] = field(default_factory=list)
    repair_feedback: str | None = None


class CitationVerifier:
    """Verifies run-scoped P# handles and hydrates canonical metadata strictly from the DB."""

    def verify_and_hydrate(
        self,
        raw_payload: dict[str, Any],
        registry: RunPassageRegistry,
        *,
        allow_degrade: bool = False,
    ) -> VerificationResult:
        errors: list[str] = []
        valid_handles = registry.valid_handles

        summary = str(raw_payload.get("summary") or "").strip()
        if not summary:
            errors.append("Missing non-empty 'summary' field.")

        raw_claims = raw_payload.get("claims")
        if not isinstance(raw_claims, list):
            errors.append("'claims' must be a list of {text, citations} objects.")
            raw_claims = []

        raw_gaps = raw_payload.get("gaps")
        gaps: list[str] = (
            [str(g).strip() for g in raw_gaps if str(g).strip()]
            if isinstance(raw_gaps, list)
            else []
        )

        confidence = str(raw_payload.get("confidence") or "medium").strip().lower()
        if confidence not in {"high", "medium", "low"}:
            confidence = "medium"

        verified_claims: list[dict[str, Any]] = []
        dropped_claims: list[dict[str, Any]] = []
        cited_handles_order: list[str] = []
        cited_handles_seen: set[str] = set()

        for idx, item in enumerate(raw_claims):
            if not isinstance(item, dict):
                errors.append(f"Claim #{idx + 1} is not an object.")
                continue
            text = str(item.get("text") or "").strip()
            raw_cites = item.get("citations")
            if not text:
                errors.append(f"Claim #{idx + 1} has empty text.")
                continue
            if not isinstance(raw_cites, list) or not raw_cites:
                msg = f"Claim #{idx + 1} ('{text[:60]}') has no citations."
                errors.append(msg)
                dropped_claims.append({"text": text, "reason": "missing_citations"})
                continue

            claim_valid_handles: list[str] = []
            claim_invalid_handles: list[str] = []
            for h in raw_cites:
                handle = str(h).strip().upper()
                if handle in valid_handles:
                    if handle not in claim_valid_handles:
                        claim_valid_handles.append(handle)
                else:
                    claim_invalid_handles.append(handle)

            if claim_invalid_handles:
                errors.append(
                    f"Claim #{idx + 1} referenced unknown passage handle(s): "
                    f"{', '.join(claim_invalid_handles)}."
                )
                if not allow_degrade or not claim_valid_handles:
                    dropped_claims.append(
                        {
                            "text": text,
                            "invalid_handles": claim_invalid_handles,
                            "reason": "unknown_handles",
                        }
                    )
                    continue

            verified_claims.append({"text": text, "citations": claim_valid_handles})
            for h in claim_valid_handles:
                if h not in cited_handles_seen:
                    cited_handles_seen.add(h)
                    cited_handles_order.append(h)

        if not verified_claims and not gaps:
            errors.append(
                "Answer must contain at least one cited claim (or explicit gaps when no "
                "evidence is available)."
            )

        if errors and not allow_degrade:
            available_list = ", ".join(sorted(valid_handles)) if valid_handles else "(none issued)"
            feedback = (
                "Citation verification failed:\n- "
                + "\n- ".join(errors)
                + f"\nValid passage handles issued in this run: {available_list}. "
                "Please call submit_final_answer again using ONLY valid handles from this list, "
                "or record missing information in 'gaps'."
            )
            return VerificationResult(
                ok=False,
                errors=errors,
                dropped_claims=dropped_claims,
                repair_feedback=feedback,
            )

        # In degrade mode (post-repair), record dropped claims explicitly as gaps.
        if dropped_claims and allow_degrade:
            for dropped in dropped_claims:
                gaps.append(f"Unverified claim omitted by citation guard: {dropped['text'][:120]}")

        if not summary:
            summary = "Insufficient verified evidence was retrieved to answer the question fully."

        # Hydrate all citation metadata strictly from RunPassageRegistry (Postgres-backed).
        hydrated_citations: list[dict[str, Any]] = []
        for handle in cited_handles_order:
            p = registry.get(handle)
            if p is None:
                continue
            hydrated_citations.append(
                {
                    "handle": p.handle,
                    "passage_id": p.passage_id,
                    "article_id": p.article_id,
                    "title": p.title,
                    "canonical_url": p.canonical_url,
                    "is_wikipedia": p.is_wikipedia,
                    "section_title": p.section_title,
                    "excerpt": p.content[:320],
                }
            )

        hydrated_answer = {
            "summary": summary,
            "claims": verified_claims,
            "citations": hydrated_citations,
            "gaps": gaps,
            "confidence": confidence,
        }
        return VerificationResult(
            ok=True,
            hydrated_answer=hydrated_answer,
            errors=errors,
            dropped_claims=dropped_claims,
        )
