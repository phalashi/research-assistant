---
title: Research Assistant
emoji: 🔎
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
pinned: false
---

# Research Assistant

An evidence-grounded, continuous-chat **Research Assistant** built with **FastAPI**, **PostgreSQL 16** (`asyncpg`, native `tsvector` GIN full-text search, `FOR UPDATE SKIP LOCKED`), the official **`mcp` Python SDK (`stdio`)**, **Server-Sent Events (SSE)**, and a **transactional HMAC webhook outbox**.

Starts with an empty article collection, prefers **English Wikipedia** while allowing credible open-web fallback for gaps, audits every AI answer with an independent deterministic **Research Assessment Engine**, and supports multi-turn continuous chat (`session_id`) with a **+ New Chat** toggle.

---

## Architecture Highlights (HLD & LLD)

- **Exact 9-Table PostgreSQL 16 Schema** (`migrations/001_init.sql` + `002_sessions.sql`):
  - `execution_slots` (2 pre-seeded rows, `1:0..1` `ON DELETE SET NULL`, `FOR UPDATE SKIP LOCKED` + heartbeat/lease reaper)
  - `research_runs` (`request_id UNIQUE` + `request_hash` for Stripe-style idempotency, nullable `session_id` for continuous chat, `CHECK` bounds `searches_used 0..3`, `fetches_used 0..3`, `fetch_failures 0..3`, `turns_used 0..8`, `answer_json`, `assessment_json`)
  - `articles` (`canonical_url UNIQUE`, `INGESTING | READY | FAILED`, `lease_expires_at`, `retry_after`)
  - `url_aliases` (`1:0..N`, redirect & mobile reconciliation)
  - `passages` (`1:0..N`, native Postgres `tsvector GENERATED ALWAYS AS (...) STORED` + GIN index)
  - `run_searches` (`1:0..3` enforced by `search_ordinal CHECK 1..3`)
  - `run_articles` (`M:N` composite PK `(run_id, article_id)`)
  - `run_events` (`1:1..N`, `BIGSERIAL`, powers SSE `Last-Event-ID` replay + unified Debug Inspector)
  - `notification_outbox` (`1:0..1`, `UNIQUE(run_id)`, committed atomically with run completion & slot release)
- **Domain-Agnostic MCP Web Server** (`mcp_servers/web_tools_server.py`): `web_search` (Tavily + free MediaWiki fallback) and `fetch_webpage` (MediaWiki API for Wikipedia + `httpx`/BeautifulSoup + Tavily Extract fallback).
- **Single-Flight `ArticleIngestor`** (`app/knowledge/ingestor.py`): SSRF validation, URL canonicalization, blocking all 8 Wikipedia non-article namespaces (`Talk:`, `Special:`, `Category:`, `File:`, `Help:`, `Template:`, `Portal:`, `Wikipedia:`), redirect reconciliation, and `asyncio.Event` + DB lease deduplication.
- **Swappable `.env` LLM Client** (`app/engine/llm.py`): raw `httpx` OpenAI-compatible client supporting **Groq**, **OpenRouter**, **Google AI Studio (Gemini)**, **NVIDIA NIM**, **OpenAI**, and local **Ollama** via 3 `.env` lines, with RPM throttling, `429` backoff, and automatic fallback provider failover.
- **Deterministic Research Assessment ("Our Own Thought Process")** (`app/assessment.py`): independently verifies numeric/date figures in claims (`UNSUPPORTED_FIGURE`), scores lexical support (`strong | partial | weak`), tracks source diversity, detects uncovered question terms, and flags LLM overconfidence.

---

## Quickstart (Docker Compose — Recommended)

```bash
cp .env.example .env
# Add your TAVILY_API_KEY and a free LLM_API_KEY (e.g. Groq: https://console.groq.com/keys)
docker compose up --build
```

Open **http://localhost:8000** in your browser.

### Free No-Credit-Card `.env` Example (Groq + Tavily)
```env
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_API_KEY=gsk_your_key_here
LLM_MODEL=qwen/qwen3.8-27b
LLM_FALLBACK_BASE_URL=https://api.groq.com/openai/v1
LLM_FALLBACK_API_KEY=gsk_your_key_here
LLM_FALLBACK_MODEL=openai/gpt-oss-20b
TAVILY_API_KEY=tvly-your_key_here
```

---

## Local Development (Without Running App in Docker)

```bash
docker compose up -d postgres --wait
uv venv
uv pip install -e ".[dev]"
uvicorn app.main:app --reload --port 8000
```

### Resetting the Database
- **Programmatically on every server startup**: set `RESET_DB_ON_STARTUP=true` in `.env`.
- **One-off CLI reset**: `python scripts/reset_db.py`
- **Full Docker volume reset**: `docker compose down -v`

---

## Debugging, Testing & Sharing

```bash
# Run full test suite (requires research_assistant_test DB)
pytest -v

# Lint & format check
ruff check .
ruff format --check .

# Inspect & replay any recorded run offline from Postgres
python scripts/replay_run.py <run_id>

# Build a clean shareable .zip (excludes .env, .venv, .git, caches)
python scripts/make_release.py
```

### Free Cloud Hosting (Render + Neon)
1. Create a free PostgreSQL database at [neon.tech](https://neon.tech) and copy its `DATABASE_URL`.
2. Deploy this repo as a **Render Free Web Service** using `render.yaml` (single worker, Docker runtime).
3. Set `DATABASE_URL`, `LLM_API_KEY`, `TAVILY_API_KEY`, and `DEMO_ACCESS_CODE` in the Render dashboard so strangers cannot drain your free API quotas.
