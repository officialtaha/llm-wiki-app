const modelSelect = document.getElementById("model-select");
const toolModeSelect = document.getElementById("tool-mode-select");
const createWikiBtn = document.getElementById("create-wiki");
const cleanWikiBtn = document.getElementById("clean-wiki");
const retryIngestBtn = document.getElementById("retry-ingest");
const maintainWikiBtn = document.getElementById("maintain-wiki");
const fileInput = document.getElementById("file-input");
const messagesEl = document.getElementById("messages");
const emptyState = document.getElementById("empty-state");
const form = document.getElementById("chat-form");
const promptEl = document.getElementById("prompt");
const sendBtn = document.getElementById("send-btn");
const statusEl = document.getElementById("status");
const sourcesList = document.getElementById("sources-list");
const pagesList = document.getElementById("pages-list");
const sourcesEmpty = document.getElementById("sources-empty");
const pagesEmpty = document.getElementById("pages-empty");
const wikiMeta = document.getElementById("wiki-meta");
const statusChip = document.getElementById("status-chip");
const sidebar = document.getElementById("sidebar");
const sidebarBackdrop = document.getElementById("sidebar-backdrop");
const toggleSidebar = document.getElementById("toggle-sidebar");
const readerPane = document.getElementById("reader-pane");
const readerTitle = document.getElementById("reader-title");
const readerBody = document.getElementById("reader-body");
const closeReader = document.getElementById("close-reader");
const workspace = document.querySelector(".workspace");
const appEl = document.getElementById("app");
const moreWrap = document.getElementById("more-wrap");
const moreBtn = document.getElementById("more-btn");
const moreMenu = document.getElementById("more-menu");
const activityList = document.getElementById("activity-list");
const activityFeed = document.getElementById("activity-feed");

/** @type {{role: string, content: string}[]} */
let history = [];
let busy = false;
/** @type {Record<string, {best_for: string, tool_capable: boolean}>} */
let modelHints = {};
/** @type {HTMLElement | null} */
let workingBubble = null;

function escapeHtml(text) {
  return String(text)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function renderMarkdown(content) {
  if (typeof marked === "undefined") return escapeHtml(content);
  try {
    if (typeof marked.parse === "function") {
      return marked.parse(content, { async: false });
    }
    return marked(content);
  } catch (_) {
    return escapeHtml(content);
  }
}

function setStatus(text, isError = false) {
  statusEl.textContent = text || "";
  statusEl.classList.toggle("error", Boolean(isError));
}

function updateEmptyState() {
  if (!emptyState) return;
  const hasMessages = messagesEl.querySelector(".msg");
  emptyState.classList.toggle("hidden", Boolean(hasMessages));
}

function currentModelHint() {
  const id = modelSelect.value;
  return modelHints[id] || { best_for: "Untested", tool_capable: false };
}

function confirmAgentModel(eventLabel) {
  const hint = currentModelHint();
  if (hint.tool_capable) return true;
  return window.confirm(
    `Selected model may fail ${eventLabel} (agent tool workflows).\n\n` +
      `${hint.best_for}\n\nContinue anyway?`
  );
}

function clearActivity() {
  if (activityList) activityList.innerHTML = "";
}

function setActivityOpen(open) {
  if (activityFeed) activityFeed.open = open;
}

function pushActivity(text, cls = "") {
  if (!activityList) return;
  const li = document.createElement("li");
  if (cls) li.className = cls;
  li.textContent = text;
  li.title = text;
  activityList.appendChild(li);
  activityList.scrollTop = activityList.scrollHeight;
  setActivityOpen(true);
}

function formatActivityEntry(entry) {
  if (!entry) return "";
  if (entry.type === "tool_call" || entry.type === "hermes_xml" || entry.type === "autofill") {
    const summary = entry.result_summary || "";
    return `${entry.name || "tool"} → ${summary || "ok"}`;
  }
  return `${entry.type || "event"}: ${entry.summary || ""}`;
}

function showWorking(label = "Wiki is working…") {
  clearWorking();
  workingBubble = appendMessage("assistant", label, { working: true });
}

function clearWorking() {
  if (workingBubble && workingBubble.parentNode) {
    workingBubble.parentNode.removeChild(workingBubble);
  }
  workingBubble = null;
}

async function streamAgent(url, { method = "POST", headers = {}, body = null } = {}) {
  clearActivity();
  pushActivity("Starting…");
  setActivityOpen(true);
  const res = await fetch(url, {
    method,
    headers: {
      Accept: "text/event-stream",
      ...(headers || {}),
    },
    body,
  });
  if (!res.ok) {
    const errText = await res.text();
    let msg = errText;
    try {
      msg = JSON.parse(errText).error || errText;
    } catch (_) {
      /* keep text */
    }
    throw new Error(msg || `HTTP ${res.status}`);
  }
  if (!res.body || !(res.headers.get("content-type") || "").includes("text/event-stream")) {
    const data = await res.json();
    if (data.tool_trace) {
      for (const step of data.tool_trace) {
        pushActivity(formatActivityEntry(step), step.ok === false ? "error" : "ok");
      }
    }
    setActivityOpen(false);
    return data;
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let finalPayload = null;
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let sep;
    while ((sep = buffer.indexOf("\n\n")) !== -1) {
      const chunk = buffer.slice(0, sep);
      buffer = buffer.slice(sep + 2);
      let eventName = "message";
      let dataLine = "";
      for (const line of chunk.split("\n")) {
        if (line.startsWith("event:")) eventName = line.slice(6).trim();
        if (line.startsWith("data:")) dataLine += line.slice(5).trim();
      }
      if (!dataLine) continue;
      let data;
      try {
        data = JSON.parse(dataLine);
      } catch (_) {
        continue;
      }
      if (eventName === "tool" || eventName === "status" || eventName === "maintain_start" || eventName === "state") {
        if (eventName === "tool") {
          pushActivity(formatActivityEntry(data), data.ok === false ? "error" : "ok");
        } else {
          pushActivity(`${eventName}: ${data.summary || JSON.stringify(data).slice(0, 80)}`);
        }
      } else if (eventName === "final") {
        finalPayload = data;
        pushActivity("Done", "ok");
      } else if (eventName === "error") {
        throw new Error(data.error || "Agent stream error");
      }
    }
  }
  setActivityOpen(false);
  if (!finalPayload) throw new Error("Stream ended without final event");
  return finalPayload;
}

function appendAgentResult(data, fallback) {
  const body = data.answer || data.summary || data.report || fallback || "Done";
  appendMessage("assistant", body, {
    html: true,
    citations: data.citations || null,
    knowledgeGap: Boolean(data.knowledge_gap),
    savedToWiki: data.saved_to_wiki || null,
  });
}

function setBusy(state) {
  busy = state;
  sendBtn.disabled = state;
  createWikiBtn.disabled = state;
  if (cleanWikiBtn) cleanWikiBtn.disabled = state;
  if (retryIngestBtn) retryIngestBtn.disabled = state;
  if (maintainWikiBtn) maintainWikiBtn.disabled = state;
  promptEl.disabled = state;
  fileInput.disabled = state;
  if (toolModeSelect) toolModeSelect.disabled = state;
  if (moreBtn) moreBtn.disabled = state;
}

function appendMessage(role, content, {
  html = false,
  citations = null,
  knowledgeGap = false,
  savedToWiki = null,
  working = false,
} = {}) {
  const bubble = document.createElement("div");
  bubble.className = `msg ${role}${knowledgeGap ? " gap" : ""}${savedToWiki && !knowledgeGap ? " saved" : ""}${working ? " working" : ""}`;
  const label = document.createElement("span");
  label.className = "role";
  label.textContent =
    role === "user" ? "You" : role === "assistant" ? "Agent" : role === "error" ? "Error" : "System";
  bubble.appendChild(label);

  if (knowledgeGap) {
    const badge = document.createElement("div");
    badge.className = "badge gap-badge";
    badge.textContent = "Knowledge gap";
    bubble.appendChild(badge);
  } else if (savedToWiki) {
    const badge = document.createElement("div");
    badge.className = "badge saved-badge";
    badge.textContent = `Saved to wiki: ${savedToWiki}`;
    bubble.appendChild(badge);
  }

  const body = document.createElement("div");
  body.className = "prose";
  if (html) {
    body.innerHTML = renderMarkdown(content);
  } else {
    body.textContent = content;
  }
  bubble.appendChild(body);

  if (citations && citations.length) {
    const cite = document.createElement("div");
    cite.className = "citations";
    const citeLabel = document.createElement("span");
    citeLabel.className = "cite-label";
    citeLabel.textContent = "Cited:";
    cite.appendChild(citeLabel);
    for (const path of citations) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = path;
      btn.title = `Open ${path}`;
      btn.addEventListener("click", () => openPage(path));
      cite.appendChild(btn);
    }
    bubble.appendChild(cite);
  }

  messagesEl.appendChild(bubble);
  messagesEl.scrollTop = messagesEl.scrollHeight;
  updateEmptyState();
  return bubble;
}

function closeMoreMenu() {
  if (!moreMenu || !moreBtn) return;
  moreMenu.hidden = true;
  moreBtn.setAttribute("aria-expanded", "false");
}

function toggleMoreMenu() {
  if (!moreMenu || !moreBtn) return;
  const open = moreMenu.hidden;
  moreMenu.hidden = !open;
  moreBtn.setAttribute("aria-expanded", open ? "true" : "false");
}

function isMobile() {
  return window.matchMedia("(max-width: 960px)").matches;
}

function closeMobileSidebar() {
  sidebar.classList.remove("open");
  if (sidebarBackdrop) sidebarBackdrop.hidden = true;
}

function openMobileSidebar() {
  sidebar.classList.add("open");
  if (sidebarBackdrop) sidebarBackdrop.hidden = false;
}

async function loadModels() {
  modelSelect.disabled = true;
  try {
    const res = await fetch("/api/models");
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Failed to load models");
    modelHints = data.hints || {};
    modelSelect.innerHTML = '<option value="">Select a model…</option>';
    for (const id of data.models || []) {
      const opt = document.createElement("option");
      opt.value = id;
      const hint = modelHints[id];
      opt.textContent = hint && hint.best_for ? `${id} — ${hint.best_for}` : id;
      modelSelect.appendChild(opt);
    }
    const preferred = data.default_model || "nousresearch/hermes-4-70b";
    if (preferred && [...modelSelect.options].some((o) => o.value === preferred)) {
      modelSelect.value = preferred;
    }
    modelSelect.disabled = false;
    setStatus(`${(data.models || []).length} models available`);
  } catch (err) {
    modelSelect.innerHTML = '<option value="">Could not load models</option>';
    setStatus(err.message || String(err), true);
  }
}

function requireModel() {
  const model = modelSelect.value;
  if (!model) {
    setStatus("Select a model first.", true);
    return null;
  }
  return model;
}

function currentToolMode() {
  const mode = (toolModeSelect && toolModeSelect.value) || "auto";
  return ["auto", "native", "react"].includes(mode) ? mode : "auto";
}

function pageGroup(path) {
  const cleaned = String(path || "").replace(/^wiki\//, "");
  const parts = cleaned.split("/");
  if (parts.length < 2) return "Root";
  return parts[0];
}

async function refreshWikiLists() {
  const [statusRes, sourcesRes, pagesRes] = await Promise.all([
    fetch("/api/wiki/status"),
    fetch("/api/wiki/sources"),
    fetch("/api/wiki/pages"),
  ]);
  const status = await statusRes.json();
  const sourcesData = await sourcesRes.json();
  const pagesData = await pagesRes.json();

  sourcesList.innerHTML = "";
  const sources = sourcesData.sources || [];
  sourcesEmpty.hidden = sources.length > 0;
  for (const src of sources) {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = src.name;
    const meta = document.createElement("span");
    meta.className = "meta";
    meta.textContent = `${src.status === "pending" ? "Needs ingest · " : "Ingested · "}${src.mtime || ""}`.trim();
    btn.appendChild(meta);
    btn.title = `Open raw/${src.name}`;
    btn.addEventListener("click", () => openPage(`raw/${src.name}`, btn));
    li.appendChild(btn);
    sourcesList.appendChild(li);
  }

  pagesList.innerHTML = "";
  const pages = pagesData.pages || [];
  pagesEmpty.hidden = pages.length > 0;
  const groups = new Map();
  for (const page of pages) {
    const group = pageGroup(page.path);
    if (!groups.has(group)) groups.set(group, []);
    groups.get(group).push(page);
  }
  for (const [group, items] of groups) {
    if (groups.size > 1) {
      const header = document.createElement("li");
      header.className = "tree-group";
      header.textContent = group;
      pagesList.appendChild(header);
    }
    for (const page of items) {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = page.title || page.name;
      btn.dataset.path = page.path;
      btn.addEventListener("click", () => openPage(page.path, btn));
      li.appendChild(btn);
      pagesList.appendChild(li);
    }
  }

  if (status.exists) {
    const pending = status.pending_compile || 0;
    wikiMeta.textContent =
      `${status.source_count} sources · ${status.page_count} pages` +
      (pending ? ` · ${pending} need ingest` : "");
    createWikiBtn.hidden = true;
    statusChip.textContent = pending ? `${pending} need ingest` : "Ready";
    statusChip.className = `status-chip ${pending ? "pending" : "ready"}`;
  } else {
    wikiMeta.textContent = "No wiki yet";
    createWikiBtn.hidden = false;
    createWikiBtn.textContent = "Create Wiki";
    statusChip.textContent = "No wiki";
    statusChip.className = "status-chip";
  }
}

async function openPage(path, btn) {
  try {
    const res = await fetch(`/api/wiki/page?path=${encodeURIComponent(path)}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Could not open page");
    readerTitle.textContent = data.title || path;
    const content = data.content || "";
    const looksMarkdown = /\.md$/i.test(path) || content.trimStart().startsWith("#") || content.trimStart().startsWith("---");
    readerBody.innerHTML = looksMarkdown
      ? renderMarkdown(content)
      : `<pre>${escapeHtml(content)}</pre>`;
    readerPane.hidden = false;
    workspace.classList.add("split");
    pagesList.querySelectorAll("button").forEach((el) => el.classList.remove("active"));
    sourcesList.querySelectorAll("button").forEach((el) => el.classList.remove("active"));
    if (btn) btn.classList.add("active");
    if (isMobile()) closeMobileSidebar();
  } catch (err) {
    setStatus(err.message || String(err), true);
  }
}

closeReader.addEventListener("click", () => {
  readerPane.hidden = true;
  workspace.classList.remove("split");
  pagesList.querySelectorAll("button").forEach((el) => el.classList.remove("active"));
  sourcesList.querySelectorAll("button").forEach((el) => el.classList.remove("active"));
});

toggleSidebar.addEventListener("click", () => {
  if (isMobile()) {
    if (sidebar.classList.contains("open")) closeMobileSidebar();
    else openMobileSidebar();
  } else {
    sidebar.classList.toggle("collapsed");
    appEl.classList.toggle("sidebar-collapsed");
  }
});

if (sidebarBackdrop) {
  sidebarBackdrop.addEventListener("click", closeMobileSidebar);
}

if (moreBtn) {
  moreBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    toggleMoreMenu();
  });
}

document.addEventListener("click", (event) => {
  if (moreWrap && !moreWrap.contains(event.target)) closeMoreMenu();
});

createWikiBtn.addEventListener("click", async () => {
  if (!requireModel()) return;
  setBusy(true);
  setStatus("Creating wiki…");
  showWorking("Creating wiki…");
  try {
    const res = await fetch("/api/wiki/create", { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Create failed");
    clearWorking();
    appendMessage(
      "system",
      data.message || "Wiki created. Add a source — the agent will ingest it — then ask a question.",
      { html: true }
    );
    await refreshWikiLists();
    setStatus("Wiki ready");
  } catch (err) {
    clearWorking();
    appendMessage("error", err.message || String(err));
    setStatus("Create failed", true);
  } finally {
    setBusy(false);
  }
});

async function runCleanWiki() {
  closeMoreMenu();
  const ok = window.confirm(
    "Delete the entire knowledge base?\n\nThis removes all uploaded sources and wiki pages. You will need to create the wiki again."
  );
  if (!ok) return;

  setBusy(true);
  setStatus("Cleaning knowledge base…");
  try {
    const res = await fetch("/api/wiki/clean", { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Clean failed");
    history = [];
    messagesEl.querySelectorAll(".msg").forEach((el) => el.remove());
    updateEmptyState();
    closeReader.click();
    clearActivity();
    appendMessage(
      "system",
      data.message || "Knowledge base cleared. Create a wiki to start again.",
      { html: true }
    );
    await refreshWikiLists();
    setStatus("Knowledge base cleared");
  } catch (err) {
    appendMessage("error", err.message || String(err));
    setStatus("Clean failed", true);
  } finally {
    setBusy(false);
  }
}

async function runMaintainWiki() {
  closeMoreMenu();
  const model = requireModel();
  if (!model) return;
  if (!confirmAgentModel("maintain")) return;

  setBusy(true);
  appendMessage("user", "Maintain the wiki");
  showWorking("Agent maintain running…");
  setStatus("Agent maintain running…");
  try {
    const data = await streamAgent("/api/wiki/lint?stream=1", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model, stream: true, tool_mode: currentToolMode() }),
    });
    clearWorking();
    let detail = data.report || data.summary || "Maintain complete";
    if (data.applied && data.applied.length) {
      detail += "\n\n**Fixes applied:**\n" + data.applied.map((x) => `- ${x}`).join("\n");
    }
    appendAgentResult({ ...data, answer: detail }, "Maintain complete");
    await refreshWikiLists();
    setStatus("Maintain complete");
  } catch (err) {
    clearWorking();
    appendMessage("error", err.message || String(err));
    setStatus("Maintain failed", true);
  } finally {
    setBusy(false);
  }
}

async function runRetryIngest() {
  closeMoreMenu();
  const model = requireModel();
  if (!model) return;
  if (!confirmAgentModel("ingest")) return;
  setBusy(true);
  appendMessage("user", "Retry pending ingest");
  showWorking("Agent ingest running…");
  setStatus("Agent ingest running…");
  try {
    const data = await streamAgent("/api/wiki/compile?stream=1", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model, stream: true, tool_mode: currentToolMode() }),
    });
    clearWorking();
    let detail = data.summary || data.answer || "Ingest complete";
    if (data.compiled && data.compiled.length) {
      detail +=
        "\n\n" +
        data.compiled
          .map((c) => `**${c.source}** (${c.mode || "ingested"}): ${c.summary || "done"}`)
          .join("\n\n");
    }
    appendAgentResult({ ...data, answer: detail }, "Ingest complete");
    await refreshWikiLists();
    setStatus("Ingest finished");
  } catch (err) {
    clearWorking();
    appendMessage("error", err.message || String(err));
    setStatus("Retry ingest failed", true);
  } finally {
    setBusy(false);
  }
}

if (cleanWikiBtn) cleanWikiBtn.addEventListener("click", runCleanWiki);
if (maintainWikiBtn) maintainWikiBtn.addEventListener("click", runMaintainWiki);
if (retryIngestBtn) retryIngestBtn.addEventListener("click", runRetryIngest);

fileInput.addEventListener("change", async () => {
  const file = fileInput.files && fileInput.files[0];
  fileInput.value = "";
  if (!file) return;
  if (!confirmAgentModel("ingest")) return;
  const model = requireModel();
  if (!model) return;

  setBusy(true);
  appendMessage("user", `Add source: ${file.name}`);
  showWorking("Agent ingesting source…");
  setStatus("Agent ingest running…");
  try {
    const body = new FormData();
    body.append("file", file);
    body.append("model", model);
    body.append("stream", "1");
    body.append("tool_mode", currentToolMode());
    const data = await streamAgent("/api/wiki/ingest?stream=1", { method: "POST", body });
    clearWorking();
    appendAgentResult(data, "Ingest complete.");
    if (data.maintain && data.maintain.summary) {
      appendMessage("system", "Auto-maintain:\n\n" + data.maintain.summary, { html: true });
    }
    await refreshWikiLists();
    setStatus(`Ingest finished (${data.iterations || 0} steps)`);
  } catch (err) {
    clearWorking();
    appendMessage("error", err.message || String(err));
    setStatus("Ingest failed", true);
  } finally {
    setBusy(false);
  }
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (busy) return;
  const model = requireModel();
  const question = promptEl.value.trim();
  if (!model || !question) return;

  promptEl.value = "";
  appendMessage("user", question);
  history.push({ role: "user", content: question });
  setBusy(true);
  showWorking("Thinking…");
  setStatus("Agent ask running…");
  try {
    const data = await streamAgent("/api/chat?stream=1", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        model,
        question,
        history,
        stream: true,
        tool_mode: currentToolMode(),
      }),
    });
    clearWorking();
    appendAgentResult(data, "(empty answer)");
    history.push({ role: "assistant", content: data.answer || data.summary || "" });
    await refreshWikiLists();
    if (data.knowledge_gap) {
      setStatus("Knowledge gap logged");
    } else if (data.saved_to_wiki) {
      setStatus(`Answer saved to ${data.saved_to_wiki}`);
    } else {
      setStatus("Ready");
    }
  } catch (err) {
    history.pop();
    clearWorking();
    appendMessage("error", err.message || String(err));
    setStatus("Chat failed", true);
  } finally {
    setBusy(false);
    promptEl.focus();
  }
});

promptEl.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    form.requestSubmit();
  }
});

window.addEventListener("resize", () => {
  if (!isMobile()) {
    closeMobileSidebar();
  }
});

updateEmptyState();
loadModels();
refreshWikiLists();
