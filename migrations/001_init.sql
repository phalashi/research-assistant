-- Phase 1 initial schema: Exact 9-table PostgreSQL 16 DDL + native tsvector GIN index

CREATE TABLE IF NOT EXISTS research_runs (
    run_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    request_hash TEXT NOT NULL,
    question TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'QUEUED'
        CHECK (status IN ('QUEUED', 'RUNNING', 'COMPLETED', 'COMPLETED_WITH_GAPS', 'FAILED')),
    searches_used SMALLINT NOT NULL DEFAULT 0
        CHECK (searches_used BETWEEN 0 AND 3),
    fetches_used SMALLINT NOT NULL DEFAULT 0
        CHECK (fetches_used BETWEEN 0 AND 3),
    fetch_failures SMALLINT NOT NULL DEFAULT 0
        CHECK (fetch_failures BETWEEN 0 AND 3),
    turns_used SMALLINT NOT NULL DEFAULT 0
        CHECK (turns_used BETWEEN 0 AND 8),
    llm_model TEXT NOT NULL DEFAULT '',
    answer_json JSONB,
    assessment_json JSONB,
    error_json JSONB,
    callback_url TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_research_runs_status_created
    ON research_runs (status, created_at);

-- 1:0..1 relationship with research_runs (ON DELETE SET NULL), strictly 2 global slots
CREATE TABLE IF NOT EXISTS execution_slots (
    slot_id SMALLINT PRIMARY KEY CHECK (slot_id IN (1, 2)),
    run_id TEXT UNIQUE REFERENCES research_runs (run_id) ON DELETE SET NULL,
    worker_id TEXT,
    claimed_at TIMESTAMPTZ,
    heartbeat_at TIMESTAMPTZ,
    lease_expires_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_execution_slots_lease
    ON execution_slots (lease_expires_at)
    WHERE run_id IS NOT NULL;

INSERT INTO execution_slots (slot_id) VALUES (1), (2)
ON CONFLICT (slot_id) DO NOTHING;

-- Shared persistent article collection (starts empty)
CREATE TABLE IF NOT EXISTS articles (
    article_id TEXT PRIMARY KEY,
    canonical_url TEXT NOT NULL UNIQUE,
    domain TEXT NOT NULL DEFAULT 'en.wikipedia.org',
    is_wikipedia BOOLEAN NOT NULL DEFAULT TRUE,
    title TEXT,
    status TEXT NOT NULL CHECK (status IN ('INGESTING', 'READY', 'FAILED')),
    section_headings_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    content_hash TEXT,
    raw_text TEXT,
    word_count INTEGER NOT NULL DEFAULT 0,
    owner_run_id TEXT REFERENCES research_runs (run_id) ON DELETE SET NULL,
    lease_expires_at TIMESTAMPTZ,
    failure_count SMALLINT NOT NULL DEFAULT 0,
    retry_after TIMESTAMPTZ,
    error_message TEXT,
    fetched_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_articles_status
    ON articles (status);

-- 1:0..N relationship: articles -> url_aliases (ON DELETE CASCADE)
CREATE TABLE IF NOT EXISTS url_aliases (
    alias_url TEXT PRIMARY KEY,
    article_id TEXT NOT NULL REFERENCES articles (article_id) ON DELETE CASCADE,
    alias_type TEXT NOT NULL DEFAULT 'REDIRECT'
        CHECK (alias_type IN ('CANONICAL', 'REDIRECT', 'MOBILE', 'REQUESTED')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_url_aliases_article
    ON url_aliases (article_id);

-- 1:0..N relationship: articles -> passages (ON DELETE CASCADE)
-- Native PostgreSQL full-text search via generated stored tsvector + GIN index
CREATE TABLE IF NOT EXISTS passages (
    passage_id TEXT PRIMARY KEY,
    article_id TEXT NOT NULL REFERENCES articles (article_id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    section_title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    tsv TSVECTOR GENERATED ALWAYS AS (
        setweight(to_tsvector('english', COALESCE(section_title, '')), 'A')
        || setweight(to_tsvector('english', COALESCE(content, '')), 'B')
    ) STORED,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (article_id, chunk_index)
);

CREATE INDEX IF NOT EXISTS idx_passages_article
    ON passages (article_id);

CREATE INDEX IF NOT EXISTS idx_passages_tsv
    ON passages USING GIN (tsv);

-- 1:0..3 relationship: research_runs -> run_searches (ON DELETE CASCADE)
-- Cardinality 0..3 enforced at DB level via search_ordinal CHECK + UNIQUE
CREATE TABLE IF NOT EXISTS run_searches (
    search_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES research_runs (run_id) ON DELETE CASCADE,
    search_ordinal SMALLINT NOT NULL CHECK (search_ordinal BETWEEN 1 AND 3),
    turn_number SMALLINT NOT NULL DEFAULT 1,
    query TEXT NOT NULL,
    results_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    result_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'OK',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, search_ordinal)
);

CREATE INDEX IF NOT EXISTS idx_run_searches_run
    ON run_searches (run_id, search_ordinal);

-- M:N composite relationship: research_runs <-> articles
CREATE TABLE IF NOT EXISTS run_articles (
    run_id TEXT NOT NULL REFERENCES research_runs (run_id) ON DELETE CASCADE,
    article_id TEXT NOT NULL REFERENCES articles (article_id) ON DELETE CASCADE,
    requested_url TEXT NOT NULL,
    resolution_mode TEXT NOT NULL CHECK (
        resolution_mode IN (
            'FETCHED_NEW',
            'REUSED_CACHE',
            'WAITED_SINGLEFLIGHT',
            'FAILED_FETCH'
        )
    ),
    budget_charged BOOLEAN NOT NULL DEFAULT FALSE,
    error_detail TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (run_id, article_id)
);

CREATE INDEX IF NOT EXISTS idx_run_articles_run
    ON run_articles (run_id, created_at);

-- 1:1..N relationship: research_runs -> run_events (ON DELETE CASCADE)
-- Unified append-only timeline powering SSE (Last-Event-ID) AND agent debugging (LLM_TURN)
CREATE TABLE IF NOT EXISTS run_events (
    seq_id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES research_runs (run_id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_run_events_run_seq
    ON run_events (run_id, seq_id);

-- 1:0..1 relationship: research_runs -> notification_outbox (UNIQUE run_id)
CREATE TABLE IF NOT EXISTS notification_outbox (
    notification_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL UNIQUE REFERENCES research_runs (run_id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL UNIQUE,
    target_url TEXT NOT NULL,
    payload_json JSONB NOT NULL,
    signature_header TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'RETRYING', 'DELIVERING', 'DELIVERED', 'FAILED')),
    attempt_count SMALLINT NOT NULL DEFAULT 0,
    max_attempts SMALLINT NOT NULL DEFAULT 5,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_http_status INTEGER,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    delivered_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_notification_outbox_due
    ON notification_outbox (status, next_attempt_at);
