from __future__ import annotations

import re
from dataclasses import dataclass

from app.db.pool import DatabasePool
from app.knowledge.embeddings import (
    EmbeddingProvider,
    LocalHashedEmbeddingProvider,
    format_pgvector,
)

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
    """Hybrid PostgreSQL tsvector FTS + pgvector HNSW cosine retriever (Reciprocal Rank Fusion)."""

    def __init__(
        self,
        db: DatabasePool,
        *,
        embedding_provider: EmbeddingProvider | None = None,
        min_vector_similarity: float = 0.10,
    ) -> None:
        self._db = db
        self._embedder: EmbeddingProvider = embedding_provider or LocalHashedEmbeddingProvider()
        self._min_vector_similarity = min_vector_similarity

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
        candidate_limit = max(limit * 3, 15)
        query_vec = format_pgvector(await self._embedder.embed_query(cleaned))
        tokens = [t for t in re.findall(r"[a-zA-Z0-9]+", cleaned) if len(t) >= 2]
        or_query = " OR ".join(tokens[:12]) if tokens else cleaned

        async with self._db.pool.acquire() as conn:
            # Hybrid Reciprocal Rank Fusion (RRF, k=60) combining:
            # 1) PostgreSQL native tsvector FTS (AND query, falling back to OR tokens)
            # 2) pgvector HNSW cosine similarity (filtered by min_vector_similarity)
            rows = await conn.fetch(
                """
                WITH fts_strict AS (
                    SELECT
                        p.passage_id,
                        ROW_NUMBER() OVER (
                            ORDER BY ts_rank_cd(p.tsv, websearch_to_tsquery('english', $1)) DESC,
                                     p.chunk_index ASC
                        ) AS rn
                    FROM passages p
                    JOIN articles a ON a.article_id = p.article_id
                    WHERE a.status = 'READY'
                      AND p.tsv @@ websearch_to_tsquery('english', $1)
                    LIMIT $4
                ),
                fts_fallback AS (
                    SELECT
                        p.passage_id,
                        ROW_NUMBER() OVER (
                            ORDER BY ts_rank_cd(p.tsv, websearch_to_tsquery('english', $2)) DESC,
                                     p.chunk_index ASC
                        ) AS rn
                    FROM passages p
                    JOIN articles a ON a.article_id = p.article_id
                    WHERE NOT EXISTS (SELECT 1 FROM fts_strict)
                      AND a.status = 'READY'
                      AND p.tsv @@ websearch_to_tsquery('english', $2)
                    LIMIT $4
                ),
                fts_ranked AS (
                    SELECT passage_id, rn FROM fts_strict
                    UNION ALL
                    SELECT passage_id, rn FROM fts_fallback
                ),
                vec_ranked AS (
                    SELECT
                        p.passage_id,
                        ROW_NUMBER() OVER (
                            ORDER BY (p.embedding <=> $3::vector) ASC, p.chunk_index ASC
                        ) AS rn
                    FROM passages p
                    JOIN articles a ON a.article_id = p.article_id
                    WHERE a.status = 'READY'
                      AND p.embedding IS NOT NULL
                      AND (1.0 - (p.embedding <=> $3::vector)) >= $5
                    LIMIT $4
                ),
                fused AS (
                    SELECT
                        COALESCE(f.passage_id, v.passage_id) AS passage_id,
                        COALESCE(1.0 / (60.0 + f.rn), 0.0)
                        + COALESCE(1.0 / (60.0 + v.rn), 0.0) AS rrf_score
                    FROM fts_ranked f
                    FULL OUTER JOIN vec_ranked v ON f.passage_id = v.passage_id
                )
                SELECT
                    p.passage_id, p.article_id, p.section_title, p.content,
                    a.canonical_url, a.title, a.is_wikipedia,
                    fused.rrf_score AS score
                FROM fused
                JOIN passages p ON p.passage_id = fused.passage_id
                JOIN articles a ON a.article_id = p.article_id
                ORDER BY fused.rrf_score DESC, p.chunk_index ASC
                LIMIT $6;
                """,
                cleaned,
                or_query,
                query_vec,
                candidate_limit,
                self._min_vector_similarity,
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
