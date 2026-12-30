const STATUS_LABELS = {
  podcast_ready: "Podcast Ready",
  approved: "Approved",
  sent: "Sent",
  pulled: "Sent",
  rejected: "Rejected",
  failed: "Failed",
};

const SOURCE_LABELS = {
  openalex: "OpenAlex",
  arxiv: "ArXiv",
  pdf: "PDF Upload",
  link: "Web Link",
};

const state = {
  db: null,
  papers: [],
  legacyHydrated: false,
  isLocal: false,
  runningJobId: null,
  pollTimer: null,
  filters: {
    search: "",
    status: "all",
    source: "all",
    sort: "newest",
  },
};

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function reconstructAbstract(invertedIndex) {
  if (!invertedIndex || typeof invertedIndex !== "object") return "";
  const words = [];
  for (const [word, positions] of Object.entries(invertedIndex)) {
    if (!Array.isArray(positions)) continue;
    for (const pos of positions) {
      words[pos] = word;
    }
  }
  return words.filter(Boolean).join(" ");
}

function normalizePdfUrl(paper) {
  const url = paper.pdf_url || "";
  if (!url) return "";
  if (url.includes("arxiv.org/abs/")) {
    return url.replace("arxiv.org/abs/", "arxiv.org/pdf/") + ".pdf";
  }
  if (url.includes("arxiv.org/pdf/") && !url.endsWith(".pdf")) {
    return `${url}.pdf`;
  }
  return url;
}

function formatDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleDateString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
  });
}

function buildPaperList(db) {
  const richPapers = db.papers || {};
  const pendingQueue = db.pending_queue || {};
  const byJobId = new Map();

  for (const [jobId, entry] of Object.entries(richPapers)) {
    const isRunningThis = state.runningJobId === jobId;
    let status = entry.status || "sent";
    if (status === "pulled") status = "sent";
    if (state.isLocal && status === "approved" && !entry.notebook_url && !isRunningThis) {
      status = "failed";
    }
    const source = entry.source || (jobId.includes("_") ? jobId.split("_", 1)[0] : "openalex");
    const id = entry.id || (jobId.includes("_") ? jobId.slice(jobId.indexOf("_") + 1) : jobId);
    byJobId.set(jobId, {
      ...entry,
      id,
      source,
      job_id: jobId,
      title: entry.title || (source === "openalex" ? `OpenAlex Paper ${id}` : source === "arxiv" ? `ArXiv Paper ${id}` : jobId),
      authors: entry.authors || (entry.title ? "" : "Loading metadata..."),
      venue: entry.venue || (source === "openalex" ? "OpenAlex" : source === "arxiv" ? "ArXiv Preprint" : ""),
      url: entry.url || (source === "openalex" ? `https://openalex.org/${id}` : source === "arxiv" ? `https://arxiv.org/abs/${id}` : ""),
      pdf_url: entry.pdf_url || (source === "arxiv" ? `https://arxiv.org/pdf/${id}.pdf` : ""),
      status,
      updated_at: entry.updated_at || entry.completed_at || entry.rejected_at || entry.approved_at || entry.pulled_at || "",
      is_legacy: !entry.title && (source === "openalex" || source === "arxiv"),
    });
  }

  for (const [jobId, q] of Object.entries(pendingQueue)) {
    const existing = byJobId.get(jobId) || { job_id: jobId };
    const inferredSource = jobId.includes("_")
      ? jobId.split("_", 1)[0]
      : (q.type && q.type !== "api" ? q.type : "openalex");
    const inferredId = jobId.includes("_") ? jobId.slice(jobId.indexOf("_") + 1) : jobId;
    const source = existing.source && existing.source !== "api" ? existing.source : inferredSource;
    const id = existing.id || inferredId;
    const isRunningThis = state.runningJobId === jobId;
    let status = existing.status === "failed" ? "failed" : "approved";
    if (state.isLocal && status === "approved" && !existing.notebook_url && !isRunningThis) {
      status = "failed";
    }

    byJobId.set(jobId, {
      ...existing,
      id,
      source,
      title: existing.title || q.title || (source === "openalex" ? `OpenAlex Paper ${id}` : source === "arxiv" ? `ArXiv Paper ${id}` : jobId),
      venue: existing.venue || (source === "openalex" ? "OpenAlex" : source === "arxiv" ? "ArXiv Preprint" : ""),
      url: existing.url || (source === "openalex" ? `https://openalex.org/${id}` : source === "arxiv" ? `https://arxiv.org/abs/${id}` : ""),
      pdf_url: existing.pdf_url || (source === "arxiv" ? `https://arxiv.org/pdf/${id}.pdf` : ""),
      status,
      updated_at: existing.updated_at || existing.approved_at || existing.pulled_at || "",
      attempts: q.attempts || 0,
      is_legacy: !existing.title && (source === "openalex" || source === "arxiv"),
    });
  }

  const sent = db.sent_papers || [];
  const knownIds = new Set(Array.from(byJobId.values()).map((p) => p.id));
  for (const rawId of sent) {
    if (knownIds.has(rawId)) continue;
    const isOpenAlex = rawId.startsWith("W");
    const source = isOpenAlex ? "openalex" : "arxiv";
    const jobId = `${source}_${rawId}`;
    if (byJobId.has(jobId)) continue;

    byJobId.set(jobId, {
      job_id: jobId,
      id: rawId,
      source,
      title: isOpenAlex ? `OpenAlex Paper ${rawId}` : `ArXiv Paper ${rawId}`,
      authors: "Loading metadata...",
      venue: isOpenAlex ? "OpenAlex" : "ArXiv Preprint",
      abstract: "",
      url: isOpenAlex ? `https://openalex.org/${rawId}` : `https://arxiv.org/abs/${rawId}`,
      pdf_url: isOpenAlex ? "" : `https://arxiv.org/pdf/${rawId}.pdf`,
      status: "pulled",
      is_legacy: true,
    });
  }

  return Array.from(byJobId.values());
}

async function hydrateLegacyOpenAlex() {
  if (state.legacyHydrated) return;
  state.legacyHydrated = true;

  const legacyOpenAlex = state.papers.filter(
    (p) => p.is_legacy && p.source === "openalex" && p.id
  );
  if (!legacyOpenAlex.length) return;

  const ids = legacyOpenAlex.slice(0, 50).map((p) => p.id).join("|");
  try {
    const res = await fetch(`https://api.openalex.org/works?filter=ids.openalex:${ids}&per-page=50`);
    if (!res.ok) return;
    const data = await res.json();
    const results = new Map((data.results || []).map((w) => [w.id.split("/").pop(), w]));

    let changed = false;
    for (const paper of state.papers) {
      const w = results.get(paper.id);
      if (!w) continue;
      paper.title = w.title || paper.title;
      paper.authors = (w.authorships || [])
        .slice(0, 5)
        .map((a) => a.author?.display_name)
        .filter(Boolean)
        .join(", ") || "Unknown authors";
      paper.venue = w.primary_location?.source?.display_name || "Peer-Reviewed Journal";
      paper.abstract = reconstructAbstract(w.abstract_inverted_index);
      paper.pdf_url = w.open_access?.oa_url || "";
      paper.pulled_at = paper.pulled_at || w.publication_date || "";
      changed = true;
    }

    if (changed) render();
  } catch (err) {
    console.warn("Could not hydrate legacy OpenAlex metadata:", err);
  }
}

function updateStats() {
  const counts = {
    total: state.papers.length,
    podcast_ready: 0,
    approved: 0,
    sent: 0,
    rejected: 0,
    failed: 0,
  };

  for (const p of state.papers) {
    if (p.status === "podcast_ready") counts.podcast_ready++;
    else if (p.status === "approved") counts.approved++;
    else if (p.status === "sent" || p.status === "pulled") counts.sent++;
    else if (p.status === "rejected") counts.rejected++;
    else if (p.status === "failed") counts.failed++;
  }

  document.getElementById("stat-total").textContent = counts.total;
  document.getElementById("stat-ready").textContent = counts.podcast_ready;
  document.getElementById("stat-queued").textContent = counts.approved;
  document.getElementById("stat-sent").textContent = counts.sent;
  document.getElementById("stat-rejected").textContent = counts.rejected;
  document.getElementById("stat-failed").textContent = counts.failed;

  const today = new Date().toISOString().slice(0, 10);
  const dailyCount = state.db?.date === today ? state.db.daily_count || 0 : 0;
  document.getElementById("quota-pill").innerHTML = `Today: <strong>${dailyCount} / 3</strong>`;
}

function getFilteredPapers() {
  const q = state.filters.search.trim().toLowerCase();
  const statusFilter = state.filters.status;
  const sourceFilter = state.filters.source;

  const filtered = state.papers.filter((p) => {
    if (statusFilter !== "all" && p.status !== statusFilter) {
      return false;
    }

    if (sourceFilter !== "all" && p.source !== sourceFilter) {
      return false;
    }

    if (q) {
      const hay = `${p.title} ${p.authors} ${p.venue} ${p.abstract} ${p.id}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  filtered.sort((a, b) => {
    if (state.filters.sort === "title") {
      return (a.title || "").localeCompare(b.title || "");
    }
    const dateA = a.pulled_at || "";
    const dateB = b.pulled_at || "";
    if (state.filters.sort === "oldest") {
      return dateA.localeCompare(dateB);
    }
    return dateB.localeCompare(dateA);
  });

  return filtered;
}

function renderTable() {
  const tbody = document.getElementById("papers-tbody");
  const empty = document.getElementById("empty-state");
  const items = getFilteredPapers();

  if (!items.length) {
    tbody.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }

  empty.classList.add("hidden");
  tbody.innerHTML = items
    .map((p) => {
      const statusLabel = STATUS_LABELS[p.status] || p.status;
      const sourceLabel = SOURCE_LABELS[p.source] || p.source || "Paper";
      const datePulled = formatDate(p.pulled_at);
      const dateApproved = formatDate(p.approved_at);
      const dateUpdated = formatDate(p.updated_at);
      const detailUrl = `#paper/${encodeURIComponent(p.job_id)}`;
      const isRunningThis = state.isLocal && state.runningJobId === p.job_id;

      let reviewBtns = "";
      if (state.isLocal && !isRunningThis) {
        if (p.status === "failed") {
          reviewBtns = `<button class="n-btn n-btn-retry" data-action="approve" data-job-id="${escapeHtml(p.job_id)}" onclick="event.stopPropagation()">↻ Retry</button>
                        <button class="n-btn n-btn-reject" data-action="reject" data-job-id="${escapeHtml(p.job_id)}" onclick="event.stopPropagation()">Reject</button>`;
        } else if (["sent", "pulled", "rejected"].includes(p.status)) {
          reviewBtns = `<button class="n-btn n-btn-approve" data-action="approve" data-job-id="${escapeHtml(p.job_id)}" onclick="event.stopPropagation()">Approve</button>
                        <button class="n-btn n-btn-reject" data-action="reject" data-job-id="${escapeHtml(p.job_id)}" onclick="event.stopPropagation()">Reject</button>`;
        }
      }

      const podcastCell = isRunningThis
        ? `<span class="podcast-loader"><span class="spinner"></span> Generating...</span>`
        : p.notebook_url
          ? `<a class="podcast-link" href="${escapeHtml(p.notebook_url)}" target="_blank" rel="noopener" onclick="event.stopPropagation()">🎧 Open Podcast</a>`
          : `<span class="muted-dash">—</span>`;

      return `
        <tr data-href="${detailUrl}">
          <td class="col-name">
            <div class="paper-name-cell">${escapeHtml(p.title || "Untitled Paper")}</div>
            ${p.venue ? `<div class="paper-sub">${escapeHtml(p.venue)}</div>` : ""}
          </td>
          <td class="col-source">
            <span class="n-pill pill-rejected">${escapeHtml(sourceLabel)}</span>
          </td>
          <td class="col-date">${escapeHtml(datePulled)}</td>
          <td class="col-status">
            <span class="n-pill pill-${escapeHtml(p.status)}">${escapeHtml(statusLabel)}</span>
          </td>
          <td class="col-date">${escapeHtml(dateApproved)}</td>
          <td class="col-date">${escapeHtml(dateUpdated)}</td>
          <td class="col-podcast">${podcastCell}</td>
          <td class="col-open">
            <span class="row-actions">
              ${reviewBtns}
              <a class="n-btn" href="${detailUrl}" onclick="event.stopPropagation()">Open ↗</a>
            </span>
          </td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll("tr").forEach((row) => {
    row.addEventListener("click", () => {
      window.location.hash = row.getAttribute("data-href");
    });
  });

  tbody.querySelectorAll("button[data-action]").forEach((btn) => {
    btn.addEventListener("click", () => {
      handlePaperAction(btn.getAttribute("data-action"), btn.getAttribute("data-job-id"));
    });
  });
}

function renderDetail(jobId) {
  const paper = state.papers.find((p) => p.job_id === jobId);
  const container = document.getElementById("detail-content");
  const crumbDetail = document.getElementById("crumb-detail");
  const crumbTitle = document.getElementById("crumb-title");

  if (!paper) {
    crumbDetail.classList.add("hidden");
    container.innerHTML = `<p>Paper not found. <a href="#/">Return to Paper Talk</a></p>`;
    return;
  }

  crumbDetail.classList.remove("hidden");
  crumbTitle.textContent = paper.title || paper.id;

  const statusLabel = STATUS_LABELS[paper.status] || paper.status;
  const sourceLabel = SOURCE_LABELS[paper.source] || paper.source || "Paper";
  const pdfUrl = normalizePdfUrl(paper);

  const actions = [];
  if (state.isLocal) {
    if (paper.status === "failed") {
      actions.push(
        `<button class="n-btn n-btn-retry" id="detail-approve">↻ Retry Podcast Generation</button>`,
        `<button class="n-btn n-btn-reject" id="detail-reject">❌ Reject</button>`
      );
    } else if (["sent", "pulled", "rejected"].includes(paper.status)) {
      actions.push(
        `<button class="n-btn n-btn-approve" id="detail-approve">✅ Approve &amp; Generate Podcast</button>`,
        `<button class="n-btn n-btn-reject" id="detail-reject">❌ Reject</button>`
      );
    }
  }
  if (paper.notebook_url) {
    actions.push(
      `<a class="n-btn n-btn-primary" href="${escapeHtml(paper.notebook_url)}" target="_blank" rel="noopener">🎧 Listen on NotebookLM</a>`
    );
  }
  if (paper.url) {
    actions.push(
      `<a class="n-btn" href="${escapeHtml(paper.url)}" target="_blank" rel="noopener">📄 Original Paper</a>`
    );
  }
  if (pdfUrl) {
    actions.push(
      `<a class="n-btn" href="${escapeHtml(pdfUrl)}" target="_blank" rel="noopener">⬇️ Open PDF in New Tab</a>`
    );
  }

  const errorBanner = paper.last_error
    ? `<div class="error-callout"><strong>Last pipeline error (attempt ${paper.attempts || 1}):</strong> ${escapeHtml(paper.last_error)}</div>`
    : "";

  const pdfSection = pdfUrl
    ? `
      <div class="pdf-section">
        <h3>Paper PDF</h3>
        <div class="pdf-viewer-wrap">
          <iframe class="pdf-frame" src="${escapeHtml(pdfUrl)}" title="PDF Viewer"></iframe>
        </div>
        <p class="pdf-note">
          If the publisher blocks embedded PDFs, use <a href="${escapeHtml(pdfUrl)}" target="_blank" rel="noopener">Open PDF in New Tab</a> above.
        </p>
      </div>
    `
    : `
      <div class="pdf-section">
        <h3>Paper PDF</h3>
        <p class="pdf-note">
          ${paper.source === "pdf"
            ? "This PDF was uploaded directly to your Telegram bot, so no public PDF URL is stored."
            : "No direct PDF URL is available for this entry."}
        </p>
      </div>
    `;

  container.innerHTML = `
    <h2>${escapeHtml(paper.title || "Untitled Paper")}</h2>

    <div class="props-table">
      <div class="prop-row">
        <div class="prop-key">Status</div>
        <div class="prop-val"><span class="n-pill pill-${escapeHtml(paper.status)}">${escapeHtml(statusLabel)}</span></div>
      </div>
      <div class="prop-row">
        <div class="prop-key">Authors</div>
        <div class="prop-val">${escapeHtml(paper.authors || "Unknown")}</div>
      </div>
      <div class="prop-row">
        <div class="prop-key">Source</div>
        <div class="prop-val">${escapeHtml(sourceLabel)}${paper.venue ? ` · ${escapeHtml(paper.venue)}` : ""}</div>
      </div>
      <div class="prop-row">
        <div class="prop-key">Date Pulled</div>
        <div class="prop-val">${escapeHtml(formatDate(paper.pulled_at))}</div>
      </div>
      <div class="prop-row">
        <div class="prop-key">Date Approved</div>
        <div class="prop-val">${escapeHtml(formatDate(paper.approved_at))}</div>
      </div>
      <div class="prop-row">
        <div class="prop-key">Last Status Update</div>
        <div class="prop-val">${escapeHtml(formatDate(paper.updated_at))}</div>
      </div>
      ${state.isLocal && state.runningJobId === paper.job_id ? `
      <div class="prop-row">
        <div class="prop-key">Link to Podcast</div>
        <div class="prop-val"><span class="podcast-loader"><span class="spinner"></span> Generating...</span></div>
      </div>` : paper.notebook_url ? `
      <div class="prop-row">
        <div class="prop-key">Link to Podcast</div>
        <div class="prop-val"><a class="podcast-link" href="${escapeHtml(paper.notebook_url)}" target="_blank" rel="noopener">🎧 Open in NotebookLM</a></div>
      </div>` : ""}
    </div>

    <div class="detail-actions">${actions.join("")}</div>
    ${errorBanner}

    <div class="callout">
      <h3>Description / Abstract</h3>
      <p>${escapeHtml(paper.abstract || "No abstract recorded for this paper.")}</p>
    </div>

    ${pdfSection}
  `;

  const approveBtn = document.getElementById("detail-approve");
  if (approveBtn) {
    approveBtn.addEventListener("click", () => handlePaperAction("approve", paper.job_id));
  }
  const rejectBtn = document.getElementById("detail-reject");
  if (rejectBtn) {
    rejectBtn.addEventListener("click", () => handlePaperAction("reject", paper.job_id));
  }
}

function render() {
  updateStats();
  const hash = window.location.hash || "#/";
  const listView = document.getElementById("list-view");
  const detailView = document.getElementById("detail-view");
  const crumbDetail = document.getElementById("crumb-detail");

  if (hash.startsWith("#paper/")) {
    const jobId = decodeURIComponent(hash.slice("#paper/".length));
    listView.classList.add("hidden");
    detailView.classList.remove("hidden");
    renderDetail(jobId);
    window.scrollTo({ top: 0, behavior: "instant" });
  } else {
    crumbDetail.classList.add("hidden");
    detailView.classList.add("hidden");
    listView.classList.remove("hidden");
    renderTable();
  }
}

async function loadDatabase() {
  try {
    const res = await fetch(`./paper_database.json?t=${Date.now()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    state.db = await res.json();
    state.papers = buildPaperList(state.db);
    state.legacyHydrated = false;
    render();
    hydrateLegacyOpenAlex();
  } catch (err) {
    document.getElementById("papers-tbody").innerHTML = `
      <tr><td colspan="8">Failed to load <code>paper_database.json</code>: ${escapeHtml(err.message)}</td></tr>
    `;
  }
}

function initTheme() {
  const saved = localStorage.getItem("ptp_theme") || "light";
  document.documentElement.setAttribute("data-theme", saved);
  const btn = document.getElementById("theme-toggle");
  btn.textContent = saved === "dark" ? "☀️" : "🌙";
  btn.addEventListener("click", () => {
    const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("ptp_theme", next);
    btn.textContent = next === "dark" ? "☀️" : "🌙";
  });
}

async function detectLocalCapabilities() {
  try {
    const res = await fetch("/api/capabilities", { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json();
    if (data.local) {
      state.isLocal = true;
      document.getElementById("local-pill").classList.remove("hidden");
      await pollJobStatus();
      if (state.db) {
        state.papers = buildPaperList(state.db);
        render();
      }
    }
  } catch {
    state.isLocal = false;
  }
}

async function handlePaperAction(action, jobId) {
  if (!state.isLocal || !jobId) return;
  const endpoint = action === "approve" ? "/api/approve" : "/api/reject";
  const paper = state.papers.find((p) => p.job_id === jobId) || {};
  try {
    const res = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        job_id: jobId,
        paper: {
          id: paper.id,
          source: paper.source,
          title: paper.title && !paper.title.startsWith("OpenAlex Paper ") && !paper.title.startsWith("ArXiv Paper ") ? paper.title : "",
          authors: paper.authors && paper.authors !== "Loading metadata..." ? paper.authors : "",
          venue: paper.venue,
          abstract: paper.abstract,
          url: paper.url,
          pdf_url: paper.pdf_url,
        },
      }),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      showBanner(data.error || `Failed to ${action} paper.`, true);
      return;
    }
    await loadDatabase();
    if (action === "approve") {
      state.runningJobId = jobId;
      state.papers = buildPaperList(state.db);
      render();
      showBanner(`Started podcast generation for ${jobId}...`, false);
      startJobPolling();
    }
  } catch (err) {
    showBanner(`Request failed: ${err.message}`, true);
  }
}

function showBanner(text, isError) {
  const banner = document.getElementById("job-banner");
  if (!text) {
    banner.classList.add("hidden");
    return;
  }
  banner.textContent = text;
  banner.classList.toggle("is-error", Boolean(isError));
  banner.classList.remove("hidden");
}

function startJobPolling() {
  if (state.pollTimer) clearInterval(state.pollTimer);
  state.pollTimer = setInterval(pollJobStatus, 3000);
}

async function pollJobStatus() {
  if (!state.isLocal) return;
  try {
    const res = await fetch("/api/job-status", { cache: "no-store" });
    if (!res.ok) return;
    const job = await res.json();
    const prevRunning = state.runningJobId;
    state.runningJobId = job.running ? job.job_id : null;

    if (job.running) {
      if (prevRunning !== state.runningJobId && state.db) {
        state.papers = buildPaperList(state.db);
        render();
      }
      showBanner(`⏳ ${job.message || "Generating podcast..."}`, false);
      if (!state.pollTimer) startJobPolling();
    } else {
      if (state.pollTimer) {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
        await loadDatabase();
      } else if (prevRunning !== null && state.db) {
        await loadDatabase();
      }
      if (job.last_error) {
        showBanner(`Last job error: ${job.last_error}`, true);
      } else if (job.message) {
        showBanner(job.message, false);
      }
    }
  } catch {
    // Ignore transient polling errors
  }
}

async function syncAndRefresh() {
  if (state.isLocal) {
    try {
      await fetch("/api/sync", { method: "POST" });
    } catch {
      // Ignore sync error and still reload local JSON
    }
  }
  await loadDatabase();
}

function initControls() {
  document.getElementById("search-input").addEventListener("input", (e) => {
    state.filters.search = e.target.value;
    renderTable();
  });

  document.getElementById("source-filter").addEventListener("change", (e) => {
    state.filters.source = e.target.value;
    renderTable();
  });

  document.getElementById("sort-select").addEventListener("change", (e) => {
    state.filters.sort = e.target.value;
    renderTable();
  });

  document.querySelectorAll(".view-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      state.filters.status = tab.getAttribute("data-status");
      document.querySelectorAll(".view-tab").forEach((t) => {
        t.classList.toggle("active", t === tab);
      });
      renderTable();
    });
  });

  document.getElementById("refresh-btn").addEventListener("click", syncAndRefresh);
  window.addEventListener("hashchange", render);
}

initTheme();
initControls();
loadDatabase();
detectLocalCapabilities();
