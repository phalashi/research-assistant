# Tight Live Demo Script (~8–10 Minutes)

> **Live App**: https://research-assistant-mkwk.onrender.com  
> **30-Second Pre-Demo Warmup**: Run `curl https://research-assistant-mkwk.onrender.com/healthz` so Render wakes up before you share your screen.

---

## Opening Hook (30 sec) — Empty State & The Big Idea

*(Screen: clean empty chat, `Knowledge Base: 0`, `Active: 0/2`)*

> "Most LLM demos are just a prompt wrapped around a search API. I built this **Research Assistant** as a production-grade agentic backend — zero LangChain or LangGraph, running on **FastAPI**, **PostgreSQL 16 with `pgvector`**, an official **`stdio` MCP server**, live **SSE streaming**, and a **transactional webhook outbox**.
>
> Notice the right sidebar: **Knowledge Base is `0`**. The system starts completely empty. Every article it reads is saved, chunked, and indexed so future runs get smarter and faster."

---

## Scene 1 — Live Research, MCP & Zero-Trust Citations (2 min)

**Test Case 1**: Type **`Tell me about Oracle`** → click **Send**.

*(While the spinner & SSE chips stream in)*
> "Watch what's happening live over **Server-Sent Events** — every event is persisted in an append-only `run_events` table with `Last-Event-ID` replay, so even if the browser disconnects, it resumes with zero lost events.
>
> Under the hood, **Slot 1** just flipped to `BUSY`. Concurrency is strictly capped at **2 active runs globally** using a 2-row PostgreSQL `execution_slots` table with `FOR UPDATE SKIP LOCKED`, 10-second heartbeats, and 30-second lease reaping — so even if a worker crashes, a slot never wedges.
>
> Notice the tool calls: the LLM talks to a **stateless, domain-agnostic MCP server** (`web_search` and `fetch_webpage`). The MCP server knows *nothing* about Wikipedia rules or our database. All policy — SSRF checks on every redirect hop, blocking non-article Wikipedia namespaces, and hard DB `CHECK` bounds of **3 searches and 3 fetches** — lives in deterministic Python and Postgres. Once a budget hits zero, that tool is dynamically pruned from the LLM's tool list."

*(When the answer finishes)*
- **Click any `[P1]` citation pill**:
  > "Here's a rule I care deeply about: **never trust raw LLM citations**. The model is only allowed to cite short run-scoped handles like `P1`, `P2`. Our `CitationVerifier` checks every handle against what this run actually retrieved — with 1 repair turn if it hallucinates — and hydrates the canonical title, URL, and excerpt straight from PostgreSQL."
- **Click `Oracle Corporation` in Knowledge Base**:
  > "Each article is stripped of ad boilerplate, split into overlapping chunks, and stored with **both** a PostgreSQL `tsvector` GIN index and a 384-dim **`pgvector` HNSW cosine index**, fused with **Reciprocal Rank Fusion** — plus `url_aliases` so redirects and mobile links never double-fetch."

---

## Scene 2 — Continuous Chat vs. `+ New Chat` & Cache Reuse (1.5 min)

**Test Case 2 (Same chat)**: Type **`What were the last 3 CEOs there?`** → **Send**.  
**Test Case 3 (Same chat)**: Type **`Tell me about them`** → **Send**.

> "Notice I didn't say 'Oracle' or name anyone — just *'there'* and *'them'*. On the backend, we separate two kinds of memory:
> 1. **Conversational memory** is scoped to `session_id` — the orchestrator loads recent turns from this chat so pronouns resolve naturally.
> 2. **Knowledge Base memory** is global across *all* chats. Notice the green **`Cache Hit`** / free `KB Retrieve` chips — reusing persisted articles costs **zero fetch budget**.
>
> When I click **`+ New Chat`**, it mints a fresh `session_id` (clean conversation context, fewer tokens), while the **Knowledge Base** stays intact. And if I refresh the page, **Recent Chats** restores my full history from Postgres."

---

## Scene 3 — "Our Own Thought Process": Independent Research Audit (1 min)

*(Point to the right-hand **System Assessment (Independent Audit)** card)*

> "Instead of taking the AI's response at face value, every run passes through a **zero-LLM deterministic auditor** (`app/assessment.py`). It extracts numbers, dates, percentages, and currency figures from both the claims *and* the summary, checks them against the cited passages, distinguishes **misattributed citations** (*'this figure is in `P4`, not `P1`'*) from fabricated numbers, scores lexical overlap, and computes its own **System Confidence** score. If the LLM says `high` confidence while the evidence is thin, it flags an explicit **Overconfidence Warning**."

---

## Scene 4 — Source Failures & Open-Web Adaptation (1 min)

**Test Case 4**: Click **`+ New Chat`** → type **`What is Birla AI?`** → **Send**.

> "Wikipedia doesn't cover everything. Our SOP tells the agent to prefer English Wikipedia first, then adapt to open-web search for gaps. Watch how it handles real-world source failures: if a domain fails DNS or returns 404/503, you see a red **`Fetch Failed`** chip visibly in the timeline, the failed URL goes into a cooldown window, and the run **still completes** using the remaining healthy sources. And if a free-tier LLM hits a `429` rate limit, our client fails over immediately to a fallback model in a separate token bucket instead of timing out."

---

## Scene 5 — Webhook Fault Isolation & HMAC Outbox (1.5 min)

**Test Case 5**:
1. Under **Webhook Receiver** (sidebar), expand **`Simulate delivery failures`** → click **`Fail Next 2`**.
2. Ask **`Who founded Oracle?`** (fast KB hit) → **Send**.

> "When a run finishes, we commit the verified answer, insert a `notification_outbox` row, and release the execution slot in **one atomic PostgreSQL transaction**.
>
> Right now our webhook receiver is returning HTTP `500` on purpose. Notice two things:
> 1. The **research answer is immediately available** — notification failure never rolls back or hides the result.
> 2. Watch the webhook strip at the bottom: it retries asynchronously with exponential backoff (`2s`, `4s`, `8s`, `12s`), signs the exact wire bytes with **HMAC-SHA256**, and sends a deterministic `Idempotency-Key: run_<id>`. On attempt 3, it flips to **`200 HMAC OK` — `DELIVERED`**! (And if all 5 attempts fail, a manual **Retry Webhook** button appears, plus a stale-`DELIVERING` reaper recovers from mid-request crashes.)"

*(Click **Healthy** under `Simulate delivery failures` to reset.)*

---

## Scene 6 — Production Guardrails: Idempotency, SSRF & Concurrency (1.5 min)

**Test Case 6A — Stripe-Style Idempotency (UI `Developer options`)**:
1. Open **Developer options**, copy the `request_id`, submit **`Who founded Oracle?`**.
2. Paste the **same `request_id`** + **same question** → amber toast: **`Idempotent replay: reused existing run`** (`200`, no duplicate run).
3. Paste the **same `request_id`** + **different question** → red toast: **`409 Conflict`** (fails fast on payload hash mismatch).

**Test Case 6B — SSRF Defense (UI `Developer options`)**:
- Set `callback_url` to **`http://169.254.169.254/latest/meta-data/`** → instant **`422`** block. *(Clear field after.)*

**Test Case 6C — Max-2 Concurrency Burst (Optional 10-sec terminal demo)**:
```bash
BASE="https://research-assistant-mkwk.onrender.com"
for i in 1 2 3; do
  curl -s -X POST "$BASE/v1/runs" -H "Content-Type: application/json" \
    -d "{\"request_id\":\"burst_${i}_$(date +%s)\",\"question\":\"Explain $([ $i -eq 1 ] && echo 'TCP/IP' || ([ $i -eq 2 ] && echo 'PostgreSQL' || echo 'HTTPS'))\"}" &
done; wait
```
> "All 3 return `202` immediately so the API stays responsive; `Active: 2/2 | Queued: 1` shows Slots 1 & 2 busy while Run #3 waits cleanly in Postgres."

---

## Scene 7 — Closing: How Do You Debug This Agent? (1 min)

- **Click `Debug` on any turn card**:
  > "Debugging an agent shouldn't mean guessing from stdout. Every run has a complete structured trace in `run_events`: every `LLM_TURN` logs model, latency, prompt/completion tokens, fallback usage, `tools_offered` vs `tools_called`, plus every search, ingest, retrieval handle, citation repair, assessment, and webhook attempt.
  >
  > You can inspect it right here in the UI, replay any run offline from the CLI with `python scripts/replay_run.py <run_id>`, or flip `DEBUG_CAPTURE_PROMPTS=true` to snapshot exact prompts. And all 9 invariants are locked down by **42 automated `pytest` tests** against live `pgvector/pgvector:pg16`."
