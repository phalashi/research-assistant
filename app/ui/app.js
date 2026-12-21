(() => {
  const genId = (prefix) => `${prefix}_${crypto.randomUUID().replace(/-/g, "").slice(0, 12)}`;
  const STORAGE_KEY = "ra_active_session_id";
  const TERMINAL_RUN_STATES = new Set(["COMPLETED", "COMPLETED_WITH_GAPS", "FAILED"]);
  const TERMINAL_NOTIF_STATES = new Set(["DELIVERED", "FAILED"]);

  let activeSessionId = localStorage.getItem(STORAGE_KEY) || genId("sess");
  localStorage.setItem(STORAGE_KEY, activeSessionId);

  const openStreams = new Map();
  const turnState = new Map();
  let cachedKbArticles = [];

  const els = {
    healthPill: document.getElementById("health-pill"),
    sessionBadge: document.getElementById("session-badge"),
    aboutBtn: document.getElementById("about-btn"),
    newChatBtn: document.getElementById("new-chat-btn"),
    chatFeed: document.getElementById("chat-feed"),
    emptyState: document.getElementById("empty-state"),
    chatForm: document.getElementById("chat-form"),
    questionInput: document.getElementById("question-input"),
    requestIdInput: document.getElementById("request-id-input"),
    callbackUrlInput: document.getElementById("callback-url-input"),
    demoCodeInput: document.getElementById("demo-code-input"),
    sessionsList: document.getElementById("sessions-list"),
    sessionsCount: document.getElementById("sessions-count"),
    slotsList: document.getElementById("slots-list"),
    kbFilter: document.getElementById("kb-filter"),
    kbList: document.getElementById("kb-list"),
    kbCount: document.getElementById("kb-count"),
    receiverMode: document.getElementById("receiver-mode"),
    deliveriesList: document.getElementById("deliveries-list"),
    refreshSystemBtn: document.getElementById("refresh-system-btn"),
    modalBackdrop: document.getElementById("modal-backdrop"),
    modalTitle: document.getElementById("modal-title"),
    modalBody: document.getElementById("modal-body"),
    modalClose: document.getElementById("modal-close"),
    toastContainer: document.getElementById("toast-container"),
  };

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function showToast(message, variant = "info") {
    const el = document.createElement("div");
    el.className = `toast ${variant}`;
    el.textContent = message;
    els.toastContainer.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, 4500);
  }

  function statusPillClass(status) {
    if (status === "COMPLETED" || status === "DELIVERED" || status === "READY") return "pill-ok";
    if (status === "COMPLETED_WITH_GAPS" || status === "RETRYING" || status === "QUEUED") return "pill-warn";
    if (status === "FAILED") return "pill-err";
    return "pill-info";
  }

  function resetDraftRequestId() {
    els.requestIdInput.value = genId("req");
  }

  function updateSessionBadge() {
    els.sessionBadge.textContent = `Session: ${activeSessionId}`;
    localStorage.setItem(STORAGE_KEY, activeSessionId);
  }

  function closeStream(runId) {
    const es = openStreams.get(runId);
    if (es) {
      es.close();
      openStreams.delete(runId);
    }
  }

  function closeAllStreams() {
    for (const es of openStreams.values()) es.close();
    openStreams.clear();
  }

  function updateComposerPlaceholder() {
    els.questionInput.placeholder =
      turnState.size > 0
        ? "Who are its founders? ..."
        : "What is Birla AI? ...";
  }

  function startNewChat() {
    closeAllStreams();
    turnState.clear();
    activeSessionId = genId("sess");
    updateSessionBadge();
    resetDraftRequestId();
    updateComposerPlaceholder();
    els.chatFeed.innerHTML = "";
    els.chatFeed.appendChild(els.emptyState);
    els.emptyState.style.display = "block";
    els.questionInput.focus();
    refreshSystemPanels();
  }

  function ensureTurnCard(runId, question, requestId, status, createdAt = null) {
    els.emptyState.style.display = "none";
    let card = document.getElementById(`turn-${runId}`);
    if (!card) {
      card = document.createElement("article");
      card.className = "turn-card";
      card.id = `turn-${runId}`;
      els.chatFeed.appendChild(card);
    }
    if (!turnState.has(runId)) {
      turnState.set(runId, {
        runId,
        question,
        requestId,
        status,
        startedMs: createdAt ? Date.parse(createdAt) || Date.now() : Date.now(),
        liveNote: status === "QUEUED" ? "Waiting for an available execution slot..." : "Researching...",
        events: [],
        detail: null,
      });
    }
    renderTurnCard(runId);
    updateComposerPlaceholder();
    els.chatFeed.scrollTop = els.chatFeed.scrollHeight;
  }

  function renderTurnCard(runId) {
    const st = turnState.get(runId);
    const card = document.getElementById(`turn-${runId}`);
    if (!st || !card) return;

    const d = st.detail;
    const status = d ? d.status : st.status;
    const isActive = !TERMINAL_RUN_STATES.has(status);
    const budgets = d?.budgets;

    const budgetHtml = budgets
      ? `<div class="budget-bar">
           <span>Searches: <strong>${budgets.searches_used}/${budgets.searches_max}</strong></span>
           <span>Fetches: <strong>${budgets.fetches_used}/${budgets.fetches_max}</strong></span>
           <span>Failures: <strong>${budgets.fetch_failures}/${budgets.fetch_failures_max}</strong></span>
           <span>Turns: <strong>${budgets.turns_used}/${budgets.turns_max}</strong></span>
         </div>`
      : "";

    const elapsedSec = Math.max(0, Math.floor((Date.now() - st.startedMs) / 1000));
    const liveHtml = isActive
      ? `<div class="live-status">
           <span class="spinner"></span>
           <span>${esc(st.liveNote)}</span>
           <span class="mono muted" style="margin-left:auto;">${elapsedSec}s</span>
         </div>`
      : "";

    const timelineHtml = st.events
      .map((evt) => {
        const t = evt.event_type;
        const p = evt.payload || {};
        if (t === "SEARCH_EXECUTED") {
          return `<span class="event-chip search">Search #${p.search_ordinal}: "${esc(p.query)}" (${p.result_count})</span>`;
        }
        if (t === "ARTICLE_INGESTED") {
          return `<span class="event-chip">Ingested: ${esc(p.title)} (${p.passage_count}p)</span>`;
        }
        if (t === "ARTICLE_REUSED_CACHE") {
          return `<span class="event-chip cache">Cache Hit: ${esc(p.title)}</span>`;
        }
        if (t === "ARTICLE_WAITED_SINGLEFLIGHT") {
          return `<span class="event-chip cache">SingleFlight Shared: ${esc(p.title)}</span>`;
        }
        if (t === "ARTICLE_FETCH_FAILED") {
          return `<span class="event-chip fail">Fetch Failed: ${esc(p.error || p.canonical_url)}</span>`;
        }
        if (t === "URL_POLICY_REJECTED") {
          return `<span class="event-chip fail">Policy Blocked: ${esc(p.code)}</span>`;
        }
        if (t === "PASSAGES_RETRIEVED") {
          return `<span class="event-chip">KB Retrieve (${p.count}): "${esc(p.query)}"</span>`;
        }
        if (t === "LLM_RATE_LIMITED") {
          if (p.action === "failover") {
            return `<span class="event-chip warn">Rate Limit → Failover (${esc(p.fallback_model)})</span>`;
          }
          return `<span class="event-chip warn">Rate Limit (${p.status_code}) · retry in ${p.retry_after_sec}s</span>`;
        }
        if (t === "CITATION_REPAIR_REQUESTED") {
          return `<span class="event-chip fail">Citation Repair Requested</span>`;
        }
        return "";
      })
      .filter(Boolean)
      .join("");

    let bodyHtml = "";
    if (d?.error) {
      bodyHtml = `
        <div class="alert-err">
          <strong>Run Error (${esc(d.error.code)}):</strong> ${esc(d.error.message)}
          <div style="margin-top:8px;">
            <button class="btn btn-sm btn-primary" data-retry-question="${esc(runId)}">Retry Question</button>
          </div>
        </div>`;
    } else if (d?.answer) {
      const ans = d.answer;
      const claimsHtml = (ans.claims || [])
        .map((c) => {
          const pills = (c.citations || [])
            .map(
              (h) =>
                `<button type="button" class="cite-pill" data-cite-run="${esc(runId)}" data-cite-handle="${esc(h)}">[${esc(h)}]</button>`
            )
            .join("");
          return `<li>${esc(c.text)} ${pills}</li>`;
        })
        .join("");
      const citesHtml = (ans.citations || [])
        .map(
          (c) =>
            `<li>
               <button type="button" class="cite-pill" data-cite-run="${esc(runId)}" data-cite-handle="${esc(c.handle)}">[${esc(c.handle)}]</button>
               <span class="pill ${c.is_wikipedia ? "pill-wiki" : "pill-web"}">${c.is_wikipedia ? "Wiki" : "Web"}</span>
               <a href="${esc(c.canonical_url)}" target="_blank" rel="noopener">${esc(c.title)}</a>
               <span class="muted">(${esc(c.section_title)})</span>
             </li>`
        )
        .join("");
      const gapsHtml = (ans.gaps || []).length
        ? `<h4>Identified Gaps</h4><ul>${ans.gaps.map((g) => `<li>${esc(g)}</li>`).join("")}</ul>`
        : "";

      let assessHtml = `<div class="subcard"><h4>System Assessment</h4><p class="muted">Pending...</p></div>`;
      if (d.assessment) {
        const a = d.assessment;
        const conf = a.confidence || {};
        const warnHtml = conf.overconfidence_warning
          ? `<div class="alert-warn"><strong>Overconfidence Warning:</strong> ${esc(conf.verdict_note)}</div>`
          : `<p class="muted">${esc(conf.verdict_note || "")}</p>`;
        const auditsHtml = (a.claim_audits || [])
          .map((ca) => {
            const unsup = ca.unsupported_figures?.length
              ? `<span class="pill pill-err">UNSUPPORTED: ${esc(ca.unsupported_figures.join(", "))}</span>`
              : "";
            const misattr = ca.misattributed_figures?.length
              ? `<span class="pill pill-warn">SEE ${esc(ca.misattributed_figures.map((m) => `${m.figure}→${m.found_in}`).join(", "))}</span>`
              : "";
            return `<li>
               <span class="pill ${ca.support_strength === "strong" ? "pill-ok" : ca.support_strength === "partial" ? "pill-warn" : "pill-err"}">${esc(ca.support_strength)}</span>
               Claim #${ca.claim_index + 1} (overlap ${Math.round((ca.overlap_ratio || 0) * 100)}%)
               ${unsup} ${misattr}
             </li>`;
          })
          .join("");
        const sysGapsHtml = (a.coverage?.system_gaps || []).length
          ? `<h4>System-Detected Gaps</h4><ul>${a.coverage.system_gaps.map((g) => `<li>${esc(g)}</li>`).join("")}</ul>`
          : "";

        const scorePct = Math.round((conf.score || 0) * 100);
        const barCls =
          conf.system_computed === "high"
            ? "score-high"
            : conf.system_computed === "medium"
            ? "score-med"
            : "score-low";
        assessHtml = `
          <div class="subcard">
            <h4>System Assessment (Independent Audit)</h4>
            <p>
              LLM: <span class="pill pill-muted">${esc(conf.llm_reported)}</span>
              &nbsp;vs&nbsp;
              System: <span class="pill ${statusPillClass(conf.system_computed === "high" ? "COMPLETED" : conf.system_computed === "medium" ? "QUEUED" : "FAILED")}">${esc(conf.system_computed)} (${scorePct}%)</span>
            </p>
            <div class="score-bar-track"><div class="score-bar-fill ${barCls}" style="width:${scorePct}%"></div></div>
            ${warnHtml}
            <ul>${auditsHtml}</ul>
            ${sysGapsHtml}
          </div>`;
      }

      bodyHtml = `
        <div class="answer-grid">
          <div class="subcard">
            <h4>Verified Answer</h4>
            <p>${esc(ans.summary)}</p>
            ${claimsHtml ? `<h4>Claims</h4><ul>${claimsHtml}</ul>` : ""}
            ${citesHtml ? `<h4>Hydrated Sources</h4><ul>${citesHtml}</ul>` : ""}
            ${gapsHtml}
          </div>
          ${assessHtml}
        </div>`;
    }

    let notifHtml = "";
    if (d?.notification) {
      const n = d.notification;
      const retryBtn =
        n.status === "FAILED"
          ? `<button class="btn btn-sm" data-retry-run="${esc(runId)}">Retry Webhook</button>`
          : "";
      notifHtml = `
        <div class="notif-strip">
          <div>
            Webhook: <span class="pill ${statusPillClass(n.status)}">${esc(n.status)}</span>
            <span class="mono">attempt ${n.attempt_count}/${n.max_attempts}</span>
            ${n.last_error ? `<span class="muted">(${esc(n.last_error)})</span>` : ""}
          </div>
          ${retryBtn}
        </div>`;
    }

    const copyBtn = d?.answer
      ? `<button class="btn btn-sm" data-copy-md="${esc(runId)}">Copy MD</button>`
      : "";

    card.innerHTML = `
      <div class="turn-header">
        <div class="turn-question">${esc(st.question)}</div>
        <div class="turn-meta">
          <span class="pill ${statusPillClass(status)}">${esc(status)}</span>
          <span class="mono muted">${esc(runId)}</span>
          ${copyBtn}
          <button class="btn btn-sm" data-debug-run="${esc(runId)}">Debug</button>
        </div>
      </div>
      ${liveHtml}
      ${budgetHtml}
      ${timelineHtml ? `<div class="timeline">${timelineHtml}</div>` : ""}
      ${bodyHtml}
      ${notifHtml}
    `;
  }

  async function fetchRunDetail(runId) {
    const resp = await fetch(`/v1/runs/${encodeURIComponent(runId)}`);
    if (!resp.ok) return;
    const data = await resp.json();
    const st = turnState.get(runId);
    if (st) {
      st.detail = data;
      st.status = data.status;
      renderTurnCard(runId);
      if (
        TERMINAL_RUN_STATES.has(data.status) &&
        (!data.notification || TERMINAL_NOTIF_STATES.has(data.notification.status))
      ) {
        closeStream(runId);
      }
    }
  }

  function attachSSE(runId) {
    if (openStreams.has(runId)) return;
    const es = new EventSource(`/v1/runs/${encodeURIComponent(runId)}/events`);
    openStreams.set(runId, es);

    const handleEvent = (ev) => {
      try {
        const parsed = JSON.parse(ev.data);
        const st = turnState.get(runId);
        if (!st) return;
        if (!st.events.some((e) => e.seq_id === parsed.seq_id)) {
          st.events.push(parsed);
        }
        const t = parsed.event_type;
        const p = parsed.payload || {};
        if (t === "SLOT_CLAIMED") {
          st.status = "RUNNING";
          st.liveNote = `Claimed Slot ${p.slot_id} — starting research...`;
        } else if (t === "SEARCH_EXECUTED") {
          st.liveNote = `Searched "${p.query}" (${p.result_count} results)...`;
        } else if (t === "ARTICLE_INGESTED" || t === "ARTICLE_REUSED_CACHE") {
          st.liveNote = `Indexed "${p.title}" — analyzing passages...`;
        } else if (t === "LLM_TURN") {
          st.liveNote = `Completed Turn ${p.turn_number} (${p.model})...`;
        } else if (t === "LLM_RATE_LIMITED") {
          st.liveNote =
            p.action === "failover"
              ? `Rate limited (${p.status_code}) — switching to fallback ${p.fallback_model}...`
              : `Rate limited (${p.status_code}) — waiting ${p.retry_after_sec}s before retry #${p.attempt}...`;
        }
        renderTurnCard(runId);

        if (
          t === "SLOT_CLAIMED" ||
          t === "ARTICLE_INGESTED" ||
          t === "ARTICLE_REUSED_CACHE" ||
          t === "RUN_COMPLETED" ||
          t === "RUN_FAILED" ||
          t === "NOTIFICATION_UPDATED"
        ) {
          if (t === "RUN_COMPLETED" || t === "RUN_FAILED" || t === "NOTIFICATION_UPDATED") {
            fetchRunDetail(runId);
          }
          refreshSystemPanels();
        }
      } catch {
        // Ignore malformed frames
      }
    };

    const eventTypes = [
      "RUN_CREATED",
      "SLOT_CLAIMED",
      "RUN_STARTED",
      "LLM_TURN",
      "LLM_RATE_LIMITED",
      "SEARCH_EXECUTED",
      "ARTICLE_INGESTED",
      "ARTICLE_REUSED_CACHE",
      "ARTICLE_WAITED_SINGLEFLIGHT",
      "ARTICLE_FETCH_FAILED",
      "URL_POLICY_REJECTED",
      "PASSAGES_RETRIEVED",
      "CITATION_REPAIR_REQUESTED",
      "ASSESSMENT_COMPUTED",
      "RUN_COMPLETED",
      "RUN_FAILED",
      "NOTIFICATION_UPDATED",
    ];
    for (const type of eventTypes) {
      es.addEventListener(type, handleEvent);
    }
  }

  async function submitQuestionText(question, customRequestId = null) {
    const trimmed = question.trim();
    if (!trimmed) return;

    const requestId = customRequestId || els.requestIdInput.value.trim() || genId("req");
    const callbackUrl = els.callbackUrlInput.value.trim() || null;
    const demoCode = els.demoCodeInput.value.trim();

    const headers = { "Content-Type": "application/json" };
    if (demoCode) headers["X-Demo-Access-Code"] = demoCode;

    const body = { request_id: requestId, session_id: activeSessionId, question: trimmed };
    if (callbackUrl) body.callback_url = callbackUrl;

    const resp = await fetch("/v1/runs", {
      method: "POST",
      headers,
      body: JSON.stringify(body),
    });
    const data = await resp.json();

    if (!resp.ok) {
      const msg = data?.error?.message || data?.detail || JSON.stringify(data);
      showToast(`Request rejected (${resp.status}): ${msg}`, "err");
      return;
    }

    if (resp.headers.get("Idempotent-Replayed") === "true" || data.replayed) {
      showToast(`Idempotent replay: reused existing run ${data.run_id}`, "warn");
    }

    els.questionInput.value = "";
    resetDraftRequestId();
    ensureTurnCard(data.run_id, trimmed, data.request_id, data.status);
    attachSSE(data.run_id);
    fetchRunDetail(data.run_id);
    refreshSystemPanels();
  }

  async function submitQuestion(e) {
    e.preventDefault();
    await submitQuestionText(els.questionInput.value);
  }

  async function loadSession(sessionId) {
    closeAllStreams();
    turnState.clear();
    activeSessionId = sessionId;
    updateSessionBadge();
    resetDraftRequestId();
    els.chatFeed.innerHTML = "";
    els.chatFeed.appendChild(els.emptyState);

    const resp = await fetch(`/v1/runs?session_id=${encodeURIComponent(sessionId)}&limit=50`);
    if (!resp.ok) return;
    const data = await resp.json();
    const runs = (data.runs || []).slice().reverse(); // oldest first
    if (!runs.length) {
      els.emptyState.style.display = "block";
      refreshSystemPanels();
      return;
    }

    for (const r of runs) {
      ensureTurnCard(r.run_id, r.question, r.request_id, r.status, r.created_at);
      await fetchRunDetail(r.run_id);
      if (TERMINAL_RUN_STATES.has(r.status)) {
        const dbgResp = await fetch(`/v1/runs/${encodeURIComponent(r.run_id)}/debug`);
        if (dbgResp.ok) {
          const dbg = await dbgResp.json();
          const st = turnState.get(r.run_id);
          if (st) {
            st.events = dbg.events || [];
            renderTurnCard(r.run_id);
          }
        }
      } else {
        attachSSE(r.run_id);
      }
    }
    refreshSystemPanels();
  }

  function renderKbList() {
    const q = (els.kbFilter?.value || "").trim().toLowerCase();
    const arts = q
      ? cachedKbArticles.filter(
          (a) =>
            (a.title || "").toLowerCase().includes(q) ||
            (a.canonical_url || "").toLowerCase().includes(q)
        )
      : cachedKbArticles;

    els.kbCount.textContent = String(cachedKbArticles.length);
    els.kbList.innerHTML = arts.length
      ? arts
          .map(
            (a) =>
              `<div class="list-item clickable" data-kb-article="${esc(a.article_id)}">
                 <div>
                   <span class="pill ${a.is_wikipedia ? "pill-wiki" : "pill-web"}">${a.is_wikipedia ? "Wiki" : "Web"}</span>
                   <strong>${esc(a.title || a.canonical_url)}</strong>
                 </div>
                 <div class="muted mono">${esc(a.status)} · ${a.passage_count} passages · ${a.alias_count} aliases</div>
               </div>`
          )
          .join("")
      : `<div class="muted" style="font-size:12px;">${q ? "No matching articles." : "Collection is empty."}</div>`;
  }

  async function refreshSystemPanels() {
    const fetchJson = async (url) => {
      const resp = await fetch(url, { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      return resp.json();
    };

    const [hRes, sRes, kRes, dRes, rRes] = await Promise.allSettled([
      fetchJson("/healthz"),
      fetchJson("/v1/system/slots"),
      fetchJson("/v1/kb/articles"),
      fetchJson("/_webhook-receiver/deliveries"),
      fetchJson("/v1/runs?limit=50"),
    ]);

    if (hRes.status === "fulfilled") {
      const h = hRes.value;
      els.healthPill.textContent = `DB: ${h.database} | Active: ${h.active_slots}/2 | Queued: ${h.queued_runs}`;
      els.healthPill.className = `pill ${h.status === "ok" ? "pill-ok" : "pill-err"}`;
    } else {
      els.healthPill.textContent = "Disconnected";
      els.healthPill.className = "pill pill-err";
    }

    if (rRes.status === "fulfilled" && els.sessionsList && els.sessionsCount) {
      const rData = rRes.value;
      const bySession = new Map();
      for (const run of rData.runs || []) {
        const sid = run.session_id || run.run_id;
        if (!bySession.has(sid)) {
          bySession.set(sid, {
            sessionId: sid,
            latestQuestion: run.question,
            latestStatus: run.status,
            count: 1,
          });
        } else {
          bySession.get(sid).count += 1;
        }
      }
      const sessions = Array.from(bySession.values());
      els.sessionsCount.textContent = String(sessions.length);
      els.sessionsList.innerHTML = sessions.length
        ? sessions
            .map(
              (s) =>
                `<div class="list-item clickable ${s.sessionId === activeSessionId ? "active-session" : ""}" data-session-id="${esc(s.sessionId)}">
                   <div style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;"><strong>${esc(s.latestQuestion)}</strong></div>
                   <div class="muted mono">
                     <span class="pill ${statusPillClass(s.latestStatus)}">${esc(s.latestStatus)}</span>
                     ${s.count} turn${s.count > 1 ? "s" : ""} · ${esc(s.sessionId.slice(0, 14))}
                   </div>
                 </div>`
            )
            .join("")
        : `<div class="muted" style="font-size:12px;">No saved chats yet.</div>`;
    }

    if (sRes.status === "fulfilled" && els.slotsList) {
      const s = sRes.value;
      els.slotsList.innerHTML = (s.slots || [])
        .map(
          (slot) =>
            `<div class="list-item">
               <strong>Slot ${slot.slot_id}</strong>:
               ${slot.run_id ? `<span class="pill pill-info">BUSY</span> <span class="mono">${esc(slot.run_id)}</span>` : `<span class="pill pill-ok">FREE</span>`}
             </div>`
        )
        .join("");
    }

    if (kRes.status === "fulfilled") {
      const k = kRes.value;
      cachedKbArticles = k.articles || [];
      renderKbList();
    }

    if (dRes.status === "fulfilled" && els.receiverMode && els.deliveriesList) {
      const d = dRes.value;
      els.receiverMode.textContent =
        d.mode === "fail_next_n" ? `fail next ${d.remaining_failures}` : d.mode;
      els.receiverMode.className = `pill ${d.mode === "healthy" ? "pill-ok" : "pill-err"}`;
      const list = d.deliveries || [];
      els.deliveriesList.innerHTML = list.length
        ? list
            .slice(0, 12)
            .map(
              (item) =>
                `<div class="list-item">
                   <span class="pill ${item.http_status === 200 ? "pill-ok" : "pill-err"}">${item.http_status}</span>
                   <span class="pill ${item.signature_valid ? "pill-ok" : "pill-err"}">${item.signature_valid ? "HMAC OK" : "HMAC BAD"}</span>
                   <span class="mono">${esc(item.run_id || "")}</span>
                 </div>`
            )
            .join("")
        : `<div class="muted" style="font-size:12px;">No deliveries yet.</div>`;
    }
  }

  function openModal(title, html) {
    els.modalTitle.textContent = title;
    els.modalBody.innerHTML = html;
    els.modalBackdrop.classList.remove("hidden");
  }

  async function openDebugModal(runId) {
    const resp = await fetch(`/v1/runs/${encodeURIComponent(runId)}/debug`);
    if (!resp.ok) return;
    const data = await resp.json();
    const eventsHtml = (data.events || [])
      .map(
        (e) =>
          `<div class="list-item" style="margin-bottom:8px;">
             <div><strong>#${e.seq_id} ${esc(e.event_type)}</strong> <span class="mono muted">${esc(e.created_at)}</span></div>
             <pre>${esc(JSON.stringify(e.payload, null, 2))}</pre>
           </div>`
      )
      .join("");
    openModal(`Agent Debug Trace — ${runId}`, eventsHtml || "<p>No events recorded.</p>");
  }

  async function openArticleModal(articleId) {
    const resp = await fetch(`/v1/kb/articles/${encodeURIComponent(articleId)}`);
    if (!resp.ok) return;
    const data = await resp.json();
    const a = data.article;
    const aliasesHtml = (data.aliases || [])
      .map((al) => `<li><span class="pill pill-muted">${esc(al.alias_type)}</span> <span class="mono">${esc(al.alias_url)}</span></li>`)
      .join("");
    const passagesHtml = (data.passages || [])
      .map(
        (p) =>
          `<div class="list-item" style="margin-bottom:6px;">
             <strong>#${p.chunk_index} — ${esc(p.section_title)}</strong>
             <p style="margin:4px 0 0 0; line-height:1.4;">${esc(p.content)}</p>
           </div>`
      )
      .join("");
    openModal(
      `KB Article — ${a.title || a.canonical_url}`,
      `<p><a href="${esc(a.canonical_url)}" target="_blank" rel="noopener">${esc(a.canonical_url)}</a> (${a.word_count} words)</p>
       <h4>URL Aliases</h4><ul>${aliasesHtml}</ul>
       <h4>Indexed Passages (${data.passages.length})</h4>${passagesHtml}`
    );
  }

  function openCitationPreview(runId, handle) {
    const st = turnState.get(runId);
    const cites = st?.detail?.answer?.citations || [];
    const cite = cites.find((c) => c.handle === handle);
    if (!cite) return;
    openModal(
      `Source [${cite.handle}] — ${cite.title}`,
      `<p>
         <span class="pill ${cite.is_wikipedia ? "pill-wiki" : "pill-web"}">${cite.is_wikipedia ? "Wikipedia" : "Web"}</span>
         <a href="${esc(cite.canonical_url)}" target="_blank" rel="noopener">${esc(cite.canonical_url)}</a>
       </p>
       <p class="muted">Section: <strong>${esc(cite.section_title)}</strong></p>
       <div class="list-item"><p style="margin:0;line-height:1.5;">${esc(cite.excerpt || "(no excerpt)")}</p></div>`
    );
  }

  async function copyAnswerMarkdown(runId) {
    const st = turnState.get(runId);
    const ans = st?.detail?.answer;
    if (!ans) return;
    const lines = [
      `## ${st.question}`,
      "",
      ans.summary,
      "",
      "### Verified Claims",
      ...(ans.claims || []).map((c) => `- ${c.text} [${(c.citations || []).join(", ")}]`),
      "",
      "### Sources",
      ...(ans.citations || []).map(
        (c) => `- [${c.handle}] [${c.title}](${c.canonical_url}) (${c.section_title})`
      ),
    ];
    if ((ans.gaps || []).length) {
      lines.push("", "### Gaps", ...ans.gaps.map((g) => `- ${g}`));
    }
    try {
      await navigator.clipboard.writeText(lines.join("\n"));
      showToast("Copied Markdown answer to clipboard.", "ok");
    } catch {
      showToast("Clipboard copy failed.", "err");
    }
  }

  function openAboutModal() {
    openModal(
      "About Research Assistant",
      `<h4>How It Works</h4>
       <p>
         This assistant starts with an <strong>empty shared PostgreSQL 16 + pgvector knowledge base</strong>.
         When you ask a question, it searches English Wikipedia first (falling back to open-web sources for gaps),
         fetches &amp; chunks articles, indexes passages with both <code>tsvector</code> full-text search and
         <code>pgvector</code> HNSW cosine embeddings (Reciprocal Rank Fusion), and answers strictly using
         verified, database-hydrated <code>[P#]</code> citations.
       </p>
       <h4>Same Chat vs. + New Chat</h4>
       <ul>
         <li><strong>Messaging in the same chat</strong> shares a <code>session_id</code>, loading recent conversation turns so follow-ups like <em>"their exact names"</em> or <em>"tell me about them"</em> resolve automatically.</li>
         <li><strong>+ New Chat</strong> starts a clean <code>session_id</code> with zero prior chat history, while <strong>preserving the shared Knowledge Base</strong> so previously ingested articles are still reused for free (<code>Cache Hit</code>).</li>
       </ul>
       <h4>Engineering Guardrails</h4>
       <ul>
         <li><strong>Independent Research Assessment</strong>: A zero-LLM deterministic auditor checks numeric/date grounding in both claims and summaries, lexical overlap, source diversity, and LLM overconfidence.</li>
         <li><strong>Bounded Concurrency &amp; Budgets</strong>: Max 2 active runs globally (PostgreSQL <code>FOR UPDATE SKIP LOCKED</code>), max 3 searches &amp; 3 external fetches per run, and SSRF protection including redirect hops.</li>
         <li><strong>Reliable Webhook Outbox</strong>: HMAC-SHA256 signed notifications with exponential retries (<code>2s / 4s / 8s / 12s</code>) decoupled from run completion — delivery failures never hide your answer.</li>
       </ul>`
    );
  }

  // Event bindings
  els.chatForm.addEventListener("submit", submitQuestion);
  els.aboutBtn?.addEventListener("click", openAboutModal);
  els.newChatBtn.addEventListener("click", startNewChat);
  els.refreshSystemBtn.addEventListener("click", refreshSystemPanels);
  els.kbFilter?.addEventListener("input", renderKbList);
  els.modalClose.addEventListener("click", () => els.modalBackdrop.classList.add("hidden"));
  els.modalBackdrop.addEventListener("click", (e) => {
    if (e.target === els.modalBackdrop) els.modalBackdrop.classList.add("hidden");
  });

  document.addEventListener("click", async (e) => {
    const chip = e.target.closest("[data-prompt]");
    if (chip) {
      els.questionInput.value = chip.dataset.prompt;
      els.questionInput.focus();
      return;
    }
    const sessEl = e.target.closest("[data-session-id]");
    if (sessEl) {
      await loadSession(sessEl.dataset.sessionId);
      return;
    }
    const retryQ = e.target.closest("[data-retry-question]");
    if (retryQ) {
      const st = turnState.get(retryQ.dataset.retryQuestion);
      if (st) await submitQuestionText(st.question, genId("req"));
      return;
    }
    const citeBtn = e.target.closest("[data-cite-run]");
    if (citeBtn) {
      openCitationPreview(citeBtn.dataset.citeRun, citeBtn.dataset.citeHandle);
      return;
    }
    const copyBtn = e.target.closest("[data-copy-md]");
    if (copyBtn) {
      await copyAnswerMarkdown(copyBtn.dataset.copyMd);
      return;
    }
    const dbg = e.target.closest("[data-debug-run]");
    if (dbg) {
      await openDebugModal(dbg.dataset.debugRun);
      return;
    }
    const kb = e.target.closest("[data-kb-article]");
    if (kb) {
      await openArticleModal(kb.dataset.kbArticle);
      return;
    }
    const retry = e.target.closest("[data-retry-run]");
    if (retry) {
      await fetch(`/v1/runs/${encodeURIComponent(retry.dataset.retryRun)}/notifications/retry`, {
        method: "POST",
      });
      await fetchRunDetail(retry.dataset.retryRun);
      showToast("Webhook retry queued.", "info");
      return;
    }
    const modeBtn = e.target.closest("[data-receiver-mode]");
    if (modeBtn) {
      const mode = modeBtn.dataset.receiverMode;
      const fail_count = mode === "fail_next_n" ? 2 : 0;
      await fetch("/_webhook-receiver/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode, fail_count }),
      });
      await refreshSystemPanels();
      showToast(`Webhook receiver set to '${mode}'.`, "info");
    }
  });

  // Update live elapsed timers every 1s for any active runs.
  setInterval(() => {
    for (const [runId, st] of turnState.entries()) {
      const status = st.detail ? st.detail.status : st.status;
      if (!TERMINAL_RUN_STATES.has(status)) {
        renderTurnCard(runId);
      }
    }
  }, 1000);

  // Visibility-aware background polling (10s when visible, paused when hidden).
  setInterval(() => {
    if (!document.hidden) refreshSystemPanels();
  }, 10000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshSystemPanels();
  });

  updateSessionBadge();
  resetDraftRequestId();
  updateComposerPlaceholder();
  refreshSystemPanels();
  loadSession(activeSessionId);
})();
