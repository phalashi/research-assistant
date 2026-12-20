from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # PostgreSQL 16
    DATABASE_URL: str = "postgresql://postgres:postgres@localhost:5432/research_assistant"
    RESET_DB_ON_STARTUP: bool = False
    DB_POOL_MIN_SIZE: int = 2
    DB_POOL_MAX_SIZE: int = 10

    # Swappable OpenAI-compatible LLM provider
    LLM_BASE_URL: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    LLM_API_KEY: str | None = None
    LLM_MODEL: str = "gemini-2.5-flash"
    LLM_FALLBACK_BASE_URL: str | None = None
    LLM_FALLBACK_API_KEY: str | None = None
    LLM_FALLBACK_MODEL: str | None = None
    LLM_RPM_LIMIT: int = 10

    # Optional OpenAI-compatible embeddings (defaults to local 384-dim hashed vectors for pgvector)
    EMBEDDING_BASE_URL: str | None = None
    EMBEDDING_API_KEY: str | None = None
    EMBEDDING_MODEL: str | None = None

    # Tavily Search & Extract
    TAVILY_API_KEY: str | None = None

    # Budget policy
    REFUND_FAILED_FETCHES: bool = True
    MAX_TURNS: int = 8
    MAX_SEARCHES_PER_RUN: int = 3
    MAX_FETCHES_PER_RUN: int = 3
    MAX_FETCH_FAILURES_PER_RUN: int = 3

    # Webhooks & security
    DEFAULT_WEBHOOK_URL: str = "http://127.0.0.1:8000/_webhook-receiver"
    WEBHOOK_HMAC_SECRET: str = "dev-hmac-secret-change-me"
    ALLOW_LOCAL_CALLBACK: bool = True

    # Operational limits & intervals (overridable in tests)
    ENABLE_BACKGROUND_WORKERS: bool = True
    MAX_QUEUE_DEPTH: int = 50
    QUEUE_FULL_RETRY_AFTER_SEC: int = 5
    SSE_KEEPALIVE_SEC: float = 15.0
    SLOT_HEARTBEAT_SEC: float = 10.0
    SLOT_LEASE_SEC: float = 30.0
    SCHEDULER_POLL_INTERVAL_SEC: float = 0.2
    OUTBOX_POLL_INTERVAL_SEC: float = 0.25
    OUTBOX_BACKOFF_SECONDS: tuple[float, ...] = (2.0, 4.0, 8.0, 12.0)
    OUTBOX_DELIVERING_TIMEOUT_SEC: float = 60.0
    RUN_TIMEOUT_SEC: float = 120.0
    SOFT_DEADLINE_BUFFER_SEC: float = 25.0

    # Optional hosted demo guardrails & deep prompt debugging
    DEMO_ACCESS_CODE: str | None = None
    DEBUG_CAPTURE_PROMPTS: bool = False
