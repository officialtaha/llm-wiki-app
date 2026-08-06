const modelSelect = document.getElementById("model-select");
const createWikiBtn = document.getElementById("create-wiki");
const cleanWikiBtn = document.getElementById("clean-wiki");
const compileWikiBtn = document.getElementById("compile-wiki");
const actionSelect = document.getElementById("action-select");
const fileInput = document.getElementById("file-input");
const messagesEl = document.getElementById("messages");
const form = document.getElementById("chat-form");
const promptEl = document.getElementById("prompt");
const sendBtn = document.getElementById("send-btn");
const statusEl = document.getElementById("status");
const sourcesList = document.getElementById("sources-list");
const pagesList = document.getElementById("pages-list");
const sourcesEmpty = document.getElementById("sources-empty");
const pagesEmpty = document.getElementById("pages-empty");
const wikiMeta = document.getElementById("wiki-meta");
const sidebar = document.getElementById("sidebar");
const toggleSidebar = document.getElementById("toggle-sidebar");
const readerPane = document.getElementById("reader-pane");
const readerTitle = document.getElementById("reader-title");
const readerBody = document.getElementById("reader-body");
const closeReader = document.getElementById("close-reader");
const workspace = document.querySelector(".workspace");
const appEl = document.querySelector(".app");

/** @type {{role: string, content: string}[]} */
let history = [];
let busy = false;
/** @type {Record<string, {best_for: string, tool_capable: boolean}>} */
let modelHints = {};

function setStatus(text, isError = false) {
  statusEl.textContent = text || "";
  statusEl.classList.toggle("error", Boolean(isError));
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

function formatToolTrace(trace) {
  if (!trace || !trace.length) return "";
  const lines = ["", "### Tool trace", ""];
  for (const step of trace) {
    if (step.type === "tool_call") {
      const args = JSON.stringify(step.args || {});
      lines.push(
        `- **[${step.iteration}] ${step.name}** (${step.mode || "?"}): \`${args.slice(0, 200)}\` → ${step.result_summary || ""}`
      );
    } else {
      lines.push(`- **[${step.iteration || "-"}] ${step.type}**: ${step.summary || ""}`);
    }
  }
  return lines.join("\n");
}

function appendAgentResult(data, fallback) {
  const body = (data.answer || data.summary || data.report || fallback || "Done") + formatToolTrace(data.tool_trace);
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
  if (compileWikiBtn) compileWikiBtn.disabled = state;
  promptEl.disabled = state;
  fileInput.disabled = state;
  actionSelect.disabled = state;
}

function appendMessage(role, content, { html = false, citations = null, knowledgeGap = false, savedToWiki = null } = {}) {
  const bubble = document.createElement("div");
  bubble.className = `msg ${role}${knowledgeGap ? " gap" : ""}${savedToWiki && !knowledgeGap ? " saved" : ""}`;
  const label = document.createElement("span");
  label.className = "role";
  label.textContent =
    role === "user" ? "You" : role === "assistant" ? "Wiki" : role === "error" ? "Error" : "System";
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
    body.innerHTML = typeof marked !== "undefined" ? marked.parse(content) : content;
  } else {
    body.textContent = content;
  }
  bubble.appendChild(body);

  if (citations && citations.length) {
    const cite = document.createElement("div");
    cite.className = "citations";
    cite.textContent = "Cited: " + citations.join(", ");
    bubble.appendChild(cite);
  }

  messagesEl.appendChild(bubble);
  messagesEl.scrollTop = messagesEl.scrollHeight;
  return bubble;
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
    const flag = src.status === "pending" ? " · pending" : "";
    btn.textContent = `${src.name}${flag} · ${src.mtime}`;
    btn.title = src.name;
    li.appendChild(btn);
    sourcesList.appendChild(li);
  }

  pagesList.innerHTML = "";
  const pages = pagesData.pages || [];
  pagesEmpty.hidden = pages.length > 0;
  for (const page of pages) {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = page.title || page.name;
    btn.dataset.path = page.path;
    btn.addEventListener("click", () => openPage(page.path, btn));
    li.appendChild(btn);
    pagesList.appendChild(li);
  }

  if (status.exists) {
    const pending = status.pending_compile || 0;
    wikiMeta.textContent = `${status.source_count} sources · ${status.page_count} pages` +
      (pending ? ` · ${pending} pending compile` : "");
    createWikiBtn.textContent = "Wiki ready";
  } else {
    wikiMeta.textContent = "No wiki yet";
    createWikiBtn.textContent = "Create Wiki";
  }
}

async function openPage(path, btn) {
  try {
    const res = await fetch(`/api/wiki/page?path=${encodeURIComponent(path)}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Could not open page");
    readerTitle.textContent = data.title || path;
    readerBody.innerHTML = typeof marked !== "undefined" ? marked.parse(data.content || "") : data.content;
    readerPane.hidden = false;
    workspace.classList.add("split");
    pagesList.querySelectorAll("button").forEach((el) => el.classList.remove("active"));
    if (btn) btn.classList.add("active");
  } catch (err) {
    setStatus(err.message || String(err), true);
  }
}

closeReader.addEventListener("click", () => {
  readerPane.hidden = true;
  workspace.classList.remove("split");
  pagesList.querySelectorAll("button").forEach((el) => el.classList.remove("active"));
});

toggleSidebar.addEventListener("click", () => {
  if (window.matchMedia("(max-width: 960px)").matches) {
    sidebar.classList.toggle("open");
  } else {
    sidebar.classList.toggle("collapsed");
    appEl.classList.toggle("sidebar-collapsed");
  }
});

createWikiBtn.addEventListener("click", async () => {
  if (!requireModel()) return;
  setBusy(true);
  setStatus("Creating wiki from Karpathy llm-wiki.md…");
  try {
    const res = await fetch("/api/wiki/create", { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Create failed");
    appendMessage(
      "system",
      data.message || "Wiki created. Attach sources to ingest, then ask questions.",
      { html: true }
    );
    await refreshWikiLists();
    setStatus("Wiki ready");
  } catch (err) {
    appendMessage("error", err.message || String(err));
    setStatus("Create failed", true);
  } finally {
    setBusy(false);
  }
});

cleanWikiBtn.addEventListener("click", async () => {
  const ok = window.confirm(
    "Delete the entire knowledge base?\n\nThis removes all uploaded sources and wiki pages. You will need to click Create Wiki again."
  );
  if (!ok) return;

  setBusy(true);
  setStatus("Cleaning knowledge base…");
  try {
    const res = await fetch("/api/wiki/clean", { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Clean failed");
    history = [];
    messagesEl.innerHTML = "";
    closeReader.click();
    appendMessage(
      "system",
      data.message || "Knowledge base cleared. Click **Create Wiki** to start again.",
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
});

fileInput.addEventListener("change", async () => {
  const file = fileInput.files && fileInput.files[0];
  fileInput.value = "";
  if (!file) return;
  if (!confirmAgentModel("ingest")) return;
  const model = requireModel();
  if (!model) return;

  setBusy(true);
  appendMessage("user", `Attach file: ${file.name}`);
  setStatus("Agent ingest running…");
  try {
    const body = new FormData();
    body.append("file", file);
    body.append("model", model);
    const res = await fetch("/api/wiki/ingest", { method: "POST", body });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Attach failed");
    appendAgentResult(data, "Ingest complete.");
    await refreshWikiLists();
    setStatus(`Ingest finished (${data.iterations || 0} tool calls, mode=${data.mode || "?"})`);
  } catch (err) {
    appendMessage("error", err.message || String(err));
    setStatus("Attach failed", true);
  } finally {
    setBusy(false);
  }
});

compileWikiBtn.addEventListener("click", async () => {
  const model = requireModel();
  if (!model) return;
  if (!confirmAgentModel("ingest")) return;
  setBusy(true);
  appendMessage("user", "Compile / agent-ingest pending sources");
  setStatus("Agent ingest for pending sources…");
  try {
    const res = await fetch("/api/wiki/compile", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Compile failed");
    let detail = data.summary || data.answer || "Compile complete";
    if (data.compiled && data.compiled.length) {
      detail +=
        "\n\n" +
        data.compiled
          .map((c) => `**${c.source}** (${c.mode || "compiled"}): ${c.summary || "done"}`)
          .join("\n\n");
    }
    appendAgentResult({ ...data, answer: detail }, "Compile complete");
    await refreshWikiLists();
    setStatus("Compile finished");
  } catch (err) {
    appendMessage("error", err.message || String(err));
    setStatus("Compile failed", true);
  } finally {
    setBusy(false);
  }
});

actionSelect.addEventListener("change", async () => {
  if (actionSelect.value !== "lint") return;
  const model = requireModel();
  actionSelect.value = "";
  if (!model) return;
  if (!confirmAgentModel("maintain")) return;

  setBusy(true);
  appendMessage("user", "Maintain / lint the wiki");
  setStatus("Agent maintain running…");
  try {
    const res = await fetch("/api/wiki/lint", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Lint failed");
    let detail = data.report || data.summary || "Lint complete";
    if (data.applied && data.applied.length) {
      detail += "\n\n**Fixes applied:**\n" + data.applied.map((x) => `- ${x}`).join("\n");
    }
    appendAgentResult({ ...data, answer: detail }, "Maintain complete");
    await refreshWikiLists();
    setStatus("Maintain complete");
  } catch (err) {
    appendMessage("error", err.message || String(err));
    setStatus("Lint failed", true);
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
  setStatus("Agent ask running…");
  try {
    const res = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model, question, history }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Chat failed");
    appendAgentResult(data, "(empty answer)");
    history.push({ role: "assistant", content: data.answer || data.summary || "" });
    await refreshWikiLists();
    if (data.knowledge_gap) {
      setStatus("Knowledge gap logged to wiki/gaps/");
    } else if (data.saved_to_wiki) {
      setStatus(`Answer saved to ${data.saved_to_wiki}`);
    } else {
      setStatus(`Ready (${data.iterations || 0} tool calls, mode=${data.mode || "?"})`);
    }
  } catch (err) {
    history.pop();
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

appendMessage(
  "system",
  "Create Wiki → Attach file → **Compile into wiki** (copies real content from raw into wiki pages). Questions use **wiki + raw** evidence. Useful answers → `syntheses/`; missing coverage → `gaps/`.",
  { html: true }
);

loadModels();
refreshWikiLists();
