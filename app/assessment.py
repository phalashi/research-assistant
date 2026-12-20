from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.knowledge.retriever import RunPassageRegistry

_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "being",
        "between",
        "both",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "exact",
        "for",
        "from",
        "give",
        "had",
        "has",
        "have",
        "he",
        "her",
        "hers",
        "him",
        "his",
        "how",
        "in",
        "into",
        "is",
        "it",
        "its",
        "me",
        "more",
        "most",
        "name",
        "names",
        "of",
        "on",
        "or",
        "please",
        "she",
        "should",
        "some",
        "tell",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "to",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)

# Match numbers, years, decimals, percentages, and comma figures (e.g., 1998, 3.14, 50%, 1,200).
_FIGURE_RE = re.compile(r"(?<![a-zA-Z0-9])\d+(?:,\d{3})*(?:\.\d+)?%?(?![a-zA-Z0-9])")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CONFIDENCE_RANK = {"low": 0, "medium": 1, "high": 2}


@dataclass(frozen=True, slots=True)
class ProcessHealthStats:
    turns_used: int = 0
    searches_used: int = 0
    fetches_used: int = 0
    fetch_failures: int = 0
    cache_hits: int = 0
    singleflight_waits: int = 0
    policy_rejections: int = 0
    citation_repair_used: bool = False


def _normalize_figure(raw: str) -> str:
    return raw.replace(",", "").strip().lower()


def extract_figures(text: str) -> list[str]:
    """Extract distinct numeric figures, years, and percentages from text."""
    seen: set[str] = set()
    ordered: list[str] = []
    for match in _FIGURE_RE.findall(text):
        norm = _normalize_figure(match)
        if norm not in seen:
            seen.add(norm)
            ordered.append(match)
    return ordered


def _content_tokens(text: str) -> set[str]:
    return {
        tok for tok in _TOKEN_RE.findall(text.lower()) if len(tok) >= 3 and tok not in _STOPWORDS
    }


def _figure_present_in_text(figure: str, corpus: str) -> bool:
    norm = _normalize_figure(figure)
    norm_no_pct = norm.rstrip("%")
    corpus_figures = {_normalize_figure(f) for f in _FIGURE_RE.findall(corpus)}
    corpus_no_pct = {f.rstrip("%") for f in corpus_figures}
    if norm in corpus_figures:
        return True
    if norm.endswith("%") and norm_no_pct in corpus_no_pct:
        # Handle "50%" vs "50 percent" in source passages.
        if re.search(rf"\b{re.escape(norm_no_pct)}\s*(?:%|percent|per\s+cent)\b", corpus, re.I):
            return True
    return False


def _detect_uncovered_question_terms(question: str, answer_corpus: str) -> list[str]:
    """Identify substantive question keywords absent from the verified answer."""
    q_tokens = _content_tokens(question)
    if not q_tokens:
        # Pure pronoun follow-up (e.g. "their exact names") — skip false coverage gap.
        return []
    a_tokens = _content_tokens(answer_corpus)
    missing: list[str] = []
    for tok in sorted(q_tokens):
        if tok in a_tokens:
            continue
        # Allow basic morphological prefix overlap (e.g. "founders" vs "founded").
        stem = tok[:5] if len(tok) >= 6 else tok
        if any(at.startswith(stem) or tok.startswith(at[:5]) for at in a_tokens if len(at) >= 4):
            continue
        missing.append(tok)
    return missing


def assess_research_run(
    *,
    question: str,
    answer: dict[str, Any],
    registry: RunPassageRegistry,
    dropped_claims: list[dict[str, Any]] | None = None,
    stats: ProcessHealthStats | None = None,
) -> dict[str, Any]:
    """Deterministically audit a verified LLM answer without calling any LLM.

    Produces an independent assessment covering:
    - Numeric/date/year grounding per claim (`UNSUPPORTED_FIGURE`)
    - Lexical support strength (`strong | partial | weak`)
    - Source diversity & Wikipedia share (`SINGLE_SOURCE_CLAIM`)
    - System-detected coverage gaps (separate from LLM-reported gaps)
    - Computed `system_confidence` vs. `llm_confidence` with overconfidence warnings
    """
    dropped = dropped_claims or []
    health = stats or ProcessHealthStats()

    claims: list[dict[str, Any]] = list(answer.get("claims") or [])
    llm_gaps: list[str] = [str(g).strip() for g in (answer.get("gaps") or []) if str(g).strip()]
    llm_confidence = str(answer.get("confidence") or "medium").strip().lower()
    if llm_confidence not in _CONFIDENCE_RANK:
        llm_confidence = "medium"

    claim_audits: list[dict[str, Any]] = []
    cited_articles: dict[str, bool] = {}  # article_id -> is_wikipedia
    weak_claim_count = 0
    partial_claim_count = 0
    unsupported_figure_claims = 0
    single_source_claim_count = 0

    for idx, claim in enumerate(claims):
        text = str(claim.get("text") or "").strip()
        handles = [str(h).strip().upper() for h in (claim.get("citations") or [])]
        cited_passages = [p for h in handles if (p := registry.get(h)) is not None]
        combined_passage_text = "\n".join(
            f"{p.title} {p.section_title} {p.content}" for p in cited_passages
        )

        # 1. Numeric / date / year grounding audit.
        figures_checked = extract_figures(text)
        unsupported_figures = [
            fig
            for fig in figures_checked
            if not _figure_present_in_text(fig, combined_passage_text)
        ]

        # 2. Content-token lexical overlap score.
        claim_tokens = _content_tokens(text)
        passage_tokens = _content_tokens(combined_passage_text)
        if claim_tokens:
            matched = sum(
                1
                for t in claim_tokens
                if t in passage_tokens
                or (len(t) >= 5 and any(pt.startswith(t[:5]) for pt in passage_tokens))
            )
            overlap_ratio = round(matched / len(claim_tokens), 3)
        else:
            overlap_ratio = 1.0 if cited_passages else 0.0

        flags: list[str] = []
        if unsupported_figures:
            flags.append("UNSUPPORTED_FIGURE")
            unsupported_figure_claims += 1

        distinct_article_ids = {p.article_id for p in cited_passages}
        for p in cited_passages:
            cited_articles[p.article_id] = p.is_wikipedia

        if len(distinct_article_ids) <= 1:
            flags.append("SINGLE_SOURCE_CLAIM")
            single_source_claim_count += 1

        if unsupported_figures or not cited_passages or overlap_ratio < 0.30:
            strength = "weak"
            weak_claim_count += 1
        elif overlap_ratio < 0.55:
            strength = "partial"
            partial_claim_count += 1
        else:
            strength = "strong"

        claim_audits.append(
            {
                "claim_index": idx,
                "text": text,
                "citations": handles,
                "support_strength": strength,
                "overlap_ratio": overlap_ratio,
                "figures_checked": figures_checked,
                "unsupported_figures": unsupported_figures,
                "distinct_sources": len(distinct_article_ids),
                "flags": flags,
            }
        )

    # 3. Source diversity breakdown.
    total_articles = len(cited_articles)
    wiki_articles = sum(1 for is_wiki in cited_articles.values() if is_wiki)
    web_articles = total_articles - wiki_articles
    wiki_share = round(wiki_articles / total_articles, 3) if total_articles else 0.0

    # 4. System-detected coverage & process gaps.
    system_gaps: list[str] = []
    answer_corpus = " ".join(
        [str(answer.get("summary") or ""), *(c.get("text", "") for c in claims)]
    )
    uncovered_terms = _detect_uncovered_question_terms(question, answer_corpus)
    if uncovered_terms and len(uncovered_terms) >= 2:
        terms_preview = ", ".join(uncovered_terms[:6])
        system_gaps.append(
            f"Question terms not clearly covered in verified claims: {terms_preview}."
        )
    if unsupported_figure_claims > 0:
        system_gaps.append(
            f"{unsupported_figure_claims} claim(s) include numeric/date figures not found "
            "verbatim in their cited passages."
        )
    if dropped:
        system_gaps.append(
            f"{len(dropped)} unverified claim(s) were removed by the citation guard."
        )
    if health.fetch_failures > 0:
        system_gaps.append(
            f"{health.fetch_failures} external article fetch(es) failed during this run."
        )
    if health.policy_rejections > 0:
        system_gaps.append(
            f"{health.policy_rejections} candidate URL(s) were blocked by SSRF/namespace policy."
        )
    if not claims:
        system_gaps.append("No verified claims with valid passage citations were produced.")

    # 5. Deterministic confidence rubric vs. LLM confidence.
    if not claims:
        score = 0.0
    else:
        score = 1.0
        score -= 0.25 * weak_claim_count
        score -= 0.10 * partial_claim_count
        score -= 0.25 * unsupported_figure_claims
        score -= 0.15 * len(dropped)
        score -= 0.10 * health.fetch_failures
        score -= 0.08 * len(llm_gaps)
        if health.citation_repair_used:
            score -= 0.05
        if uncovered_terms and len(uncovered_terms) >= 2:
            score -= 0.12
        score = round(max(0.0, min(1.0, score)), 3)

    if score >= 0.75:
        system_confidence = "high"
    elif score >= 0.45:
        system_confidence = "medium"
    else:
        system_confidence = "low"

    overconfidence_warning = _CONFIDENCE_RANK[llm_confidence] > _CONFIDENCE_RANK[system_confidence]
    if overconfidence_warning:
        verdict_note = (
            f"Model reported '{llm_confidence}' confidence, but deterministic audit computed "
            f"'{system_confidence}' (score={score}). Review flagged claims and gaps."
        )
    elif system_gaps or llm_gaps:
        verdict_note = (
            f"Grounded with minor gaps or caveats (system confidence: '{system_confidence}', "
            f"score={score})."
        )
    else:
        verdict_note = (
            f"All claims verified against retrieved passages (system confidence: "
            f"'{system_confidence}', score={score})."
        )

    has_gaps_or_issues = bool(
        llm_gaps
        or system_gaps
        or dropped
        or unsupported_figure_claims > 0
        or health.fetch_failures > 0
    )
    recommended_status = "COMPLETED_WITH_GAPS" if has_gaps_or_issues else "COMPLETED"

    return {
        "recommended_status": recommended_status,
        "confidence": {
            "llm_reported": llm_confidence,
            "system_computed": system_confidence,
            "score": score,
            "overconfidence_warning": overconfidence_warning,
            "verdict_note": verdict_note,
        },
        "claim_audits": claim_audits,
        "source_diversity": {
            "total_cited_articles": total_articles,
            "wikipedia_articles": wiki_articles,
            "web_articles": web_articles,
            "wikipedia_share": wiki_share,
            "single_source_claim_count": single_source_claim_count,
        },
        "coverage": {
            "llm_gaps": llm_gaps,
            "system_gaps": system_gaps,
            "uncovered_question_terms": uncovered_terms,
            "dropped_claims": dropped,
        },
        "process_health": {
            "turns_used": health.turns_used,
            "searches_used": health.searches_used,
            "fetches_used": health.fetches_used,
            "fetch_failures": health.fetch_failures,
            "cache_hits": health.cache_hits,
            "singleflight_waits": health.singleflight_waits,
            "policy_rejections": health.policy_rejections,
            "citation_repair_used": health.citation_repair_used,
            "dropped_claim_count": len(dropped),
        },
    }
