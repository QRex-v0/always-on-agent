"use strict";

// ---------- state ----------
const state = {
  me: null,
  conversations: new Map(),
  currentId: null,
  turns: new Map(), // event_id -> turn snapshot (current conversation only)
  live: new Map(), // event_id -> {step, text} streamed text not yet in a snapshot
  openTools: new Map(), // tool id -> open, once the user has toggled it
  sending: false,
  events: null,
  loadSeq: 0,
  view: "chat",
};

const $ = (id) => document.getElementById(id);
const phone = window.matchMedia("(max-width: 760px)");

// ---------- helpers ----------
class ApiError extends Error {
  constructor(status, code, message) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

async function api(path, options = {}) {
  const headers = { Accept: "application/json" };
  if (options.body) headers["Content-Type"] = "application/json";
  let res;
  try {
    res = await fetch(path, { credentials: "same-origin", ...options, headers });
  } catch {
    throw new ApiError(0, "network",
      "Can't reach the server. If this keeps happening, reload the page; your sign-in may have expired.");
  }
  let data = null;
  try { data = await res.json(); } catch { /* not JSON */ }
  if (!res.ok) {
    throw new ApiError(res.status, (data && data.code) || "error", (data && data.error) || `Request failed (${res.status}).`);
  }
  return data;
}

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key === "html") node.innerHTML = value; // only ever given escaped markup
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "dataset") Object.assign(node.dataset, value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function fmtMs(ms) {
  if (ms === null || ms === undefined) return "–";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)} s`;
  return `${Math.floor(ms / 60000)} min ${Math.round((ms % 60000) / 1000)} s`;
}

function fmtUsd(v) { return `$${Number(v).toFixed(2)}`; }
function plural(n, word) { return `${n} ${word}${n === 1 ? "" : "s"}`; }

function relativeTime(iso) {
  if (!iso) return "";
  const then = new Date(iso);
  const s = (Date.now() - then.getTime()) / 1000;
  if (s < 60) return "Now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  if (s < 172800) return "Yesterday";
  return then.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

// Minimal Markdown: code fences, inline code, bold, lists, paragraphs. Escapes first.
function renderMarkdown(src) {
  const parts = String(src).split("```");
  let html = "";
  parts.forEach((part, i) => {
    if (i % 2 === 1) {
      const nl = part.indexOf("\n");
      const firstLine = nl >= 0 ? part.slice(0, nl).trim() : "";
      const code = nl >= 0 && /^[\w+#.-]*$/.test(firstLine) ? part.slice(nl + 1) : part;
      html += `<pre class="md-pre"><code>${esc(code.replace(/\n$/, ""))}</code></pre>`;
    } else {
      html += renderBlocks(part);
    }
  });
  return html;
}

function renderBlocks(text) {
  const out = [];
  let para = [];
  let list = null;
  const flushPara = () => { if (para.length) { out.push(`<p>${para.map(inline).join("<br>")}</p>`); para = []; } };
  const flushList = () => { if (list) { out.push(`<${list.tag}>${list.items.map((x) => `<li>${inline(x)}</li>`).join("")}</${list.tag}>`); list = null; } };
  for (const raw of text.split("\n")) {
    const line = raw.trimEnd();
    const bullet = line.match(/^\s*[-*]\s+(.*)$/);
    const numbered = line.match(/^\s*\d+[.)]\s+(.*)$/);
    if (!line.trim()) { flushPara(); flushList(); continue; }
    if (bullet || numbered) {
      flushPara();
      const tag = bullet ? "ul" : "ol";
      if (!list || list.tag !== tag) { flushList(); list = { tag, items: [] }; }
      list.items.push((bullet || numbered)[1]);
      continue;
    }
    flushList();
    const heading = line.match(/^#{1,6}\s+(.*)$/);
    para.push(heading ? `**${heading[1]}**` : line);
  }
  flushPara();
  flushList();
  return out.join("");
}

function inline(s) {
  return esc(s)
    .replace(/`([^`]+)`/g, '<code class="md-code">$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
}

function scroller() {
  const messages = $("messages");
  return getComputedStyle(messages).overflowY === "auto" ? messages : document.scrollingElement;
}
function nearBottom() {
  const s = scroller();
  const height = s === document.scrollingElement ? window.innerHeight : s.clientHeight;
  return s.scrollHeight - s.scrollTop - height < 120;
}
function scrollToBottom() {
  const s = scroller();
  s.scrollTop = s.scrollHeight;
}

// ---------- header ----------
function renderMe() {
  const me = state.me;
  $("email").textContent = me.email;
  $("brand-name").textContent = me.brand;
  $("product-name").textContent = me.product_name;
  $("sandbox-label").textContent = me.sandbox_label;
  $("dev-badge").hidden = !me.dev_mode;
  document.title = me.product_name;
  renderBudget(me.budget);
}

function renderBudget(b) {
  if (!state.me) return;
  state.me.budget = b;
  const pill = $("budget");
  pill.classList.remove("low", "out");
  if (b.exceeded) {
    pill.textContent = "Daily budget used up";
    pill.classList.add("out");
    pill.title = b.exceeded;
  } else {
    const sharedIsLower = b.global_budget - b.global_spent < b.user_budget - b.user_spent;
    pill.textContent = `Today: ${fmtUsd(b.left)} of ${fmtUsd(b.user_budget)} budget left${sharedIsLower ? " (shared cap)" : ""}`;
    if (b.left < b.user_budget * 0.2) pill.classList.add("low");
    pill.title = `Resets ${new Date(b.resets_at).toLocaleString()}`;
  }
  updateComposer();
}

// ---------- conversation list ----------
function upsertConversation(c) {
  if (c) state.conversations.set(c.id, c);
}

function renderList() {
  const list = $("conversation-list");
  const items = [...state.conversations.values()].sort((a, b) => b.last_activity_at.localeCompare(a.last_activity_at));
  list.replaceChildren(...items.map((c) => el("li", {},
    el("button", {
      type: "button",
      class: "conversation",
      "aria-current": c.id === state.currentId ? "true" : "false",
      dataset: { id: c.id, testid: "conversation-item" },
      onclick: () => { navigate(c.id); $("list-toggle").closest(".sidebar").classList.remove("open"); },
    },
      el("span", { class: "title", text: c.title }),
      el("span", { class: `state ${c.sandbox_state}`, text: c.sandbox_state, dataset: { testid: "sandbox-state" } }),
      el("span", { class: "meta", text: `${relativeTime(c.last_activity_at)} · ${plural(c.steps, "step")}` }),
    ))));
  $("empty-list").hidden = items.length > 0;
  $("conversation-count").textContent = items.length ? `(${items.length})` : "";
}

// ---------- chat ----------
const STATUS_RANK = { pending: 0, running: 1, done: 2, failed: 2 };

function progressKey(t) {
  const toolsDone = t.steps.reduce((n, s) => n + s.tools.filter((x) => x.status !== "running").length, 0);
  const rank = t.status === "pending" && t.attempt > 0 ? 2 : STATUS_RANK[t.status];
  return [t.attempt, rank, t.steps.length, toolsDone];
}

function isNewer(a, b) {
  const ka = progressKey(a), kb = progressKey(b);
  for (let i = 0; i < ka.length; i++) if (ka[i] !== kb[i]) return ka[i] > kb[i];
  return true; // equal progress: take the fresher copy
}

function upsertTurn(t) {
  const old = state.turns.get(t.event_id);
  if (old && !isNewer(t, old)) return false;
  state.turns.set(t.event_id, t);
  const live = state.live.get(t.event_id);
  const lastStep = t.steps.length ? t.steps[t.steps.length - 1].step : 0;
  if (live && (live.attempt < t.attempt || (live.attempt === t.attempt &&
      (live.step <= lastStep || t.status !== "running")))) state.live.delete(t.event_id);
  return true;
}

function sortedTurns() {
  return [...state.turns.values()].sort((a, b) => a.event_id - b.event_id);
}

function renderChat() {
  const stick = nearBottom();
  const conv = state.conversations.get(state.currentId);
  $("chat-title").textContent = conv ? conv.title : "New conversation";
  renderSandboxChip(conv);

  const messages = $("messages");
  const welcome = $("welcome");
  const turns = sortedTurns();
  welcome.hidden = Boolean(state.currentId);
  const nodes = turns.map((t, i) => renderTurn(t, i === turns.length - 1, conv));
  messages.replaceChildren(welcome, ...nodes);
  renderDetails(turns[turns.length - 1]);
  updateComposer();
  if (stick) scrollToBottom();
}

function renderSandboxChip(conv) {
  const chip = $("sandbox-chip");
  if (!conv) { chip.hidden = true; return; }
  chip.hidden = false;
  const last = sortedTurns().filter((t) => t.stats.wake_ms !== null).pop();
  if (conv.sandbox_state === "awake") {
    chip.className = "chip chip-awake";
    chip.textContent = last ? `Sandbox awake · woke in ${fmtMs(last.stats.wake_ms)}` : "Sandbox awake";
  } else {
    chip.className = "chip";
    chip.textContent = "Sandbox asleep";
  }
}

function renderTurn(t, isLast, conv) {
  const node = el("section", { class: "turn", dataset: { eventId: t.event_id, testid: "turn", status: t.status } });
  node.append(el("div", { class: "user-msg" }, el("div", { class: "user-bubble", text: t.message, dataset: { testid: "user-message" } })));

  for (const step of t.steps) {
    node.append(el("div", { class: "step-label", text: `Agent · step ${step.step}` }));
    if (step.tools.length) {
      if (step.text) node.append(el("div", { class: "agent-text", html: renderMarkdown(step.text) }));
      for (const tool of step.tools) node.append(toolCard(tool));
    } else if (step.text) {
      node.append(el("div", { class: "agent-answer", html: renderMarkdown(step.text), dataset: { testid: "agent-answer" } }));
    }
  }

  if (t.status === "running") {
    const live = state.live.get(t.event_id);
    const lastStep = t.steps.length ? t.steps[t.steps.length - 1] : null;
    const toolsRunning = lastStep && lastStep.tools.some((x) => x.status === "running");
    if (live && live.attempt === t.attempt && live.text) {
      node.append(el("div", { class: "step-label", text: `Agent · step ${live.step}` }));
      node.append(el("div", {
        class: "agent-answer streaming", html: renderMarkdown(live.text),
        dataset: { live: t.event_id, testid: "streaming-text" },
      }));
    } else if (!toolsRunning) {
      node.append(el("div", { class: "thinking", dataset: { testid: "thinking" } },
        el("span", { class: "dots" }, el("span"), el("span"), el("span")),
        t.steps.length ? "Thinking…" : "Waking the sandbox…"));
    }
  }

  if (t.error) {
    node.append(el("div", {
      class: `turn-error${t.stop_reason === "budget" ? " budget" : ""}`, text: t.error,
      role: t.status === "failed" ? "alert" : null, dataset: { testid: "turn-error" },
    }));
  }
  node.append(statusLine(t, isLast, conv));
  return node;
}

function statusLine(t, isLast, conv) {
  const calls = plural(t.stats.model_calls, "model call");
  let text, cls = "";
  if (t.status === "pending") {
    text = t.attempt > 0 ? "Retrying" : "Queued · waiting for the agent";
    cls = "queued";
  } else if (t.status === "running") {
    const live = state.live.get(t.event_id);
    const step = live?.attempt === t.attempt ? live.step : t.steps.length + 1;
    text = `Working · step ${step}`;
    cls = "working";
  } else if (t.status === "done") {
    const parts = [t.stop_reason === "max_steps" ? "Stopped at the step limit" : "Turn done", calls];
    if (isLast && conv) parts.push(conv.sandbox_state === "awake" ? "sandbox going to sleep" : "sandbox asleep");
    text = parts.join(" · ");
  } else {
    text = `Turn stopped · ${calls}`;
    cls = "failed";
  }
  return el("div", { class: `status-line ${cls}`, text, dataset: { testid: "status-line" } });
}

function toolSummaryArg(tool) {
  const a = tool.args || {};
  if (tool.name === "bash") return (a.command || "").split("\n")[0];
  return a.path || "";
}

function toolCard(tool) {
  const outputLines = `${tool.output || ""}${tool.stderr || ""}`.split("\n").length;
  const defaultOpen = tool.name === "bash" && tool.status !== "running" && outputLines <= 14;
  const open = state.openTools.has(tool.id) ? state.openTools.get(tool.id) : defaultOpen;

  let statusText, statusClass;
  if (tool.status === "running") {
    statusText = "running…"; statusClass = "running";
  } else if (tool.exit_code !== null && tool.exit_code !== undefined) {
    statusText = `exit ${tool.exit_code} · ${fmtMs(tool.duration_ms)}`;
    statusClass = tool.exit_code === 0 ? "ok" : "fail";
  } else if (tool.status === "failed") {
    statusText = `failed · ${fmtMs(tool.duration_ms)}`; statusClass = "fail";
  } else {
    statusText = fmtMs(tool.duration_ms); statusClass = "";
  }

  const body = el("div", { class: "tool-body" });
  const a = tool.args || {};
  const section = (label, text, extra = "") => [
    el("div", { class: "tool-section-label", text: label }),
    el("pre", { class: `tool-pre ${extra}`.trim(), text }),
  ];
  if (tool.name === "bash" && a.command && (a.command.length > 70 || a.command.includes("\n"))) body.append(...section("Command", a.command));
  if (tool.name === "write_file" && typeof a.content === "string") body.append(...section("Content", a.content));
  if (tool.name === "edit_file") {
    body.append(...section("Replace", a.old ?? ""), ...section("With", a.new ?? ""));
  }
  if (tool.status !== "running") {
    const showOutput = tool.name === "bash" || tool.name === "read_file" || tool.status === "failed" || !(tool.name === "write_file" || tool.name === "edit_file");
    if (showOutput || tool.output) {
      body.append(...section(tool.status === "failed" && tool.name !== "bash" ? "Error" : "Output",
        tool.output || "(no output)", tool.output ? "" : "empty"));
    }
    if (tool.stderr) body.append(...section("stderr", tool.stderr, "stderr"));
  }

  const card = el("details", { class: "tool", open, dataset: { toolId: tool.id, testid: "tool-card", tool: tool.name } },
    el("summary", {},
      el("span", { class: "tool-name", text: tool.name }),
      el("span", { class: "tool-arg", text: toolSummaryArg(tool), title: toolSummaryArg(tool) }),
      el("span", { class: `tool-status ${statusClass}`, text: statusText, dataset: { testid: "tool-status" } })),
    body);
  card.addEventListener("toggle", () => state.openTools.set(tool.id, card.open));
  return card;
}

// ---------- right panel ----------
function renderDetails(t) {
  const has = Boolean(t && state.currentId);
  $("last-turn-empty").hidden = has;
  $("last-turn-content").hidden = !has;
  if (!has) return;
  const s = t.stats;
  $("m-claim").textContent = fmtMs(s.enqueue_to_claim_ms);
  $("m-wake").textContent = fmtMs(s.wake_ms);
  $("m-wake").title = s.wake_kind ? `sandbox ${s.wake_kind}` : "";
  $("m-in").textContent = s.tokens_in.toLocaleString();
  $("m-out").textContent = s.tokens_out.toLocaleString();

  let total = s.total_ms;
  if (total === null && t.claimed_at) total = Date.now() - new Date(t.claimed_at).getTime();
  const model = s.model_ms || 0, wake = s.wake_ms || 0, tools = s.tools_ms || 0;
  total = Math.max(total || 0, model + wake + tools);
  const other = Math.max(0, total - model - wake - tools);
  const parts = [
    ["Model calls", model, "seg-model"],
    ["Sandbox wake", wake, "seg-wake"],
    ["Tools", tools, "seg-tools"],
    ["Other", other, "seg-other"],
  ];
  $("m-total").textContent = total ? `· ${fmtMs(total)}` : "";
  for (const [, ms, cls] of parts) {
    // CSSOM writes are allowed under the CSP; style attributes are not.
    document.querySelector(`#timebar .${cls}`).style.width = total ? `${(ms / total) * 100}%` : "0";
  }
  $("legend").replaceChildren(...parts.map(([label, ms, cls]) => el("li", {},
    el("span", { class: `sw ${cls}` }),
    el("span", { text: label }),
    el("span", { class: "pct", text: total ? `${Math.round((ms / total) * 100)}% · ${fmtMs(ms)}` : "–" }))));
}

// ---------- composer ----------
function updateComposer() {
  const conv = state.conversations.get(state.currentId);
  const busy = Boolean(conv && conv.busy);
  $("send").disabled = state.sending || busy;
  $("send").textContent = state.sending ? "Sending…" : "Send";
  const info = $("composer-error");
  if (info.dataset.kind === "error") return;
  const budget = state.me && state.me.budget;
  if (busy) showInfo("The agent is working on your last message. You can send the next one when it's done.");
  else if (budget && budget.exceeded) showInfo(budget.exceeded);
  else hideNotice();
}

function showError(message) {
  const box = $("composer-error");
  box.textContent = message;
  box.className = "composer-error";
  box.dataset.kind = "error";
  box.hidden = false;
}
function showInfo(message) {
  const box = $("composer-error");
  box.textContent = message;
  box.className = "composer-error info";
  box.dataset.kind = "info";
  box.hidden = false;
}
function hideNotice() {
  const box = $("composer-error");
  box.hidden = true;
  box.dataset.kind = "";
}

async function send(event) {
  event.preventDefault();
  const input = $("message-input");
  const message = input.value.trim();
  if (!message || $("send").disabled) return;
  state.sending = true;
  hideNotice();
  updateComposer();
  try {
    let data;
    if (!state.currentId) {
      data = await api("/api/conversations", { method: "POST", body: JSON.stringify({ message }) });
    } else {
      data = await api(`/api/conversations/${encodeURIComponent(state.currentId)}/messages`, {
        method: "POST", body: JSON.stringify({ message }),
      });
    }
    upsertConversation(data.conversation);
    input.value = "";
    autosize();
    renderList();
    if (state.currentId !== data.conversation.id) navigate(data.conversation.id);
    else await loadConversation(state.currentId);
    scrollToBottom();
  } catch (err) {
    showError(err.message);
    if (err.code === "over_budget") loadMe().catch(() => {});
  } finally {
    state.sending = false;
    updateComposer();
  }
}

function autosize() {
  const input = $("message-input");
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, 200)}px`;
}

// ---------- loading ----------
async function loadMe() {
  state.me = await api("/api/me");
  renderMe();
}

async function loadList() {
  const data = await api("/api/conversations");
  state.conversations = new Map(data.conversations.map((c) => [c.id, c]));
  renderList();
}

async function loadConversation(id) {
  const seq = ++state.loadSeq;
  try {
    const data = await api(`/api/conversations/${encodeURIComponent(id)}`);
    if (seq !== state.loadSeq || id !== state.currentId) return;
    upsertConversation(data.conversation);
    for (const t of data.turns) upsertTurn(t);
    renderList();
    renderChat();
  } catch (err) {
    if (id !== state.currentId) return;
    if (err.status === 404) {
      history.replaceState(null, "", "#/");
      route();
      showError("That conversation doesn't exist or isn't yours.");
    } else {
      showError(err.message);
    }
  }
}

function navigate(id) {
  const hash = id ? `#/c/${id}` : "#/";
  if (location.hash !== hash) location.hash = hash;
  else route();
}

function route() {
  if (location.hash === "#/activity") {
    showActivity(true);
    state.currentId = null;
    state.turns = new Map();
    state.live = new Map();
    renderList();
    loadActivity().catch((err) => showError(err.message));
    return;
  }
  showActivity(false);
  const m = location.hash.match(/^#\/c\/([\w-]+)$/);
  const id = m ? m[1] : null;
  if (id !== state.currentId) {
    state.currentId = id;
    state.turns = new Map();
    state.live = new Map();
    if (!id && $("composer-error").dataset.kind === "error") hideNotice();
  }
  renderList();
  renderChat();
  if (id) loadConversation(id);
  else $("message-input").focus();
}

async function refreshAll() {
  try {
    await Promise.all([loadMe(), loadList()]);
    if (state.currentId) await loadConversation(state.currentId);
    if (state.view === "activity") await loadActivity();
  } catch (err) {
    showError(err.message);
  }
}

// ---------- activity ----------
let activityTimer = null;

function scheduleActivityRefresh() {
  if (state.view !== "activity") return;
  clearTimeout(activityTimer);
  activityTimer = setTimeout(() => loadActivity().catch(() => {}), 700);
}

function fmtWhen(iso) {
  if (!iso) return "–";
  return new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function statusClass(status) {
  if (/^(done|sent|approved)$/.test(status)) return "ok";
  if (/^(failed|unknown)$/.test(status)) return "fail";
  if (/^(skipped|rejected|expired)/.test(status)) return "skip";
  return "busy";
}

const KIND_LABEL = { scheduled_run: "Schedule", fetch: "Fetch", notify: "Notify", telegram: "Telegram", approval: "Approval" };

async function loadActivity() {
  const data = await api("/api/activity");
  if (state.view !== "activity") return;
  renderActivity(data);
}

function renderActivity(data) {
  renderDeliveries(data.deliveries || []);
  renderApprovals(data.approvals || []);
  const list = $("schedule-list");
  $("schedules-empty").hidden = data.schedules.length > 0;
  list.replaceChildren(...data.schedules.map((s) => el("li", { class: "schedule", dataset: { testid: "schedule", id: s.id } },
    el("div", { class: "schedule-main" },
      el("div", { class: "schedule-when" }, el("strong", { text: `#${s.id}` }), ` · ${s.when}`),
      el("div", { class: "schedule-task", text: s.task }),
      el("div", { class: "schedule-meta" },
        `Next run ${fmtWhen(s.next_due_at)} · ${plural(s.runs, "run")} so far · `,
        el("a", { href: `#/c/${s.conversation_id}`, text: s.conversation_title || "conversation" }))),
    el("button", {
      type: "button", class: "btn-delete", text: "Delete", dataset: { testid: "schedule-delete" },
      "aria-label": `Delete schedule #${s.id}`,
      onclick: (e) => deleteSchedule(s, e.currentTarget),
    }))));

  const timeline = $("timeline");
  $("timeline-empty").hidden = data.items.length > 0;
  timeline.replaceChildren(...data.items.map((item) => {
    const body = [el("div", { class: "tl-head" },
      el("span", { class: `tl-kind tl-${item.kind}`, text: KIND_LABEL[item.kind] || item.kind }),
      el("span", { class: "tl-title", text: item.title }),
      el("span", { class: `tl-status ${statusClass(item.status)}`, text: item.status, dataset: { testid: "activity-status" } }),
      el("time", { class: "tl-time", datetime: item.at, text: fmtWhen(item.at) }))];
    if (item.detail) body.push(el("div", { class: "tl-detail", text: item.detail }));
    if (item.result) body.push(el("div", { class: "tl-result" }, el("span", { class: "tl-label", text: "Agent's answer" }),
      el("div", { class: "agent-text", html: renderMarkdown(item.result) })));
    const foot = [];
    if (item.meta) foot.push(item.meta);
    if (item.conversation_id) foot.push(el("a", { href: `#/c/${item.conversation_id}`, text: "Open conversation" }));
    if (foot.length) body.push(el("div", { class: "tl-foot" }, ...foot.flatMap((x, i) => (i ? [" · ", x] : [x]))));
    return el("li", { class: "tl-item", dataset: { testid: "activity-item", kind: item.kind } }, ...body);
  }));
}

function renderApprovals(approvals) {
  $("approvals-section").hidden = approvals.length === 0;
  $("approval-list").replaceChildren(...approvals.map((a) => {
    const what = a.action === "create" ? `Create · ${a.when}` : `Delete schedule #${a.schedule_id} · ${a.when}`;
    const meta = [`Expires ${fmtWhen(a.expires_at)} · runs in `,
      a.conversation_id ? el("a", { href: `#/c/${a.conversation_id}`, text: a.conversation_title || "conversation" })
        : "a new conversation"];
    if (a.requested_in) meta.push(" · ", el("a", { href: `#/c/${a.requested_in}`, text: "asked in this conversation" }));
    const main = [
      el("div", { class: "schedule-when" }, el("strong", { text: `Request #${a.id}` }), ` · ${what}`),
      el("div", { class: "schedule-task", text: a.task }),
      el("div", { class: "schedule-meta" }, ...meta)];
    if (a.tainted_domains.length) {
      main.push(el("div", { class: "taint", dataset: { testid: "approval-taint" },
        text: `Requested in a turn that read untrusted content: ${a.tainted_domains.join(", ")}` }));
    }
    return el("li", { class: "schedule pending", dataset: { testid: "approval", id: a.id } },
      el("div", { class: "schedule-main" }, ...main));
  }));
}

function renderDeliveries(deliveries) {
  $("deliveries-section").hidden = deliveries.length === 0;
  $("delivery-list").replaceChildren(...deliveries.map((d) => el("li", { class: "schedule check", dataset: { testid: "delivery", id: d.id } },
    el("div", { class: "schedule-main" },
      el("div", { class: "schedule-when" }, el("strong", { text: `#${d.id}` }), ` · ${d.kind} · ${fmtWhen(d.at)}`),
      el("div", { class: "schedule-task", text: d.text }),
      el("div", { class: "schedule-meta" }, `Did it arrive in Telegram? ${d.error || ""}`)),
    el("div", { class: "check-actions" },
      el("button", { type: "button", class: "btn-plain", text: "It arrived", dataset: { testid: "delivery-arrived" },
        onclick: (e) => resolveDelivery(d, "delivered", e.currentTarget) }),
      el("button", { type: "button", class: "btn-plain", text: "It did not", dataset: { testid: "delivery-lost" },
        onclick: (e) => resolveDelivery(d, "not_delivered", e.currentTarget) })))));
}

async function resolveDelivery(d, resolution, button) {
  button.disabled = true;
  try {
    const data = await api(`/api/deliveries/${d.id}/resolve`, { method: "POST", body: JSON.stringify({ resolution }) });
    renderDeliveries(data.deliveries);
  } catch (err) {
    button.disabled = false;
    window.alert(err.message);
  }
}

async function deleteSchedule(s, button) {
  if (!window.confirm(`Delete schedule #${s.id} (${s.when})?\n\n${s.task}`)) return;
  button.disabled = true;
  button.textContent = "Deleting…";
  try {
    await api(`/api/schedules/${s.id}/delete`, { method: "POST", body: "{}" });
    await loadActivity();
  } catch (err) {
    button.disabled = false;
    button.textContent = "Delete";
    window.alert(err.message);
  }
}

function showActivity(on) {
  state.view = on ? "activity" : "chat";
  $("activity").hidden = !on;
  document.querySelector(".chat").hidden = on;
  document.querySelector(".details").hidden = on;
  document.querySelector(".layout").classList.toggle("activity-mode", on);
  $("activity-link").setAttribute("aria-current", on ? "page" : "false");
}
// ---------- live updates ----------
function connect() {
  if (state.events) state.events.close();
  const source = new EventSource("/api/stream");
  state.events = source;
  const banner = $("connection");
  source.addEventListener("open", () => { banner.hidden = true; });
  source.addEventListener("ready", () => refreshAll());
  source.addEventListener("resync", () => refreshAll());
  source.addEventListener("turn", (e) => {
    const t = JSON.parse(e.data);
    scheduleActivityRefresh();
    if (t.conversation_id !== state.currentId) return;
    if (upsertTurn(t)) renderChat();
  });
  source.addEventListener("conversation", (e) => {
    const c = JSON.parse(e.data);
    upsertConversation(c);
    renderList();
    scheduleActivityRefresh();
    if (c.id === state.currentId) renderChat();
  });
  source.addEventListener("budget", (e) => renderBudget(JSON.parse(e.data)));
  source.addEventListener("delta", (e) => {
    const d = JSON.parse(e.data);
    if (d.conversation_id !== state.currentId) return;
    const t = state.turns.get(d.event_id);
    const lastStep = t && t.steps.length ? t.steps[t.steps.length - 1].step : 0;
    if (t && (d.attempt < t.attempt || (d.attempt === t.attempt &&
        (d.step <= lastStep || t.status !== "running")))) return;
    let live = state.live.get(d.event_id);
    if (!live || live.step !== d.step || live.attempt !== d.attempt) {
      live = { step: d.step, attempt: d.attempt, text: "" };
      state.live.set(d.event_id, live);
    }
    live.text += d.text;
    const node = document.querySelector(`[data-live="${d.event_id}"]`);
    if (node && t?.attempt === d.attempt) {
      const stick = nearBottom();
      node.innerHTML = renderMarkdown(live.text);
      if (stick) scrollToBottom();
    } else if (t) {
      renderChat();
    }
  });
  source.addEventListener("error", () => {
    banner.textContent = "Live updates interrupted. Reconnecting…";
    banner.hidden = false;
    if (source.readyState === EventSource.CLOSED) {
      // The browser gave up (for example, a 401 after the sign-in expired). Retry ourselves.
      banner.textContent = "Live updates stopped. Retrying… If this persists, reload the page to sign in again.";
      setTimeout(connect, 5000);
    }
  });
}

// ---------- start ----------
function init() {
  if (phone.matches) $("last-turn").open = false;
  $("composer").addEventListener("submit", send);
  const input = $("message-input");
  input.addEventListener("input", () => {
    autosize();
    if ($("composer-error").dataset.kind === "error") { hideNotice(); updateComposer(); }
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      $("composer").requestSubmit();
    }
  });
  $("new-conversation").addEventListener("click", () => {
    navigate(null);
    $("list-toggle").closest(".sidebar").classList.remove("open");
  });
  $("list-toggle").addEventListener("click", (e) => {
    const sidebar = e.currentTarget.closest(".sidebar");
    const open = sidebar.classList.toggle("open");
    e.currentTarget.setAttribute("aria-expanded", String(open));
  });
  window.addEventListener("hashchange", route);
  // Relative times and the running turn's elapsed time drift; refresh them now and then.
  setInterval(() => {
    renderList();
    const last = sortedTurns().pop();
    if (last && last.status === "running") renderDetails(last);
  }, 30000);
  route();
  refreshAll();
  connect();
}

init();
