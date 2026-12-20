-- Phase 3 migration: multi-turn continuous chat sessions on research_runs

ALTER TABLE research_runs
    ADD COLUMN IF NOT EXISTS session_id TEXT;

CREATE INDEX IF NOT EXISTS idx_research_runs_session_created
    ON research_runs (session_id, created_at)
    WHERE session_id IS NOT NULL;
