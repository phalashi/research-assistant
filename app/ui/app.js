(() => {
  const genId = (prefix) => `${prefix}_${crypto.randomUUID().replace(/-/g, "").slice(0, 12)}`;

  let activeSessionId = genId("sess");
  const openStreams = new Map();
  const turnState = new Map();

  const els = {
    healthPill: document.getElementById("health-pill"),
    sessionBadge: document.getElementById("session-badge"),
    newChatBtn: document.getElementById("new-chat-btn"),
    chatFeed: document.getElementById("chat-feed"),
    emptyState: document.getElementById("empty-state"),
    chatForm: document.getElementById("chat-form"),
    questionInput: document.getElementById("question-input"),
    requestIdInput: document.getElementById("request-id-input"),
    callbackUrlInput: document.getElementById("callback-url-input"),
    demoCodeInput: document.getElementById("demo-code-input"),
    slotsList: document.getElementById("slots-list"),
    kbList: document.getElementById("kb-list"),
    kbCount: document.getElementById("kb-count"),
    receiverMode: document.getElementById("receiver-mode"),
    deliveriesList: document.getElementById("deliveries-list"),
    refreshSystemBtn: document.getElementById("refresh-system-btn"),
    modalBackdrop: document.getElementById("modal-backdrop"),
    modalTitle: document.getElementById("modal-title"),
    modalBody: document.getElementById("modal-body"),
    modalClose: document.getElementById("modal-close"),
  };

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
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
  }

  function closeAllStreams() {
    for (const es of openStreams.values()) es.close();
    openStreams.clear();
  }

  function startNewChat() {
    closeAllStreams();
    turnState.clear();
    activeSessionId = genId("sess");
    updateSessionBadge();
    resetDraftRequestId();
    els.chatFeed.innerHTML = "";
    els.chatFeed.appendChild(els.emptyState);
    els.emptyState.style.display = "block";
    els.questionInput.focus();
  }

  function ensureTurnCard(runId, question, requestId, status) {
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
        events: [],
        detail: null,
      });
    }
    renderTurnCard(runId);
    els.chatFeed.scrollTop = els.chatFeed.scrollHeight;
  }

  function renderTurnCard(runId) {
    const st = turnState.get(runId);
    const card = document.getElementById(`turn-${runId}`);
    if (!st || !card) return;

    const d = st.detail;
    const status = d ? d.status : st.status;
    const budgets = d?.budgets;

    const budgetHtml = budgets
      ? `<div class="budget-bar">
           <span>Searches: <strong>${budgets.searches_used}/${budgets.searches_max}</strong></span>
           <span>Fetches: <strong>${budgets.fetches_used}/${budgets.fetches_max}</strong></span>
           <span>Failures: <strong>${budgets.fetch_failures}/${budgets.fetch_failures_max}</strong></span>
           <span>Turns: <strong>${budgets.turns_used}/${budgets.turns_max}</strong></span>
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
        if (t === "CITATION_REPAIR_REQUESTED") {
          return `<span class="event-chip fail">Citation Repair Requested</span>`;
        }
        return "";
      })
      .filter(Boolean)
      .join("");

    let bodyHtml = "";
    if (d?.error) {
      bodyHtml = `<div class="alert-err"><strong>Run Error (${esc(d.error.code)}):</strong> ${esc(d.error.message)}</div>`;
    } else if (d?.answer) {
      const ans = d.answer;
      const claimsHtml = (ans.claims || [])
        .map((c) => `<li>${esc(c.text)} <span class="mono muted">${esc((c.citations || []).join(", "))}</span></li>`)
        .join("");
      const citesHtml = (ans.citations || [])
        .map(
          (c) =>
            `<li>
               <span class="mono">[${esc(c.handle)}]</span>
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
          .map(
            (ca) =>
              `<li>
                 <span class="pill ${ca.support_strength === "strong" ? "pill-ok" : ca.support_strength === "partial" ? "pill-warn" : "pill-err"}">${esc(ca.support_strength)}</span>
                 Claim #${ca.claim_index + 1} (overlap ${Math.round((ca.overlap_ratio || 0) * 100)}%)
                 ${ca.unsupported_figures?.length ? `<span class="pill pill-err">UNSUPPORTED: ${esc(ca.unsupported_figures.join(", "))}</span>` : ""}
               </li>`
          )
          .join("");
        const sysGapsHtml = (a.coverage?.system_gaps || []).length
          ? `<h4>System-Detected Gaps</h4><ul>${a.coverage.system_gaps.map((g) => `<li>${esc(g)}</li>`).join("")}</ul>`
          : "";

        assessHtml = `
          <div class="subcard">
            <h4>System Assessment (Our Audit)</h4>
            <p>
              LLM: <span class="pill pill-muted">${esc(conf.llm_reported)}</span>
              &nbsp;vs&nbsp;
              System: <span class="pill ${statusPillClass(conf.system_computed === "high" ? "COMPLETED" : conf.system_computed === "medium" ? "QUEUED" : "FAILED")}">${esc(conf.system_computed)} (${conf.score})</span>
            </p>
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

    card.innerHTML = `
      <div class="turn-header">
        <div class="turn-question">${esc(st.question)}</div>
        <div class="turn-meta">
          <span class="pill ${statusPillClass(status)}">${esc(status)}</span>
          <span class="mono muted">${esc(runId)}</span>
          <button class="btn btn-sm" data-debug-run="${esc(runId)}">Debug</button>
        </div>
      </div>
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
        if (parsed.event_type === "SLOT_CLAIMED") st.status = "RUNNING";
        renderTurnCard(runId);

        if (
          parsed.event_type === "RUN_COMPLETED" ||
          parsed.event_type === "RUN_FAILED" ||
          parsed.event_type === "NOTIFICATION_UPDATED"
        ) {
          fetchRunDetail(runId);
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

  async function submitQuestion(e) {
    e.preventDefault();
    const question = els.questionInput.value.trim();
    if (!question) return;

    const requestId = els.requestIdInput.value.trim() || genId("req");
    const callbackUrl = els.callbackUrlInput.value.trim() || null;
    const demoCode = els.demoCodeInput.value.trim();

    const headers = { "Content-Type": "application/json" };
    if (demoCode) headers["X-Demo-Access-Code"] = demoCode;

    const body = { request_id: requestId, session_id: activeSessionId, question };
    if (callbackUrl) body.callback_url = callbackUrl;

    const resp = await fetch("/v1/runs", {
      method: "POST",
      headers,
      body: JSON.stringify(body),
    });
    const data = await resp.json();

    if (!resp.ok) {
      alert(`Request rejected (${resp.status}): ${JSON.stringify(data)}`);
      return;
    }

    els.questionInput.value = "";
    resetDraftRequestId();
    ensureTurnCard(data.run_id, question, data.request_id, data.status);
    attachSSE(data.run_id);
    fetchRunDetail(data.run_id);
    refreshSystemPanels();
  }

  async function refreshSystemPanels() {
    try {
      const [hRes, sRes, kRes, dRes] = await Promise.all([
        fetch("/healthz"),
        fetch("/v1/system/slots"),
        fetch("/v1/kb/articles"),
        fetch("/_webhook-receiver/deliveries"),
      ]);
      if (hRes.ok) {
        const h = await hRes.json();
        els.healthPill.textContent = `DB: ${h.database} | Active: ${h.active_slots}/2 | Queued: ${h.queued_runs}`;
        els.healthPill.className = `pill ${h.status === "ok" ? "pill-ok" : "pill-err"}`;
      }
      if (sRes.ok) {
        const s = await sRes.json();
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
      if (kRes.ok) {
        const k = await kRes.json();
        const arts = k.articles || [];
        els.kbCount.textContent = String(arts.length);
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
          : `<div class="muted" style="font-size:12px;">Collection is empty.</div>`;
      }
      if (dRes.ok) {
        const d = await dRes.json();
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
    } catch {
      els.healthPill.textContent = "Disconnected";
      els.healthPill.className = "pill pill-err";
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

  // Event bindings
  els.chatForm.addEventListener("submit", submitQuestion);
  els.newChatBtn.addEventListener("click", startNewChat);
  els.refreshSystemBtn.addEventListener("click", refreshSystemPanels);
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
    }
  });

  updateSessionBadge();
  resetDraftRequestId();
  refreshSystemPanels();
  setInterval(refreshSystemPanels, 4000);
})();
