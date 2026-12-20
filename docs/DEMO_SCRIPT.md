# Live Demo Script — Research Assistant

> **Live URL**: https://research-assistant-mkwk.onrender.com  
> **Stack**: FastAPI + PostgreSQL 16 (`pgvector` + `tsvector` GIN) + Official `mcp` Python SDK (`stdio`) + SSE + Transactional HMAC Webhook Outbox  
> **Duration**: ~12–15 minutes (or pick Sections 1, 2, 4, 6, 8 for a tight 5-minute executive walkthrough)

---

## Pre-Demo Checklist (2 Minutes Before You Present)

1. **Wake Render's free container** so there is zero cold-start delay during the live demo:
   ```bash
   curl https://research-assistant-mkwk.onrender.com/healthz
   ```
   Confirm you see `{"status":"ok","database":"ok","active_slots":0,"queued_runs":0,"kb_ready_articles":0}`.
2. Open **https://research-assistant-mkwk.onrender.com** in Chrome/Edge (100% zoom so both the chat column and the right system monitor sidebar are visible side-by-side).
3. Have a terminal window ready off to the side if you want to run the optional API `curl` tests (idempotency replay, `409 Conflict`, SSRF rejection, max-2 concurrency burst).

---

## Part 1 — Orientation: UI Tour & Starting Empty State (1 min)

**What to point out on screen:**
- **Top Bar**:
  - **Health Pill** (`DB: ok | Active: 0/2 | Queued: 0`): live PostgreSQL connectivity and global concurrency status.
  - **Session Badge** (`Session: sess_...`) + **`+ New Chat`** button: isolates conversational context per thread while keeping the **Shared Knowledge Base** persistent across all chats.
- **Right Sidebar (System Monitor)**:
  - **Recent Chats**: persisted sessions from PostgreSQL (survives page reloads via `localStorage` + `GET /v1/runs`).
  - **Execution Slots (Max 2)**: backed by a 2-row PostgreSQL `execution_slots` table (`FOR UPDATE SKIP LOCKED`, 10s heartbeat, 30s lease) — not an in-memory counter.
  - **Shared Knowledge Base (`0`)** + **Filter articles...** box: proves the app starts with an **empty article collection**.
  - **Webhook Receiver** (`healthy` | `Healthy` / `Fail Next 2` / `Always Fail`): built-in HMAC-SHA256 verifying receiver (`/_webhook-receiver`) so you can demonstrate fault isolation live.
- **Bottom Composer**:
  - Question input + **Send** button.
  - **Advanced (`Idempotency Key / Callback URL / Access Code`)**: lets you manually test `request_id` replay/`409`, custom `callback_url` + SSRF blocking, and optional `DEMO_ACCESS_CODE`.

---

## Part 2 — Use Case 1: Empty KB Discovery, Live SSE & Citation Hydration (2 min)

**Covers**: FR1, FR2, FR4, FR5, NFR3 (bounded budgets)

1. **Action**: Click the sample chip **`tell me about oracle`** (or type it) and click **Send**.
2. **Watch live on screen (narrate as it streams)**:
   - **Live Status Bar**: animated spinner + elapsed timer (`Claimed Slot 1`, `Searched...`, `Indexed...`, `Completed Turn N`).
   - **Execution Slots**: `Slot 1` flips from `FREE` → `BUSY` with the `run_id`.
   - **Event Timeline Chips**: `Search #1`, `Ingested: Oracle Corporation (Np)`, `KB Retrieve` appear in real time via simplex SSE (`GET /v1/runs/{id}/events`).
   - **Budget Bar**: shows `Searches: X/3 | Fetches: X/3 | Failures: 0/3 | Turns: X/8` (enforced by Postgres `CHECK` constraints + atomic pre-I/O reservation + dynamic tool pruning).
3. **Once `COMPLETED` (or `COMPLETED_WITH_GAPS`)**:
   - **Click any `[P1]` / `[P2]` pill** next to a claim → opens the **Source Excerpt Modal** showing the exact canonical title, Wikipedia/Web badge, section heading, URL, and passage excerpt hydrated strictly from PostgreSQL (never trusting raw LLM URLs).
   - **Click `Copy MD`** → copies the formatted Markdown answer + claims + links to clipboard (shows non-blocking toast).
   - **Click the `Oracle Corporation` item in Shared Knowledge Base** (right sidebar) → opens the **KB Article Modal** showing canonical URL, word count, **URL Aliases** (`CANONICAL`, `MOBILE`, `REDIRECT`), and all **Indexed Passages** (`chunk_index=0..N` with 120-char overlap, `tsvector`, and 384-dim `pgvector` embeddings).
   - **Point out Webhook strip** at bottom of card: `Webhook: DELIVERED attempt 1/5` + `200 HMAC OK` in the right sidebar!

---

## Part 3 — Use Case 2: Continuous Multi-Turn Chat & KB Reuse (2 min)

**Covers**: FR3 (adapt investigation & reuse collection), NFR2 (shared KB), Hybrid `pgvector` + `tsvector` RRF

1. **Action (Turn 2 in the SAME chat)**: Type **`what were the last 3 ceos there?`** and click **Send**.
   - **Talking point**: Notice the pronoun *"there"* — the orchestrator loads prior session history (`session_id`) so the agent resolves *"there"* → Oracle Corporation, checks `KB ready articles` in Runtime State, and retrieves passages from the persisted KB (often **0 new searches / 0 new fetches**, or a targeted freshness search if it notices a recent leadership change!).
2. **Action (Turn 3 in the SAME chat)**: Type **`tell me about them`** and click **Send**.
   - **Talking point**: The agent resolves *"them"* to the exact CEOs from Turn 2, batches parallel `web_search` / `ingest_article` calls (capped by `asyncio.Semaphore(3)`), and answers with grounded `P#` citations for each person.
3. **Action (Test `+ New Chat` + Recent Chats switcher)**:
   - Click **`+ New Chat`** in the top right → starts a clean `Session: sess_...`, while **Shared Knowledge Base** keeps all ingested articles!
   - Refresh the browser page (`F5`) → show that your active session persists, and click the previous chat under **Recent Chats** in the sidebar to reload the entire Oracle thread cleanly.

---

## Part 4 — Use Case 3: Independent Research Assessment ("Our Own Thought Process") (1.5 min)

**Covers**: Rubric — *"Doesn't take AI responses as-is, adds their own thought process"*

1. **Point to the right-hand `System Assessment (Our Audit)` subcard** on any completed turn:
   - **LLM vs. System Confidence**: `LLM: high vs System: high (1.0)` (or an amber **Overconfidence Warning** banner when `llm_confidence > system_confidence`).
   - **Per-Claim Audit**: shows `strong` / `partial` / `weak` badge + lexical overlap `%` + any `UNSUPPORTED` or `SEE P#` (`MISATTRIBUTED_CITATION`) flags.
   - **System-Detected Gaps**: separated cleanly from LLM-reported `Identified Gaps`.
2. **Talking point**: *"This entire audit runs deterministically in Python ([`app/assessment.py`](../app/assessment.py)) with zero LLM calls. It checks numbers/dates/percentages/ordinals/`$120B` in both claims and summary, skips false flags on explicit absence statements, distinguishes misattributed citations from fabricated figures, and catches overconfident models."*

---

## Part 5 — Use Case 4: Source Failure Handling & Open-Web Fallback (1.5 min)

**Covers**: NFR4 (visible failed fetch, run still uses other evidence), Wikipedia-first + open-web fallback

1. **Action**: Click `+ New Chat` and ask a niche/recent topic not on Wikipedia (or with dead links), e.g.:
   **`what is birla ai`**
2. **What to highlight**:
   - The agent searches Wikipedia first, sees Wikipedia lacks coverage, and adapts to `scope="web"`.
   - If a candidate site fails DNS or returns HTTP 404/503 (e.g., `birlaai.in`), a red **`Fetch Failed: ...`** chip appears visibly in the timeline, `Failures: 1/3` increments, the fetch budget refunds (capped at 3 failures), and the run **still succeeds** using the other healthy sources!
   - If any run ever fails (e.g. upstream outage), point out the **1-click `Retry Question`** button on failed cards and failed-turn continuity (typing `"try again."` remembers the failed question).

---

## Part 6 — Use Case 5: Webhook Fault Isolation, HMAC Signing & Manual Retry (2 min)

**Covers**: FR6 (notification status, retry backoff, failure leaves result available)

1. **Action A — Transient Failure + Automatic Recovery**:
   - Under **Webhook Receiver** in the right sidebar, click **`Fail Next 2`** (pill turns red: `fail next 2`).
   - Submit a quick question (e.g., **`who founded oracle?`** — fast because Oracle is already cached in the KB!).
   - **Watch live**:
     - The research run finishes with `COMPLETED` and displays the **full verified answer immediately** (webhook failure NEVER rolls back or hides the result!).
     - The bottom Webhook strip transitions: `RETRYING attempt 1/5 (HTTP 500)` → `RETRYING attempt 2/5` → after `2s` and `4s` backoff → **`DELIVERED attempt 3/5`**!
     - In the sidebar under *Webhook Receiver*, you see `500 HMAC OK`, `500 HMAC OK`, then **`200 HMAC OK`** — proving every attempt carried a valid HMAC-SHA256 signature and deterministic `Idempotency-Key: run_<run_id>`.
2. **Action B — Terminal Failure + Manual Retry**:
   - Click **`Always Fail`** in the Webhook Receiver panel and submit another quick question (or explain how after 5 attempts `2s/4s/8s/12s`, status becomes `FAILED` and a **`Retry Webhook`** button appears on the turn card).
   - Click **`Healthy`** to restore the receiver, then click **`Retry Webhook`** → delivers immediately!

---

## Part 7 — Use Case 6: Idempotency, SSRF & Max-2 Concurrency (2 min)

**Covers**: FR1 (Stripe-style idempotency), NFR1 (max 2 active runs), Security (SSRF + redirect-hop validation)

You can demo these right inside the **Advanced** drawer in the UI *or* via `curl`:

### A. Idempotent Replay (`200`) & Payload Mismatch (`409 Conflict`) — UI or `curl`
1. Expand **Advanced** under the chat input.
2. Copy the auto-generated `request_id` (e.g., `req_demo_123`), type **`who founded oracle?`**, and click **Send**.
3. Paste the **exact same `request_id`** (`req_demo_123`) back into the `request_id` field, keep the **same question**, and click **Send**:
   - **Result**: Amber toast **`Idempotent replay: reused existing run run_...`** (`HTTP 200` + `Idempotent-Replayed: true` — no duplicate run spawned!).
4. Paste **`req_demo_123`** again, change the question to **`something completely different`**, and click **Send**:
   - **Result**: Red toast **`Request rejected (409): request_id was already used with different parameters`** (Stripe-style fail-fast `409 Conflict`).

### B. SSRF Callback Protection (`422`) — UI
1. In **Advanced**, set `callback_url` to **`http://169.254.169.254/latest/meta-data/`** (AWS/GCP cloud metadata IP) and click **Send**.
2. **Result**: Rejected immediately with **`422`** toast — private, loopback, link-local, and metadata IPs are blocked both at API intake and on every HTTP redirect hop inside the MCP server. (Clear `callback_url` afterward.)

### C. Global Max-2 Active Runs (`execution_slots`) — `curl` Burst
Run 3 simultaneous `POST /v1/runs` requests from your terminal while watching the **Execution Slots (Max 2)** panel and **Health Pill** in the browser:

```bash
BASE="https://research-assistant-mkwk.onrender.com"
for i in 1 2 3; do
  curl -s -X POST "$BASE/v1/runs" \
    -H "Content-Type: application/json" \
    -d "{\"request_id\":\"burst_demo_${i}_$(date +%s)\",\"question\":\"Explain topic ${i}: $( [ $i -eq 1 ] && echo 'TCP/IP' || ([ $i -eq 2 ] && echo 'PostgreSQL' || echo 'HTTPS') )\"}" &
done
wait
```
- **Watch on screen**: `Slot 1` and `Slot 2` both go `BUSY`, `Active: 2/2 | Queued: 1` appears in the top Health Pill, and Run #3 automatically claims the first slot that frees!

---

## Part 8 — Use Case 7: Agent Debugging & Observability (1.5 min)

**Covers**: Rubric — *"How do you debug an agent?"*

1. Click **`Debug`** on any completed turn card in the UI.
2. Walk through the chronological `run_events` modal:
   - `#1 RUN_CREATED` → `#2 SLOT_CLAIMED` (`slot_id`, `worker_id`) → `#3 RUN_STARTED`
   - `LLM_TURN`: inspect exact `model`, `latency_ms`, `tokens_in`, `tokens_out`, `used_fallback`, `tools_offered` (proves dynamic tool pruning!), and `tools_called` (exact arguments).
   - `LLM_RATE_LIMITED` (if triggered): shows fast failover to `openai/gpt-oss-20b`.
   - `SEARCH_EXECUTED`, `ARTICLE_INGESTED` / `ARTICLE_REUSED_CACHE`, `PASSAGES_RETRIEVED` (`P#` handles issued).
   - `ASSESSMENT_COMPUTED` → `RUN_COMPLETED` → `NOTIFICATION_UPDATED`.
3. **Mention the 2 additional debugging mechanisms**:
   - **Offline CLI replay**: `python scripts/replay_run.py <run_id>` reconstructs any run from PostgreSQL without hitting any API.
   - **Deep prompt capture**: `DEBUG_CAPTURE_PROMPTS=true` logs exact `prompt_messages` per turn when diagnosing subtle prompt issues.

---

## Part 9 — High-Value Interview Q&A Cheat Sheet

| Likely Interviewer Question | Crisp Senior-Engineer Answer |
|---|---|
| **Why no LangChain / LangGraph?** | Every invariant (atomic DB budgets, `FOR UPDATE SKIP LOCKED` slots, `<untrusted_content>` fencing, `P#` citation verification, fast `429` failover) is explicit, debuggable Python (~250 lines per module) with zero hidden framework state or version lock-in. |
| **How did you separate MCP from app logic?** | `mcp_servers/web_tools_server.py` is 100% stateless and domain-agnostic (`web_search`, `fetch_webpage` over official `mcp` `stdio`). Wikipedia SOP, 8 blocked namespaces, budgets, single-flight DB leases, and `P#` handles live in the orchestrator layer. |
| **How does it scale beyond 1 container?** | `execution_slots`, `articles` leases, `run_events`, and `notification_outbox` already use PostgreSQL `FOR UPDATE SKIP LOCKED` (multi-worker safe). Only `EventHub` (in-memory SSE fan-out) and `asyncio.Event` single-flight would swap to Redis Pub/Sub or Postgres `LISTEN/NOTIFY` behind the existing `EventStore` interface. |
| **Why both `tsvector` and `pgvector`?** | Hybrid Reciprocal Rank Fusion (`k=60`) gives exact keyword/proper-noun precision from `tsvector` GIN plus typo/morphological/semantic recall from `pgvector` HNSW cosine — and `EmbeddingProvider` swaps from local 384-dim hashed vectors to OpenAI/Gemini embeddings via 3 `.env` lines. |
| **What if a worker crashes mid-run or mid-webhook?** | `execution_slots` leases expire after 30s (reaped automatically + enqueues `FAILED` outbox notification); `articles` `INGESTING` leases expire after 60s (atomic takeover); `notification_outbox` `DELIVERING` rows older than 60s are automatically reclaimed and retried. |
| **Why `200` replay vs `409` on duplicate `request_id`?** | Stripe-style idempotency: safe network retries with the identical `(question, callback_url)` SHA-256 hash return `200` + `Idempotent-Replayed: true`, while reusing a `request_id` with a different payload fails fast with `409 Conflict`. |
