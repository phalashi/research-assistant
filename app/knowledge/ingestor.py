from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlparse, urlunparse

from app.core.security import SSRFValidationError, validate_outbound_url
from app.core.utils import new_id, utc_now
from app.db.events import EventStore
from app.db.pool import DatabasePool
from app.knowledge.embeddings import (
    EmbeddingProvider,
    LocalHashedEmbeddingProvider,
    format_pgvector,
)
from app.mcp_client import WebToolClient

BLOCKED_WIKIPEDIA_NAMESPACES = (
    "talk:",
    "special:",
    "category:",
    "file:",
    "help:",
    "template:",
    "portal:",
    "wikipedia:",
)

TRACKING_QUERY_PREFIXES = ("utm_",)
TRACKING_QUERY_KEYS = frozenset({"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "ref_src"})


class URLPolicyError(ValueError):
    """Raised when a URL violates SSRF or Wikipedia namespace policy."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class CanonicalURL:
    url: str
    domain: str
    is_wikipedia: bool


@dataclass(frozen=True, slots=True)
class PassageChunk:
    chunk_index: int
    section_title: str
    content: str


@dataclass(frozen=True, slots=True)
class IngestionResult:
    ok: bool
    article_id: str | None
    canonical_url: str
    title: str
    is_wikipedia: bool
    resolution_mode: str  # FETCHED_NEW | REUSED_CACHE | WAITED_SINGLEFLIGHT | FAILED_FETCH
    budget_charged: bool
    passage_count: int = 0
    error: str | None = None


def canonicalize_and_validate_url(
    raw_url: str,
    *,
    resolve_host: Callable[[str], list[str]] | None = None,
) -> CanonicalURL:
    """Enforce SSRF safety, Wikipedia canonicalization, and namespace blocking."""
    cleaned = raw_url.strip()
    try:
        validate_outbound_url(cleaned, resolve_host=resolve_host)
    except SSRFValidationError as exc:
        raise URLPolicyError("SSRF_BLOCKED", str(exc)) from exc

    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()

    if host in {"en.wikipedia.org", "en.m.wikipedia.org"}:
        if parsed.path.startswith("/wiki/"):
            raw_title = unquote(parsed.path.removeprefix("/wiki/")).strip()
        elif parsed.path.startswith("/api/rest_v1/page/html/"):
            raw_title = unquote(parsed.path.removeprefix("/api/rest_v1/page/html/")).strip()
        else:
            raise URLPolicyError(
                "NON_ARTICLE_WIKIPEDIA_PATH",
                f"Only English Wikipedia /wiki/ article URLs are allowed: {cleaned}",
            )
        if not raw_title:
            raise URLPolicyError("EMPTY_WIKIPEDIA_TITLE", "Wikipedia article title is empty.")
        lower_title = raw_title.lower()
        for prefix in BLOCKED_WIKIPEDIA_NAMESPACES:
            if lower_title.startswith(prefix):
                raise URLPolicyError(
                    "BLOCKED_WIKIPEDIA_NAMESPACE",
                    f"Non-article Wikipedia namespace '{prefix}' is blocked: {cleaned}",
                )
        normalized_title = raw_title.replace(" ", "_")
        encoded_title = quote(normalized_title, safe="(),-._~':")
        canonical = f"https://en.wikipedia.org/wiki/{encoded_title}"
        return CanonicalURL(url=canonical, domain="en.wikipedia.org", is_wikipedia=True)

    # Non-Wikipedia open-web canonicalization: lowercase host, strip fragment & tracking params.
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_QUERY_KEYS
        and not any(k.lower().startswith(p) for p in TRACKING_QUERY_PREFIXES)
    ]
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    netloc = host if not parsed.port else f"{host}:{parsed.port}"
    canonical = urlunparse(
        (
            parsed.scheme.lower(),
            netloc,
            path,
            "",
            urlencode(filtered_query, doseq=True),
            "",
        )
    )
    return CanonicalURL(url=canonical, domain=host, is_wikipedia=False)


def _hard_split(text: str, max_chars: int) -> list[str]:
    """Split an unpunctuated oversized text block on word boundaries."""
    words = text.split()
    pieces: list[str] = []
    buf = ""
    for word in words:
        if len(word) > max_chars:
            if buf:
                pieces.append(buf)
                buf = ""
            for i in range(0, len(word), max_chars):
                pieces.append(word[i : i + max_chars])
        elif buf and len(buf) + len(word) + 1 > max_chars:
            pieces.append(buf)
            buf = word
        else:
            buf = f"{buf} {word}".strip()
    if buf:
        pieces.append(buf)
    return pieces


def _overlap_tail(text: str, overlap_chars: int) -> str:
    """Return a clean sentence/word-aligned trailing overlap slice."""
    if overlap_chars <= 0 or len(text) <= overlap_chars:
        return ""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    if len(sentences) > 1 and len(sentences[-1]) <= overlap_chars + 40:
        return sentences[-1].strip()
    tail = text[-overlap_chars:].strip()
    space_idx = tail.find(" ")
    return tail[space_idx + 1 :].strip() if space_idx != -1 else tail


def chunk_article(
    *,
    sections: list[dict[str, Any]],
    fallback_text: str,
    max_chars: int = 750,
    overlap_chars: int = 120,
    min_chunk_chars: int = 40,
) -> list[PassageChunk]:
    """Deterministically chunk article sections with sentence overlap and hard-split fallback."""
    source_sections = sections or (
        [{"heading": "Overview", "text": fallback_text}] if fallback_text.strip() else []
    )
    raw_chunks: list[tuple[str, str]] = []

    for sec in source_sections:
        heading = str(sec.get("heading") or "Overview").strip()[:200]
        text = str(sec.get("text") or "").strip()
        if not text:
            continue
        paragraphs = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
        units: list[str] = []
        for para in paragraphs:
            if len(para) <= max_chars:
                units.append(para)
                continue
            for sent in re.split(r"(?<=[.!?])\s+", para):
                sent = sent.strip()
                if not sent:
                    continue
                if len(sent) > max_chars:
                    units.extend(_hard_split(sent, max_chars))
                else:
                    units.append(sent)

        current = ""
        for unit in units:
            if current and len(current) + len(unit) + 2 > max_chars:
                raw_chunks.append((heading, current))
                tail = _overlap_tail(current, overlap_chars)
                if tail and len(tail) + len(unit) + 1 <= max_chars:
                    current = f"{tail} {unit}".strip()
                else:
                    current = unit
            else:
                sep = "\n\n" if current else ""
                current = f"{current}{sep}{unit}".strip()

        if current:
            raw_chunks.append((heading, current))

    # Filter out tiny noise chunks unless filtering would leave zero chunks.
    filtered = [(h, c) for h, c in raw_chunks if len(c) >= min_chunk_chars]
    final_pairs = filtered if filtered else raw_chunks
    return [
        PassageChunk(chunk_index=i, section_title=heading, content=content)
        for i, (heading, content) in enumerate(final_pairs)
    ]


class ArticleIngestor:
    """Single-flight, redirect-reconciling article ingestor backed by PostgreSQL."""

    def __init__(
        self,
        db: DatabasePool,
        event_store: EventStore,
        web_client: WebToolClient,
        *,
        lease_seconds: float = 60.0,
        retry_cooldown_seconds: float = 60.0,
        resolve_host: Callable[[str], list[str]] | None = None,
        embedding_provider: EmbeddingProvider | None = None,
    ) -> None:
        self._db = db
        self._event_store = event_store
        self._web_client = web_client
        self._lease_seconds = lease_seconds
        self._retry_cooldown_seconds = retry_cooldown_seconds
        self._resolve_host = resolve_host
        self._embedder: EmbeddingProvider = embedding_provider or LocalHashedEmbeddingProvider()
        self._inflight: dict[str, asyncio.Event] = {}
        self._inflight_lock = asyncio.Lock()

    async def _get_or_create_event(self, key: str) -> asyncio.Event:
        async with self._inflight_lock:
            evt = self._inflight.get(key)
            if evt is None:
                evt = asyncio.Event()
                self._inflight[key] = evt
            return evt

    async def _release_event(self, key: str, evt: asyncio.Event) -> None:
        async with self._inflight_lock:
            evt.set()
            if self._inflight.get(key) is evt:
                self._inflight.pop(key, None)

    async def _lookup_by_url_or_alias(self, url: str) -> dict[str, Any] | None:
        async with self._db.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT a.article_id, a.canonical_url, a.title, a.is_wikipedia,
                       a.status, a.lease_expires_at, a.retry_after, a.error_message,
                       (SELECT COUNT(*) FROM passages p WHERE p.article_id = a.article_id)
                           AS passage_count
                FROM articles a
                WHERE a.canonical_url = $1
                   OR a.article_id = (
                       SELECT u.article_id FROM url_aliases u WHERE u.alias_url = $1
                   )
                LIMIT 1;
                """,
                url,
            )
        return dict(row) if row is not None else None

    async def _record_run_article(
        self,
        *,
        run_id: str,
        article_id: str,
        requested_url: str,
        resolution_mode: str,
        budget_charged: bool,
        error_detail: str | None = None,
    ) -> None:
        async with self._db.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO run_articles (
                    run_id, article_id, requested_url, resolution_mode,
                    budget_charged, error_detail
                )
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (run_id, article_id) DO NOTHING;
                """,
                run_id,
                article_id,
                requested_url,
                resolution_mode,
                budget_charged,
                error_detail,
            )

    async def ingest(
        self,
        *,
        run_id: str,
        requested_url: str,
        reserve_fetch: Callable[[], Awaitable[bool]] | None = None,
        on_fetch_failure: Callable[[], Awaitable[None]] | None = None,
    ) -> IngestionResult:
        """Ingest or reuse an article with single-flight deduplication and alias reconciliation."""
        try:
            canon = canonicalize_and_validate_url(requested_url, resolve_host=self._resolve_host)
        except URLPolicyError as exc:
            await self._event_store.append(
                run_id,
                "URL_POLICY_REJECTED",
                {"requested_url": requested_url, "code": exc.code, "reason": exc.message},
            )
            raise

        now = utc_now()
        existing = await self._lookup_by_url_or_alias(canon.url)
        if existing is not None:
            if existing["status"] == "READY":
                await self._record_run_article(
                    run_id=run_id,
                    article_id=str(existing["article_id"]),
                    requested_url=requested_url,
                    resolution_mode="REUSED_CACHE",
                    budget_charged=False,
                )
                await self._event_store.append(
                    run_id,
                    "ARTICLE_REUSED_CACHE",
                    {
                        "article_id": str(existing["article_id"]),
                        "canonical_url": str(existing["canonical_url"]),
                        "title": str(existing["title"] or ""),
                        "requested_url": requested_url,
                    },
                )
                return IngestionResult(
                    ok=True,
                    article_id=str(existing["article_id"]),
                    canonical_url=str(existing["canonical_url"]),
                    title=str(existing["title"] or ""),
                    is_wikipedia=bool(existing["is_wikipedia"]),
                    resolution_mode="REUSED_CACHE",
                    budget_charged=False,
                    passage_count=int(existing["passage_count"] or 0),
                )

            if (
                existing["status"] == "FAILED"
                and existing["retry_after"] is not None
                and existing["retry_after"] > now
            ):
                err_msg = str(existing["error_message"] or "Recent fetch failed (in cooldown).")
                await self._record_run_article(
                    run_id=run_id,
                    article_id=str(existing["article_id"]),
                    requested_url=requested_url,
                    resolution_mode="FAILED_FETCH",
                    budget_charged=False,
                    error_detail=err_msg,
                )
                await self._event_store.append(
                    run_id,
                    "ARTICLE_FETCH_FAILED",
                    {
                        "article_id": str(existing["article_id"]),
                        "canonical_url": str(existing["canonical_url"]),
                        "error": err_msg,
                        "cooldown_hit": True,
                    },
                )
                return IngestionResult(
                    ok=False,
                    article_id=str(existing["article_id"]),
                    canonical_url=str(existing["canonical_url"]),
                    title=str(existing["title"] or ""),
                    is_wikipedia=bool(existing["is_wikipedia"]),
                    resolution_mode="FAILED_FETCH",
                    budget_charged=False,
                    error=err_msg,
                )

        # Atomic DB claim for INGESTING lease.
        lease_until = now + timedelta(seconds=self._lease_seconds)
        candidate_article_id = new_id("art")
        is_leader = False
        claimed_article_id: str | None = None
        already_ready_row: dict[str, Any] | None = None
        is_new_row = False

        async with self._db.pool.acquire() as conn:
            async with conn.transaction():
                inserted = await conn.fetchrow(
                    """
                    INSERT INTO articles (
                        article_id, canonical_url, domain, is_wikipedia,
                        status, owner_run_id, lease_expires_at
                    )
                    VALUES ($1, $2, $3, $4, 'INGESTING', $5, $6)
                    ON CONFLICT (canonical_url) DO NOTHING
                    RETURNING article_id;
                    """,
                    candidate_article_id,
                    canon.url,
                    canon.domain,
                    canon.is_wikipedia,
                    run_id,
                    lease_until,
                )
                if inserted is not None:
                    is_leader = True
                    is_new_row = True
                    claimed_article_id = str(inserted["article_id"])
                else:
                    locked = await conn.fetchrow(
                        """
                        SELECT article_id, canonical_url, title, is_wikipedia, status,
                               lease_expires_at, retry_after, error_message
                        FROM articles
                        WHERE canonical_url = $1
                        FOR UPDATE;
                        """,
                        canon.url,
                    )
                    assert locked is not None
                    if locked["status"] == "READY":
                        already_ready_row = dict(locked)
                    elif locked["status"] == "INGESTING" and (
                        locked["lease_expires_at"] is None or locked["lease_expires_at"] > now
                    ):
                        is_leader = False
                    else:
                        # Take over expired INGESTING lease or retryable FAILED row.
                        await conn.execute(
                            """
                            UPDATE articles
                            SET status = 'INGESTING',
                                owner_run_id = $2,
                                lease_expires_at = $3,
                                error_message = NULL,
                                updated_at = NOW()
                            WHERE article_id = $1;
                            """,
                            locked["article_id"],
                            run_id,
                            lease_until,
                        )
                        is_leader = True
                        claimed_article_id = str(locked["article_id"])

        if already_ready_row is not None:
            art_id = str(already_ready_row["article_id"])
            async with self._db.pool.acquire() as conn:
                passage_count = int(
                    await conn.fetchval(
                        "SELECT COUNT(*) FROM passages WHERE article_id = $1;",
                        art_id,
                    )
                    or 0
                )
            await self._record_run_article(
                run_id=run_id,
                article_id=art_id,
                requested_url=requested_url,
                resolution_mode="REUSED_CACHE",
                budget_charged=False,
            )
            await self._event_store.append(
                run_id,
                "ARTICLE_REUSED_CACHE",
                {
                    "article_id": art_id,
                    "canonical_url": str(already_ready_row["canonical_url"]),
                    "title": str(already_ready_row["title"] or ""),
                    "requested_url": requested_url,
                },
            )
            return IngestionResult(
                ok=True,
                article_id=art_id,
                canonical_url=str(already_ready_row["canonical_url"]),
                title=str(already_ready_row["title"] or ""),
                is_wikipedia=bool(already_ready_row["is_wikipedia"]),
                resolution_mode="REUSED_CACHE",
                budget_charged=False,
                passage_count=passage_count,
            )

        if not is_leader:
            return await self._wait_for_single_flight(
                run_id=run_id,
                requested_url=requested_url,
                canonical_url=canon.url,
            )

        assert claimed_article_id is not None
        wait_event = await self._get_or_create_event(canon.url)
        try:
            # Reserve fetch budget BEFORE dispatching external I/O.
            if reserve_fetch is not None:
                allowed = await reserve_fetch()
                if not allowed:
                    async with self._db.pool.acquire() as conn:
                        if is_new_row:
                            await conn.execute(
                                "DELETE FROM articles WHERE article_id = $1;",
                                claimed_article_id,
                            )
                        else:
                            await conn.execute(
                                """
                                UPDATE articles
                                SET status = 'FAILED', lease_expires_at = NULL, updated_at = NOW()
                                WHERE article_id = $1;
                                """,
                                claimed_article_id,
                            )
                    return IngestionResult(
                        ok=False,
                        article_id=None,
                        canonical_url=canon.url,
                        title="",
                        is_wikipedia=canon.is_wikipedia,
                        resolution_mode="FAILED_FETCH",
                        budget_charged=False,
                        error="Fetch budget exhausted.",
                    )

            fetched = await self._web_client.fetch_webpage(canon.url)
            status_code = int(fetched.get("status_code") or 500)
            text = str(fetched.get("text") or "").strip()
            fetch_error = fetched.get("error")

            if fetch_error or status_code >= 400 or not text:
                err_msg = str(fetch_error or f"Fetch failed with status {status_code}.")
                retry_at = utc_now() + timedelta(seconds=self._retry_cooldown_seconds)
                async with self._db.pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE articles
                        SET status = 'FAILED',
                            failure_count = failure_count + 1,
                            retry_after = $2,
                            error_message = $3,
                            lease_expires_at = NULL,
                            updated_at = NOW()
                        WHERE article_id = $1;
                        """,
                        claimed_article_id,
                        retry_at,
                        err_msg,
                    )
                if on_fetch_failure is not None:
                    await on_fetch_failure()
                await self._record_run_article(
                    run_id=run_id,
                    article_id=claimed_article_id,
                    requested_url=requested_url,
                    resolution_mode="FAILED_FETCH",
                    budget_charged=False,
                    error_detail=err_msg,
                )
                await self._event_store.append(
                    run_id,
                    "ARTICLE_FETCH_FAILED",
                    {
                        "article_id": claimed_article_id,
                        "canonical_url": canon.url,
                        "status_code": status_code,
                        "error": err_msg,
                    },
                )
                return IngestionResult(
                    ok=False,
                    article_id=claimed_article_id,
                    canonical_url=canon.url,
                    title=str(fetched.get("title") or ""),
                    is_wikipedia=canon.is_wikipedia,
                    resolution_mode="FAILED_FETCH",
                    budget_charged=False,
                    error=err_msg,
                )

            # Reconcile redirect final_url (e.g. WW2 -> World_War_II).
            raw_final_url = str(fetched.get("final_url") or canon.url).strip()
            try:
                final_canon = canonicalize_and_validate_url(
                    raw_final_url, resolve_host=self._resolve_host
                )
            except URLPolicyError:
                final_canon = canon

            title = str(fetched.get("title") or final_canon.url).strip()
            sections = fetched.get("sections") or []
            chunks = chunk_article(sections=sections, fallback_text=text)
            chunk_vectors = await self._embedder.embed_texts(
                [f"{title} {c.section_title} {c.content}" for c in chunks]
            )
            content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            word_count = len(text.split())
            headings = [str(s.get("heading") or "Overview") for s in sections]

            final_article_id = claimed_article_id
            resolution_mode = "FETCHED_NEW"

            async with self._db.pool.acquire() as conn:
                async with conn.transaction():
                    if final_canon.url != canon.url:
                        existing_target = await conn.fetchrow(
                            "SELECT article_id, status FROM articles WHERE canonical_url = $1;",
                            final_canon.url,
                        )
                    else:
                        existing_target = None

                    if existing_target is not None and existing_target["status"] == "READY":
                        # Redirect pointed to an article already in the KB!
                        final_article_id = str(existing_target["article_id"])
                        resolution_mode = "REUSED_CACHE"
                        await conn.execute(
                            "DELETE FROM articles WHERE article_id = $1;",
                            claimed_article_id,
                        )
                        await self._upsert_aliases(
                            conn,
                            article_id=final_article_id,
                            final_canon=final_canon,
                            original_canon_url=canon.url,
                            requested_url=requested_url,
                        )
                    else:
                        if existing_target is not None:
                            await conn.execute(
                                "DELETE FROM articles WHERE article_id = $1;",
                                existing_target["article_id"],
                            )
                        await conn.execute(
                            """
                            UPDATE articles
                            SET canonical_url = $2,
                                domain = $3,
                                is_wikipedia = $4,
                                title = $5,
                                status = 'READY',
                                section_headings_json = $6::jsonb,
                                content_hash = $7,
                                raw_text = $8,
                                word_count = $9,
                                lease_expires_at = NULL,
                                error_message = NULL,
                                fetched_at = NOW(),
                                updated_at = NOW()
                            WHERE article_id = $1;
                            """,
                            claimed_article_id,
                            final_canon.url,
                            final_canon.domain,
                            final_canon.is_wikipedia,
                            title,
                            json.dumps(headings),
                            content_hash,
                            text,
                            word_count,
                        )
                        await self._upsert_aliases(
                            conn,
                            article_id=claimed_article_id,
                            final_canon=final_canon,
                            original_canon_url=canon.url,
                            requested_url=requested_url,
                        )
                        await conn.execute(
                            "DELETE FROM passages WHERE article_id = $1;",
                            claimed_article_id,
                        )
                        for chunk, vec in zip(chunks, chunk_vectors, strict=True):
                            await conn.execute(
                                """
                                INSERT INTO passages (
                                    passage_id, article_id, chunk_index, section_title,
                                    content, embedding
                                )
                                VALUES ($1, $2, $3, $4, $5, $6::vector);
                                """,
                                new_id("pas"),
                                claimed_article_id,
                                chunk.chunk_index,
                                chunk.section_title,
                                chunk.content,
                                format_pgvector(vec),
                            )

            await self._record_run_article(
                run_id=run_id,
                article_id=final_article_id,
                requested_url=requested_url,
                resolution_mode=resolution_mode,
                budget_charged=True,
            )
            await self._event_store.append(
                run_id,
                "ARTICLE_INGESTED",
                {
                    "article_id": final_article_id,
                    "canonical_url": final_canon.url,
                    "title": title,
                    "is_wikipedia": final_canon.is_wikipedia,
                    "passage_count": len(chunks),
                    "resolution_mode": resolution_mode,
                },
            )
            return IngestionResult(
                ok=True,
                article_id=final_article_id,
                canonical_url=final_canon.url,
                title=title,
                is_wikipedia=final_canon.is_wikipedia,
                resolution_mode=resolution_mode,
                budget_charged=True,
                passage_count=len(chunks),
            )
        finally:
            await self._release_event(canon.url, wait_event)

    async def _upsert_aliases(
        self,
        conn: Any,
        *,
        article_id: str,
        final_canon: CanonicalURL,
        original_canon_url: str,
        requested_url: str,
    ) -> None:
        aliases: list[tuple[str, str]] = [(final_canon.url, "CANONICAL")]
        if original_canon_url != final_canon.url:
            aliases.append((original_canon_url, "REDIRECT"))
        if requested_url.strip() not in {final_canon.url, original_canon_url}:
            alias_type = "MOBILE" if "en.m.wikipedia.org" in requested_url else "REQUESTED"
            aliases.append((requested_url.strip(), alias_type))
        if final_canon.is_wikipedia:
            mobile_url = final_canon.url.replace(
                "https://en.wikipedia.org/", "https://en.m.wikipedia.org/", 1
            )
            aliases.append((mobile_url, "MOBILE"))

        for alias_url, alias_type in aliases:
            await conn.execute(
                """
                INSERT INTO url_aliases (alias_url, article_id, alias_type)
                VALUES ($1, $2, $3)
                ON CONFLICT (alias_url) DO UPDATE
                SET article_id = EXCLUDED.article_id,
                    alias_type = EXCLUDED.alias_type;
                """,
                alias_url,
                article_id,
                alias_type,
            )

    async def _wait_for_single_flight(
        self,
        *,
        run_id: str,
        requested_url: str,
        canonical_url: str,
    ) -> IngestionResult:
        wait_event = await self._get_or_create_event(canonical_url)
        try:
            await asyncio.wait_for(wait_event.wait(), timeout=self._lease_seconds)
        except TimeoutError:
            pass

        resolved = await self._lookup_by_url_or_alias(canonical_url)
        if resolved is not None and resolved["status"] == "READY":
            art_id = str(resolved["article_id"])
            await self._record_run_article(
                run_id=run_id,
                article_id=art_id,
                requested_url=requested_url,
                resolution_mode="WAITED_SINGLEFLIGHT",
                budget_charged=False,
            )
            await self._event_store.append(
                run_id,
                "ARTICLE_WAITED_SINGLEFLIGHT",
                {
                    "article_id": art_id,
                    "canonical_url": str(resolved["canonical_url"]),
                    "title": str(resolved["title"] or ""),
                },
            )
            return IngestionResult(
                ok=True,
                article_id=art_id,
                canonical_url=str(resolved["canonical_url"]),
                title=str(resolved["title"] or ""),
                is_wikipedia=bool(resolved["is_wikipedia"]),
                resolution_mode="WAITED_SINGLEFLIGHT",
                budget_charged=False,
                passage_count=int(resolved["passage_count"] or 0),
            )

        err_msg = str(
            (resolved or {}).get("error_message") or "Concurrent ingestion did not succeed."
        )
        art_id_opt = str(resolved["article_id"]) if resolved is not None else None
        if art_id_opt is not None:
            await self._record_run_article(
                run_id=run_id,
                article_id=art_id_opt,
                requested_url=requested_url,
                resolution_mode="FAILED_FETCH",
                budget_charged=False,
                error_detail=err_msg,
            )
        return IngestionResult(
            ok=False,
            article_id=art_id_opt,
            canonical_url=canonical_url,
            title=str((resolved or {}).get("title") or ""),
            is_wikipedia=bool((resolved or {}).get("is_wikipedia", True)),
            resolution_mode="FAILED_FETCH",
            budget_charged=False,
            error=err_msg,
        )
