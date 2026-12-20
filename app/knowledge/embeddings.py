from __future__ import annotations

import hashlib
import logging
import math
import re
from typing import Any, Protocol

import httpx

from app.core.config import Settings

logger = logging.getLogger(__name__)

EMBEDDING_DIM = 384
_WORD_RE = re.compile(r"[a-z0-9]+")


def format_pgvector(vec: list[float]) -> str:
    """Format a Python float list as a pgvector SQL literal (`[0.123,-0.456,...]`)."""
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"


class EmbeddingProvider(Protocol):
    """Swappable dense embedding interface for pgvector hybrid retrieval."""

    @property
    def dim(self) -> int: ...

    async def embed_texts(self, texts: list[str]) -> list[list[float]]: ...

    async def embed_query(self, text: str) -> list[float]: ...


class LocalHashedEmbeddingProvider:
    """Zero-dependency, deterministic 384-dim feature-hashed embedding provider.

    Combines word unigrams, word bigrams, and character trigrams into an L2-normalized
    dense vector so pgvector HNSW cosine search works offline with zero API keys while
    capturing morphological variants and typos alongside PostgreSQL FTS.
    """

    def __init__(self, dim: int = EMBEDDING_DIM) -> None:
        self._dim = dim

    @property
    def dim(self) -> int:
        return self._dim

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self._dim
        words = _WORD_RE.findall(text.lower())
        if not words:
            return vec

        features: list[tuple[str, float]] = []
        for idx, word in enumerate(words):
            features.append((f"w:{word}", 2.0))
            if idx + 1 < len(words):
                features.append((f"b:{word}_{words[idx + 1]}", 1.5))
            if len(word) >= 4:
                padded = f"^{word}$"
                for i in range(len(padded) - 2):
                    features.append((f"c:{padded[i : i + 3]}", 1.1))

        for feat, weight in features:
            digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
            bucket = int.from_bytes(digest[:4], "little") % self._dim
            sign = 1.0 if (digest[4] & 1) == 0 else -1.0
            vec[bucket] += sign * weight

        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            inv = 1.0 / norm
            vec = [v * inv for v in vec]
        return vec

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._embed_one(text)


class OpenAICompatEmbeddingProvider:
    """Optional OpenAI-compatible `/embeddings` provider with automatic local fallback."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        dim: int = EMBEDDING_DIM,
        timeout_sec: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._model = model
        self._dim = dim
        self._timeout_sec = timeout_sec
        self._external_client = http_client
        self._fallback = LocalHashedEmbeddingProvider(dim=dim)

    @property
    def dim(self) -> int:
        return self._dim

    def _fit_dim(self, raw_vec: list[float]) -> list[float]:
        if len(raw_vec) == self._dim:
            vec = list(raw_vec)
        elif len(raw_vec) > self._dim:
            vec = list(raw_vec[: self._dim])
        else:
            vec = [*raw_vec, *([0.0] * (self._dim - len(raw_vec)))]
        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            vec = [v / norm for v in vec]
        return vec

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        url = f"{self._base_url}/embeddings"
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        payload: dict[str, Any] = {"model": self._model, "input": texts}

        async def _send(client: httpx.AsyncClient) -> list[list[float]]:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json().get("data") or []
            ordered = sorted(data, key=lambda item: int(item.get("index", 0)))
            if len(ordered) != len(texts):
                raise ValueError("Embedding count mismatch.")
            return [self._fit_dim([float(x) for x in item["embedding"]]) for item in ordered]

        try:
            if self._external_client is not None:
                return await _send(self._external_client)
            async with httpx.AsyncClient(timeout=self._timeout_sec) as own:
                return await _send(own)
        except Exception as exc:
            logger.warning("Remote embeddings failed (%s); falling back to local vectors.", exc)
            return await self._fallback.embed_texts(texts)

    async def embed_query(self, text: str) -> list[float]:
        vecs = await self.embed_texts([text])
        return vecs[0] if vecs else [0.0] * self._dim


def build_embedding_provider(settings: Settings) -> EmbeddingProvider:
    """Create the configured embedding provider (OpenAI-compatible or local hashed)."""
    if settings.EMBEDDING_BASE_URL and settings.EMBEDDING_API_KEY and settings.EMBEDDING_MODEL:
        return OpenAICompatEmbeddingProvider(
            base_url=settings.EMBEDDING_BASE_URL,
            api_key=settings.EMBEDDING_API_KEY,
            model=settings.EMBEDDING_MODEL,
        )
    return LocalHashedEmbeddingProvider()
