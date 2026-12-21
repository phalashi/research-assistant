# 5-Minute Live Demo Script (Browser-Only)

> **Live App**: https://research-assistant-mkwk.onrender.com  
> *(Open the URL 1 minute before presenting so Render's free container is warm.)*

---

## 1. Opening (30 sec) — Empty KB & Architecture Hook

*(Point to the right sidebar: `Knowledge Base: 0`, `Execution Slots: Slot 1 FREE / Slot 2 FREE`)*

> "I built this **Research Assistant** without LangChain or LangGraph — it's pure **FastAPI**, **PostgreSQL 16 + `pgvector`**, an official **`stdio` MCP server**, live **SSE streaming**, and a **transactional webhook outbox**.
>
> Notice **Knowledge Base is `0`**. It starts completely empty, and every article it reads is saved and indexed so later questions get faster."

---

## 2. Live Research, MCP & Zero-Trust Citations (1.5 min)

**Type**: `Tell me about Oracle` → **Send**.

*(While streaming)*
> "Everything streams live over **Server-Sent Events** backed by an append-only `run_events` table. Notice **Slot 1** flipped to `BUSY` — concurrency is capped at **2 active runs globally** via PostgreSQL `FOR UPDATE SKIP LOCKED` with heartbeats and lease expiry.
>
> Under the hood, a **stateless MCP server** handles generic web search and fetch, while Python + Postgres enforce hard limits (**≤3 searches, ≤3 fetches**, SSRF protection, and dynamic tool pruning)."

*(Once completed)*
- **Click any `[P1]` pill**: *"The LLM is never trusted with raw URLs — it can only cite run-scoped handles like `P1`, which our verifier checks and hydrates straight from Postgres."*
- **Click `Oracle Corporation` in Knowledge Base**: *"Every article is cleaned, chunked with overlap, and indexed with both `tsvector` FTS and 384-dim `pgvector` cosine embeddings (Reciprocal Rank Fusion), plus `url_aliases` for redirects."*

---

## 3. Continuous Chat vs. `+ New Chat` & Independent Audit (1.5 min)

**Same chat, Type**: `What were the last 3 CEOs there?` → **Send**.  
**Same chat, Type**: `Tell me about them` → **Send**.

> "Notice I only said *'there'* and *'them'*. Chat memory is scoped to `session_id` so follow-ups resolve naturally, while the **Knowledge Base is global** — watch the green **`Cache Hit`** / free `KB Retrieve` chips reusing saved passages at zero fetch cost. Clicking **`+ New Chat`** clears conversation history while keeping the Knowledge Base intact."

*(Point to the right-hand **System Assessment (Independent Audit)** card)*
> "Instead of trusting the AI's output as-is, a **zero-LLM deterministic auditor** checks every number and date in both the claims and summary, scores lexical grounding, and flags an **Overconfidence Warning** if the model claims higher confidence than the evidence supports."

---

## 4. Source Failures & Open-Web Fallback (45 sec)

**Click `+ New Chat` → Type**: `What is Birla AI?` → **Send**.

> "The agent checks English Wikipedia first, then adapts to open-web search when Wikipedia lacks coverage. If a site fails DNS or returns 404/503, a red **`Fetch Failed`** chip appears visibly, and the run **still completes** using the remaining healthy sources."

---

## 5. Webhook Fault Isolation & Guardrails (1 min)

**A. Webhook Retries (Right Sidebar)**:
1. Under **Webhook Receiver**, open **`Simulate delivery failures`** → click **`Fail Next 2`**.
2. Ask **`Who founded Oracle?`** → **Send**.
> "Run completion, outbox insert, and slot release commit in **one atomic transaction**. Even while the receiver returns HTTP `500`, the **answer renders immediately** — and the outbox retries asynchronously (`2s`, `4s`) with **HMAC-SHA256** signing until it hits **`200 HMAC OK` — `DELIVERED`**." *(Click **Healthy** to reset.)*

**B. Idempotency & SSRF (Bottom `Developer options`)**:
- Copy `request_id`, submit **`Who founded Oracle?`**, then submit again with the **same `request_id` + same question** → amber **`Idempotent replay`** toast (`200`, no duplicate run).
- Change the question with the **same `request_id`** → red **`409 Conflict`** toast.
- Put `http://169.254.169.254/latest/meta-data/` in `callback_url` → instant **`422` SSRF block**. *(Clear field.)*

---

## 6. Closing — Debugging the Agent (30 sec)

**Click `Debug` on any turn card**:
> "Every run records a full structured trace in `run_events` — every `LLM_TURN` (model, latency, tokens, fallback, tools offered vs. called), search, ingest, citation check, audit, and webhook delivery. Zero guesswork when debugging."
