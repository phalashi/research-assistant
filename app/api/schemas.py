from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class CreateRunRequest(BaseModel):
    request_id: str | None = Field(default=None, min_length=1, max_length=200)
    session_id: str | None = Field(default=None, min_length=1, max_length=120)
    question: str = Field(min_length=3, max_length=2000)
    callback_url: str | None = Field(default=None, max_length=2048)


class RunLinks(BaseModel):
    status_url: str
    events_url: str


class CreateRunResponse(BaseModel):
    run_id: str
    request_id: str
    session_id: str | None = None
    status: str
    replayed: bool = False
    links: RunLinks


class RunBudgets(BaseModel):
    searches_used: int
    searches_max: int = 3
    fetches_used: int
    fetches_max: int = 3
    fetch_failures: int
    fetch_failures_max: int = 3
    turns_used: int
    turns_max: int = 8


class RunSearchItem(BaseModel):
    search_id: str
    search_ordinal: int
    turn_number: int
    query: str
    result_count: int
    status: str
    created_at: str


class RunArticleItem(BaseModel):
    article_id: str
    requested_url: str
    canonical_url: str | None = None
    title: str | None = None
    is_wikipedia: bool = True
    resolution_mode: str
    budget_charged: bool
    error_detail: str | None = None
    created_at: str


class NotificationSummary(BaseModel):
    notification_id: str
    idempotency_key: str
    target_url: str
    status: str
    attempt_count: int
    max_attempts: int
    next_attempt_at: str | None = None
    last_http_status: int | None = None
    last_error: str | None = None
    delivered_at: str | None = None


class RunDetailResponse(BaseModel):
    run_id: str
    request_id: str
    session_id: str | None = None
    question: str
    status: str
    budgets: RunBudgets
    llm_model: str
    answer: dict[str, Any] | None = None
    assessment: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    callback_url: str
    searches: list[RunSearchItem] = Field(default_factory=list)
    articles: list[RunArticleItem] = Field(default_factory=list)
    notification: NotificationSummary | None = None
    created_at: str
    started_at: str | None = None
    completed_at: str | None = None
    updated_at: str


class RunSummaryItem(BaseModel):
    run_id: str
    request_id: str
    session_id: str | None = None
    question: str
    status: str
    searches_used: int
    fetches_used: int
    fetch_failures: int
    turns_used: int
    notification_status: str | None = None
    created_at: str
    completed_at: str | None = None


class RunListResponse(BaseModel):
    runs: list[RunSummaryItem]


class KBArticleItem(BaseModel):
    article_id: str
    canonical_url: str
    domain: str
    is_wikipedia: bool
    title: str | None = None
    status: str
    word_count: int
    alias_count: int
    passage_count: int
    fetched_at: str | None = None
    updated_at: str


class KBArticleListResponse(BaseModel):
    articles: list[KBArticleItem]


class ExecutionSlotItem(BaseModel):
    slot_id: int
    run_id: str | None = None
    worker_id: str | None = None
    claimed_at: str | None = None
    heartbeat_at: str | None = None
    lease_expires_at: str | None = None


class SlotListResponse(BaseModel):
    slots: list[ExecutionSlotItem]


class HealthResponse(BaseModel):
    status: str
    database: str
    active_slots: int
    queued_runs: int
    kb_ready_articles: int
