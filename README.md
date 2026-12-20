# Research Assistant

[![Live Demo](https://img.shields.io/badge/Live%20Demo-Render%20%2B%20Neon-4f8cff?style=flat-square)](https://research-assistant-mkwk.onrender.com)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776ab?style=flat-square)](https://www.python.org/)
[![PostgreSQL 16 + pgvector](https://img.shields.io/badge/PostgreSQL-16%20%2B%20pgvector-336791?style=flat-square)](https://github.com/pgvector/pgvector)
[![Tests](https://img.shields.io/badge/pytest-42%20passed-22c55e?style=flat-square)](#testing--verification)

An evidence-grounded, continuous-chat **Research Assistant** built with **FastAPI**, **PostgreSQL 16 + `pgvector`** (`asyncpg`, hybrid `tsvector` + HNSW cosine Reciprocal Rank Fusion, `FOR UPDATE SKIP LOCKED`), the official **`mcp` Python SDK (`stdio`)**, **Server-Sent Events (SSE)**, and a **transactional HMAC webhook outbox** — with zero third-party agent frameworks (no LangChain / LangGraph / CrewAI).

> **Live Demo**: https://research-assistant-mkwk.onrender.com  
> *(Hosted on Render's free tier + Neon Postgres 16; first load after 15 min idle takes ~30–45s to wake up.)*  
> **Presenter Guide**: See [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md) for a step-by-step live walkthrough covering every feature, test case, and UI option.

---

## Table of Contents

1. [Problem Statement & Requirements Coverage](#1-problem-statement--requirements-coverage)
2. [High-Level Design (HLD)](#2-high-level-design-hld)
3. [Low-Level Design (LLD) — 9-Table PostgreSQL Schema](#3-low-level-design-lld--9-table-postgresql-schema)
4. [Agent Architecture: Prompt vs. Code & MCP Separation](#4-agent-architecture-prompt-vs-code--mcp-separation)
5. [Independent Research Assessment ("Our Own Thought Process")](#5-independent-research-assessment-our-own-thought-process)
6. [Hybrid Retrieval (`tsvector` + `pgvector` HNSW RRF)](#6-hybrid-retrieval-tsvector--pgvector-hnsw-rrf)
7. [Debugging & Observability](#7-debugging--observability)
8. [API Reference](#8-api-reference)
9. [Quickstart & Local Development](#9-quickstart--local-development)
10. [Swapping LLM & Embedding Providers (`.env`)](#10-swapping-llm--embedding-providers-env)
11. [Testing & Verification](#11-testing--verification)
12. [Free Cloud Deployment (Render + Neon)](#12-free-cloud-deployment-render--neon)

---

## 1. Problem Statement & Requirements Coverage

Build an assistant that accepts a research question with a unique request ID, starts with an empty article collection, decides which English Wikipedia (and credible open-web fallback) articles to read, persists searchable passages, adapts its investigation, answers strictly with verified citations and gaps, streams live progress to a browser UI, and notifies an external webhook receiver reliably.

### Functional Requirements (FR1–FR6)

| ID | Requirement | Implementation |
|---|---|---|
| **FR1** | Accept research questions with unique `request_id` | `POST /v1/runs` (`app/api/routes_runs.py`) with `UNIQUE(request_id)` + SHA-256 `request_hash` for Stripe-style idempotency (`200` + `Idempotent-Replayed: true` on identical retry; `409 Conflict` on payload mismatch). |
| **FR2** | Discover, fetch, extract & persist searchable passages | Domain-agnostic MCP server (`mcp_servers/web_tools_server.py`) + `ArticleIngestor` (`app/knowledge/ingestor.py`) storing canonical articles, aliases, overlapping chunks, `tsvector`, and 384-dim `pgvector` embeddings. Starts empty. |
| **FR3** | Adapt investigation & reuse collection | Bounded multi-turn loop (`max_turns = 8`, `app/engine/orchestrator.py`), free KB `retrieve_passages`, auto-returned `lead_passage`, exposed KB titles in Runtime State, and continuous multi-turn chat (`session_id` + `+ New Chat`). |
| **FR4** | Answer with evidence & identify gaps | LLM may only cite run-scoped `P#` handles; `CitationVerifier` (`app/engine/verifier.py`) verifies handles (1 repair turn + deterministic degrade) and hydrates canonical metadata strictly from Postgres. Independent audit in `app/assessment.py`. |
| **FR5** | Live browser progress view | Simplex SSE (`GET /v1/runs/{id}/events`) with `Last-Event-ID` replay + 15s keep-alive powering `app/ui/` (live spinner/timer, search/ingest/cache/rate-limit chips, Verified Answer, System Assessment, Recent Chats, Slots, KB Browser, Debug Inspector). |
| **FR6** | Reliable external webhook notification | Transactional `notification_outbox` committed atomically with run completion/timeout + slot release (`app/notifications/outbox.py`), HMAC-SHA256 signing, `Idempotency-Key: run_<id>`, async retries (`2s/4s/8s/12s`, max 5), stale `DELIVERING` recovery, built-in `/_webhook-receiver`. |

### Non-Functional Requirements (NFR1–NFR4)

| ID | Requirement | Implementation |
|---|---|---|
| **NFR1** | Stay responsive under load (max 2 active runs) | Pre-seeded 2-row `execution_slots` table (`CHECK (slot_id IN (1, 2))`) claimed via `SELECT ... FOR UPDATE SKIP LOCKED` (`app/engine/scheduler.py`), 10s heartbeats, 30s leases, stale-slot reaper, `MAX_QUEUE_DEPTH = 50` (`429 Retry-After`). |
| **NFR2** | Handle repeated submissions & overlapping ingestion | `UNIQUE(request_id)` for runs; 3-layer ingestion dedup (`url_aliases` + `articles.canonical_url UNIQUE` with `INGESTING` lease + in-process `asyncio.Event` single-flight waiter) + redirect reconciliation (`WW2` → `World_War_II`). |
| **NFR3** | Bound research (≤3 searches, ≤3 fetches) | Enforced at **3 layers**: DB `CHECK` constraints (`0..3`), atomic pre-I/O SQL reservation (`app/engine/budget.py`), and dynamic tool pruning from the LLM schema list once remaining budget hits `0`. Cache hits are free; failed fetches refund fetch budget up to `fetch_failures <= 3`. |
| **NFR4** | Handle source failures gracefully | Failed fetches persist `articles.status = 'FAILED'` with `retry_after` cooldown, emit `ARTICLE_FETCH_FAILED` SSE events, return structured errors so the run continues with remaining evidence, and record failures in `assessment.process_health` & `system_gaps`. |

---

## 2. High-Level Design (HLD)

```mermaid
flowchart LR
    UI["Browser UI (app/ui/)<br/>Continuous Chat + SSE + Debug"] -->|POST /v1/runs| API["FastAPI API Layer<br/>Idempotency + SSRF + SSE"]
    API -->|EventSource + Last-Event-ID| UI

    API -->|QUEUED + RUN_CREATED| PG[("PostgreSQL 16 + pgvector<br/>9 Tables + tsvector GIN + HNSW")]
    SCHED["ExecutionSlotScheduler<br/>Max 2 Slots (SKIP LOCKED)<br/>10s Heartbeat / 30s Lease"] -->|Claim Slot & Run| PG
    SCHED --> ORCH["ResearchOrchestrator<br/>Max 8 Turns + Soft Deadline"]

    ORCH <-->|OpenAI-Compat HTTP<br/>Fast 429 Failover| LLM["Swappable LLM<br/>(Groq / Gemini / OpenRouter / Ollama)"]
    ORCH --> TOOLS["ParallelToolExecutor<br/>Semaphore(3) + AtomicBudgetGuard"]

    TOOLS --> INGEST["ArticleIngestor<br/>SingleFlight + Redirects + Chunker"]
    TOOLS --> RET["PassageRetriever<br/>Hybrid FTS + pgvector RRF"]
    INGEST <-->|stdio MCP| MCP["Stateless MCP Server<br/>web_search / fetch_webpage"]
    MCP --> EXT["Tavily / MediaWiki / Web"]

    ORCH --> VER["CitationVerifier<br/>P# Guard + DB Hydration"]
    VER --> ASSESS["Deterministic Assessment<br/>Numeric / Lexical / Overconfidence"]
    ASSESS -->|1 Atomic TX: Answer + Outbox + Slot Release| PG

    OUTBOX["WebhookOutboxWorker<br/>HMAC-SHA256 + 2/4/8/12s Backoff"] -->|Claim Due / Stale| PG
    OUTBOX -->|POST + Idempotency-Key| HOOK["Webhook Receiver<br/>(Built-in /_webhook-receiver or Custom)"]
```

### Repository Layout

```text
.
├── Dockerfile                  # Non-root Python 3.11 image (port 7860 default, 8000 in compose)
├── docker-compose.yml          # pgvector/pgvector:pg16 + FastAPI app
├── render.yaml                 # Render Free Web Service blueprint
├── migrations/
│   ├── 001_init.sql            # Core 9-table schema + tsvector GIN + CHECK bounds
│   ├── 002_sessions.sql        # session_id column + index for continuous multi-turn chat
│   └── 003_pgvector.sql        # pgvector extension + vector(384) column + HNSW cosine index
├── prompts/
│   └── research_agent.md       # Versioned, concise 19-line production SOP prompt
├── mcp_servers/
│   └── web_tools_server.py     # Stateless, domain-agnostic stdio MCP server
├── scripts/
│   ├── reset_db.py             # Truncate data & reset 2 slots cleanly
│   ├── replay_run.py           # Offline CLI timeline & debug inspector for any run_id
│   └── make_release.py         # Package clean secret-free .zip archive
├── tests/                      # 42 pytest + pytest-asyncio tests against live Postgres + pgvector
└── app/
    ├── api/                    # FastAPI routers, Pydantic v2 schemas, SSE, built-in webhook receiver
    ├── core/                   # Settings, SSRF validator, HMAC-SHA256, structured JSON logging
    ├── db/                     # asyncpg pool (with Neon SSL/DSN normalization), migration runner, EventHub
    ├── engine/                 # LLM client (fast failover), orchestrator, scheduler, budgets, verifier, tools
    ├── knowledge/              # SingleFlight ArticleIngestor, chunker, embeddings, hybrid RRF PassageRetriever
    ├── notifications/          # Transactional WebhookOutboxWorker with stale-DELIVERING recovery
    ├── assessment.py           # Zero-LLM deterministic Research Assessment engine
    └── ui/                     # Zero-build static HTML/CSS/JS dashboard
```

---

## 3. Low-Level Design (LLD) — 9-Table PostgreSQL Schema

All 9 entities and their exact cardinalities live in [`migrations/001_init.sql`](migrations/001_init.sql), [`002_sessions.sql`](migrations/002_sessions.sql), and [`003_pgvector.sql`](migrations/003_pgvector.sql):

| Table | Cardinality & Key Constraints | Purpose |
|---|---|---|
| `research_runs` | `run_id PK`, `request_id UNIQUE`, `session_id`, `CHECK (searches_used BETWEEN 0 AND 3)`, `CHECK (fetches_used BETWEEN 0 AND 3)`, `CHECK (fetch_failures BETWEEN 0 AND 3)`, `CHECK (turns_used BETWEEN 0 AND 8)` | Run lifecycle, idempotency hash, budgets, `answer_json`, `assessment_json`, `error_json`. |
| `execution_slots` | `slot_id SMALLINT PK CHECK (slot_id IN (1, 2))`, `run_id UNIQUE REFERENCES research_runs ON DELETE SET NULL` (**1:0..1**) | Global max-2 active run concurrency lock with `worker_id`, `heartbeat_at`, and `lease_expires_at`. |
| `articles` | `article_id PK`, `canonical_url UNIQUE`, `status IN ('INGESTING', 'READY', 'FAILED')`, `lease_expires_at`, `retry_after` | Shared persistent knowledge base with single-flight ingestion leases and failure cooldowns. |
| `url_aliases` | `alias_url PK`, `article_id FK ON DELETE CASCADE` (**1:0..N**) | Maps redirect targets (`WW2` → `World_War_II`), mobile URLs (`en.m.wikipedia.org`), and raw URLs to canonical `article_id`. |
| `passages` | `passage_id PK`, `UNIQUE(article_id, chunk_index)`, `tsv TSVECTOR GENERATED ALWAYS ... STORED` (GIN), `embedding vector(384)` (HNSW cosine) (**1:0..N**) | Searchable overlapping article chunks powering hybrid FTS + `pgvector` retrieval. |
| `run_searches` | `search_id PK`, `search_ordinal SMALLINT CHECK (1..3)`, `UNIQUE(run_id, search_ordinal)` (**1:0..3**, `ON DELETE CASCADE`) | Durable audit trail of every search query & filtered result list per run. |
| `run_articles` | Composite `PRIMARY KEY (run_id, article_id)` (**M:N**), `resolution_mode IN ('FETCHED_NEW', 'REUSED_CACHE', 'WAITED_SINGLEFLIGHT', 'FAILED_FETCH')` | Tracks how each run resolved every article and whether fetch budget was charged. |
| `run_events` | `seq_id BIGSERIAL PK`, `run_id FK ON DELETE CASCADE` (**1:1..N**) | Append-only event log powering both SSE (`Last-Event-ID`) and the Agent Debug Inspector. |
| `notification_outbox` | `notification_id PK`, `run_id UNIQUE FK ON DELETE CASCADE` (**1:0..1**), `idempotency_key UNIQUE` | Decoupled transactional webhook queue with HMAC signature, attempt counter, and backoff schedule. |

---

## 4. Agent Architecture: Prompt vs. Code & MCP Separation

A core design principle of this repository is **never relying on prompt instructions for invariants that deterministic code should enforce**:

| Concern | Enforced By | Why |
|---|---|---|
| Research strategy (prefer Wikipedia, batch parallel tool calls, check freshness, resolve pronouns) | **Prompt** ([`prompts/research_agent.md`](prompts/research_agent.md)) | Requires contextual reasoning over search results and conversation history. |
| SSRF protection (including per-hop redirect validation) & blocking 8 Wikipedia non-article namespaces (`Talk:`, `Special:`, `Category:`, `File:`, `Help:`, `Template:`, `Portal:`, `Wikipedia:`) | **Code** (`app/core/security.py`, `app/knowledge/ingestor.py`, `mcp_servers/web_tools_server.py`) | Security & policy boundaries must be impossible to bypass via prompt injection. |
| Search/fetch budgets (≤3 each), concurrency (`Semaphore(3)`), dynamic tool pruning | **Code + Postgres `CHECK`** (`app/engine/budget.py`, `app/engine/tools.py`) | Prevents race conditions and stops the LLM from wasting turns on exhausted tools. |
| Prompt-injection fencing (`<untrusted_content id="P#">...</untrusted_content>` with case-insensitive closing-tag escaping) | **Code** (`app/knowledge/retriever.py`) | Isolates scraped web content from system instructions. |
| Citation integrity (`P#` handle verification, 1 repair turn, DB hydration) | **Code** (`app/engine/verifier.py`) | Guarantees the UI never renders hallucinated URLs or article titles. |
| Domain-agnostic web search & HTML/MediaWiki extraction | **Stateless `stdio` MCP Server** (`mcp_servers/web_tools_server.py`) | Exposes generic `web_search` and `fetch_webpage` with zero DB access or app-specific business rules; easily swapped to any other MCP server. |

---

## 5. Independent Research Assessment ("Our Own Thought Process")

Rather than displaying raw LLM output at face value, [`app/assessment.py`](app/assessment.py) runs a **zero-LLM deterministic audit** on every completed run before persisting it:

- **Numeric & Date Grounding**: Extracts figures, years, percentages, ordinals (`3rd`), decades (`1990s`), scaled currency (`$120B` ↔ `$120 billion`), and small number words (`3` ↔ `three`) from every claim and checks them against cited passages.
  - Distinguishes **`UNSUPPORTED_FIGURE`** (absent from all retrieved passages) from **`MISATTRIBUTED_CITATION`** (figure exists in another retrieved passage `P#` that wasn't cited on that claim) and **`ABSENCE_STATEMENT`** (explicitly stating a figure is unavailable, avoiding false penalties).
  - Also audits **`summary`** for ungrounded figures so models cannot slip unverified numbers into the prose summary.
- **Lexical Support Strength**: Computes content-token overlap per claim (`strong`, `partial`, `weak`) and flags `SINGLE_SOURCE_CLAIM`.
- **Source Diversity & Coverage**: Tracks Wikipedia vs. open-web share and flags multi-part question keywords missing from verified claims (while skipping false flags on pronoun-only follow-ups like *"tell me about them"*).
- **Overconfidence Detection**: Computes an independent `system_confidence` (`score` 0.0–1.0) vs. `llm_confidence` and raises a prominent **Overconfidence Warning** in the UI whenever the model claims higher confidence than the evidence supports.

---

## 6. Hybrid Retrieval (`tsvector` + `pgvector` HNSW RRF)

[`app/knowledge/retriever.py`](app/knowledge/retriever.py) fuses two PostgreSQL-native signals using **Reciprocal Rank Fusion (RRF, `k = 60`)** in a single CTE query:

1. **Lexical FTS (`tsvector` + GIN)**: `websearch_to_tsquery('english', query)` with automatic OR-token fallback when strict AND yields zero hits.
2. **Dense Vector Search (`pgvector` HNSW cosine)**: 384-dim vectors indexed via `hnsw (embedding vector_cosine_ops)` with a minimum similarity threshold (`0.10`).
   - Defaults to a zero-dependency, 100% deterministic `LocalHashedEmbeddingProvider` (word unigrams + bigrams + character trigrams) in [`app/knowledge/embeddings.py`](app/knowledge/embeddings.py) so typo/morphological recall works offline with zero API keys.
   - Swaps 1-for-1 to any OpenAI-compatible `/embeddings` API via `EMBEDDING_BASE_URL`, `EMBEDDING_API_KEY`, and `EMBEDDING_MODEL` in `.env`.

---

## 7. Debugging & Observability

Every run writes an immutable event trace to `run_events`, capturing:
`RUN_CREATED`, `SLOT_CLAIMED`, `RUN_STARTED`, `LLM_TURN` (model, latency, `tokens_in`/`tokens_out`, `used_fallback`, `tools_offered`, `tools_called`), `LLM_RATE_LIMITED` (retry/failover details), `SEARCH_EXECUTED`, `ARTICLE_INGESTED`, `ARTICLE_REUSED_CACHE`, `ARTICLE_WAITED_SINGLEFLIGHT`, `ARTICLE_FETCH_FAILED`, `URL_POLICY_REJECTED`, `PASSAGES_RETRIEVED`, `TOOL_PRUNED`, `CITATION_REPAIR_REQUESTED`, `ASSESSMENT_COMPUTED`, `RUN_COMPLETED` / `RUN_FAILED`, and `NOTIFICATION_UPDATED`.

Three ways to debug any run:
1. **Browser Debug Inspector**: Click **Debug** on any turn card (`GET /v1/runs/{id}/debug`).
2. **Offline CLI Replay**: `python scripts/replay_run.py <run_id>` prints the full chronological trace, budgets, and assessment from PostgreSQL.
3. **Deep Prompt Snapshots**: Set `DEBUG_CAPTURE_PROMPTS=true` in `.env` to record exact `prompt_messages` inside every `LLM_TURN` event (disabled by default to keep SSE/DB payloads lean).

---

## 8. API Reference

| Method & Path | Description |
|---|---|
| `GET /` | Single-page continuous-chat & system monitor UI |
| `GET /healthz` | DB connectivity, active slots (`0..2`), queued runs, KB ready article count |
| `POST /v1/runs` | Enqueue a research run (`request_id` or `Idempotency-Key`, `question`, optional `session_id` & `callback_url`). Returns `202`, `200` (`Idempotent-Replayed: true`), `409` (mismatch), `422` (SSRF), or `429` (queue full). |
| `GET /v1/runs` | List recent runs (supports `?session_id=...&limit=50`) |
| `GET /v1/runs/{run_id}` | Full run detail: status, budgets, verified answer, hydrated citations, assessment, webhook status |
| `GET /v1/runs/{run_id}/events` | Simplex SSE stream (`Last-Event-ID` replay + 15s `: keep-alive`) |
| `GET /v1/runs/{run_id}/debug` | Full `run_events` debug trace for the run |
| `POST /v1/runs/{run_id}/notifications/retry` | Manually re-queue a `FAILED` webhook notification |
| `GET /v1/system/slots` | Live status of the 2 global `execution_slots` |
| `GET /v1/kb/articles` | List all shared KB articles (status, passage count, alias count) |
| `GET /v1/kb/articles/{article_id}` | Inspect canonical article metadata, URL aliases, and indexed passages |
| `POST /_webhook-receiver` | Built-in HMAC-verifying webhook receiver |
| `POST /_webhook-receiver/config` | Toggle receiver fault injection (`healthy` / `fail_next_n` / `always_fail`) |
| `GET /_webhook-receiver/deliveries` | View recent received webhook deliveries & HMAC verification results |

---

## 9. Quickstart & Local Development

### Docker Compose (Recommended — 1 Command)

```bash
git clone https://github.com/phalashi/research-assistant.git
cd research-assistant

cp .env.example .env
# Edit .env with your free Groq (or Gemini/OpenRouter) key and Tavily API key

docker compose up --build
# Open http://127.0.0.1:8000
```

### Local Python Development (Postgres in Docker)

```bash
docker compose up -d postgres --wait
python -m venv .venv
# Windows: .\.venv\Scripts\activate   |   macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
uvicorn app.main:app --reload --port 8000
```

### Resetting the Database to an Empty Collection

```bash
# One-off programmatic reset (truncates data & frees both slots)
python scripts/reset_db.py

# Or automatically reset on every server startup via .env:
# RESET_DB_ON_STARTUP=true
```

---

## 10. Swapping LLM & Embedding Providers (`.env`)

No code changes are needed to swap models — update 3 lines in `.env`:

```env
# Example: Free Groq primary + separate-bucket fallback (no credit card required)
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_API_KEY=gsk_your_key_here
LLM_MODEL=qwen/qwen3.8-27b
LLM_FALLBACK_BASE_URL=https://api.groq.com/openai/v1
LLM_FALLBACK_API_KEY=gsk_your_key_here
LLM_FALLBACK_MODEL=openai/gpt-oss-20b
LLM_RPM_LIMIT=10

# Tavily Search & Extract
TAVILY_API_KEY=tvly-your_key_here

# Optional: Swap local hashed vectors for OpenAI-compatible neural embeddings
# EMBEDDING_BASE_URL=https://api.openai.com/v1
# EMBEDDING_API_KEY=sk-...
# EMBEDDING_MODEL=text-embedding-3-small
```

Also compatible with **Google AI Studio (Gemini)**, **OpenRouter (`:free`)**, **NVIDIA NIM**, **OpenAI**, and local **Ollama** (`http://localhost:11434/v1`).

---

## 11. Testing & Verification

The test suite runs **42 automated tests** against a live `pgvector/pgvector:pg16` test database (`research_assistant_test`) with zero external API calls:

```bash
# Lint & format check
ruff check .
ruff format --check .

# Full test suite
pytest -v

# Build a clean, secret-free shareable release zip
python scripts/make_release.py
```

Test coverage includes:
- `tests/test_phase1_db_api_sse.py` — 9-table schema constraints, cascades, `tsvector`, Stripe-style idempotency (`200` replay + `409` mismatch + concurrent burst), SSRF blocking, SSE `Last-Event-ID` replay & keep-alive, `RESET_DB_ON_STARTUP`.
- `tests/test_phase2_mcp_ingestor.py` — Official `mcp` stdio tool discovery, Tavily + MediaWiki fallback, URL canonicalization, 8 blocked Wikipedia namespaces, single-flight dedup, redirect alias reconciliation, expired `INGESTING` lease takeover, `<untrusted_content>` closing-tag escaping.
- `tests/test_phase3_llm_engine.py` — Tool-call parsing, `429` retry & fallback, Groq `tool_use_failed` recovery, atomic DB budgets + failed-fetch refund, `CitationVerifier` repair & degrade, continuous 2-turn chat, search dedup & `lead_passage`.
- `tests/test_phase4_assessment.py` — Multi-source grounding, `UNSUPPORTED_FIGURE` + overconfidence warning, uncovered terms vs. pronoun follow-ups, dropped claims & fetch failures.
- `tests/test_phase5_scheduler_outbox.py` — Global max-2 active slot enforcement, expired slot lease reaping, HMAC webhook outbox retries & fault isolation.
- `tests/test_phase6_ui_debug.py` — UI asset serving, Debug & KB detail endpoints, `DEMO_ACCESS_CODE` gate, secret-free release zip.
- `tests/test_audit_fixes.py` — Fast `429` failover, redirect-hop SSRF blocking, HTML ad/boilerplate stripping + chunk overlap, absence/misattribution/unit/summary assessment checks, timeout outbox enqueue, failed-turn session continuity.
- `tests/test_pgvector_and_ops.py` — 384-dim `pgvector` storage + hybrid RRF typo recall, stale `DELIVERING` outbox recovery, `DEBUG_CAPTURE_PROMPTS`.

---

## 12. Free Cloud Deployment (Render + Neon)

This project runs 100% free (zero credit card) on **Render Free Web Service** + **Neon PostgreSQL 16**:

1. Create a free PostgreSQL 16 project on [neon.tech](https://neon.tech) (`pgvector` is built-in; `app/db/pool.py` automatically normalizes Neon's `sslmode=require&channel_binding=require` DSN for `asyncpg`).
2. Connect this GitHub repo to a **Render Free Docker Web Service** (uses [`Dockerfile`](Dockerfile) on port `7860`, single worker).
3. Set `DATABASE_URL`, `PORT=7860`, `DEFAULT_WEBHOOK_URL=http://127.0.0.1:7860/_webhook-receiver`, `WEBHOOK_HMAC_SECRET`, `LLM_*`, and `TAVILY_API_KEY` in Render Environment Variables.
