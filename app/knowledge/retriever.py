from __future__ import annotations

import re
from dataclasses import dataclass

from app.db.pool import DatabasePool

_CLOSING_TAG_RE = re.compile(r"</\s*untrusted_content\s*>", re.IGNORECASE)


def fence_untrusted_content(
    *,
    handle: str,
    title: str,
    section_title: str,
    content: str,
) -> str:
    """Wrap retrieved passage text in `<untrusted_content>` tags with closing-tag escaping."""
    safe_content = _CLOSING_TAG_RE.sub("&lt;/untrusted_content&gt;", content)
    safe_title = _CLOSING_TAG_RE.sub("&lt;/untrusted_content&gt;", title)
    safe_section = _CLOSING_TAG_RE.sub("&lt;/untrusted_content&gt;", section_title)
    return (
        f'<untrusted_content id="{handle}">\n'
        f"[Article: {safe_title} | Section: {safe_section}]\n"
        f"{safe_content}\n"
        f"</untrusted_content>"
    )


@dataclass(frozen=True, slots=True)
class IssuedPassage:
    handle: str
    passage_id: str
    article_id: str
    canonical_url: str
    title: str
    is_wikipedia: bool
    section_title: str
    content: str
    score: float
    fenced_text: str


class RunPassageRegistry:
    """Run-scoped passage handle registry (`P1`, `P2`, ...) for citation verification."""

    def __init__(self) -> None:
        self._by_handle: dict[str, IssuedPassage] = {}
        self._handle_by_passage_id: dict[str, str] = {}
        self._counter = 0

    def register(
        self,
        *,
        passage_id: str,
        article_id: str,
        canonical_url: str,
        title: str,
        is_wikipedia: bool,
        section_title: str,
        content: str,
        score: float,
    ) -> IssuedPassage:
        existing_handle = self._handle_by_passage_id.get(passage_id)
        if existing_handle is not None:
            return self._by_handle[existing_handle]

        self._counter += 1
        handle = f"P{self._counter}"
        issued = IssuedPassage(
            handle=handle,
            passage_id=passage_id,
            article_id=article_id,
            canonical_url=canonical_url,
            title=title,
            is_wikipedia=is_wikipedia,
            section_title=section_title,
            content=content,
            score=score,
            fenced_text=fence_untrusted_content(
                handle=handle,
                title=title,
                section_title=section_title,
                content=content,
            ),
        )
        self._by_handle[handle] = issued
        self._handle_by_passage_id[passage_id] = handle
        return issued

    def get(self, handle: str) -> IssuedPassage | None:
        return self._by_handle.get(handle)

    @property
    def valid_handles(self) -> set[str]:
        return set(self._by_handle.keys())

    @property
    def all_passages(self) -> list[IssuedPassage]:
        return list(self._by_handle.values())


class PassageRetriever:
    """Native PostgreSQL tsvector + ts_rank_cd passage retriever."""

    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    async def get_lead_passage(
        self,
        *,
        article_id: str,
        registry: RunPassageRegistry,
    ) -> IssuedPassage | None:
        """Fetch and register the lead (chunk_index=0) passage for an ingested article."""
        async with self._db.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    p.passage_id, p.article_id, p.section_title, p.content,
                    a.canonical_url, a.title, a.is_wikipedia
                FROM passages p
                JOIN articles a ON a.article_id = p.article_id
                WHERE p.article_id = $1 AND a.status = 'READY'
                ORDER BY p.chunk_index ASC
                LIMIT 1;
                """,
                article_id,
            )
        if row is None:
            return None
        return registry.register(
            passage_id=str(row["passage_id"]),
            article_id=str(row["article_id"]),
            canonical_url=str(row["canonical_url"]),
            title=str(row["title"] or ""),
            is_wikipedia=bool(row["is_wikipedia"]),
            section_title=str(row["section_title"] or ""),
            content=str(row["content"]),
            score=1.0,
        )

    async def retrieve(
        self,
        *,
        query: str,
        registry: RunPassageRegistry,
        top_k: int = 6,
    ) -> list[IssuedPassage]:
        cleaned = query.strip()
        if not cleaned:
            return []
        limit = max(1, min(top_k, 10))

        async with self._db.pool.acquire() as conn:
            # Primary: websearch_to_tsquery (handles phrases, stemming, AND semantics).
            rows = await conn.fetch(
                """
                SELECT
                    p.passage_id, p.article_id, p.section_title, p.content,
                    a.canonical_url, a.title, a.is_wikipedia,
                    ts_rank_cd(p.tsv, websearch_to_tsquery('english', $1)) AS score
                FROM passages p
                JOIN articles a ON a.article_id = p.article_id
                WHERE a.status = 'READY'
                  AND p.tsv @@ websearch_to_tsquery('english', $1)
                ORDER BY score DESC, p.chunk_index ASC
                LIMIT $2;
                """,
                cleaned,
                limit,
            )

            # Fallback: OR-joined keywords when strict websearch AND finds zero hits.
            if not rows:
                tokens = [t for t in re.findall(r"[a-zA-Z0-9]+", cleaned) if len(t) >= 2]
                if tokens:
                    or_query = " OR ".join(tokens[:12])
                    rows = await conn.fetch(
                        """
                        SELECT
                            p.passage_id, p.article_id, p.section_title, p.content,
                            a.canonical_url, a.title, a.is_wikipedia,
                            ts_rank_cd(p.tsv, websearch_to_tsquery('english', $1)) AS score
                        FROM passages p
                        JOIN articles a ON a.article_id = p.article_id
                        WHERE a.status = 'READY'
                          AND p.tsv @@ websearch_to_tsquery('english', $1)
                        ORDER BY score DESC, p.chunk_index ASC
                        LIMIT $2;
                        """,
                        or_query,
                        limit,
                    )

        return [
            registry.register(
                passage_id=str(row["passage_id"]),
                article_id=str(row["article_id"]),
                canonical_url=str(row["canonical_url"]),
                title=str(row["title"] or ""),
                is_wikipedia=bool(row["is_wikipedia"]),
                section_title=str(row["section_title"] or ""),
                content=str(row["content"]),
                score=float(row["score"] or 0.0),
            )
            for row in rows
        ]
