"use strict";

// No raw code, model output, question, or file path is inserted as HTML.
// Everything dynamic is rendered with textContent / DOM nodes.
const $ = (id) => document.getElementById(id);
// Signed-in account (null when signed out or when accounts are off). Read by the project picker.
const auth = { mode: "login", user: null, demos: [], google: false, reset: false, resetToken: "" };
const state = {
  health: null, repos: [], repository: "", view: "search", response: null,
  asking: false, ingesting: false, uploadMode: false, files: [], uploadName: "uploaded", library: [], offset: 0,
  searchRequest: 0, libraryRequest: 0, detailRequest: 0, libraryLoading: false,
  selection: null, tab: "source", jsonMode: "selection", lastResponse: null, log: [], vectors: new Map(),
};
const lenses = { behavior: "What it does", errors: "What can go wrong", architecture: "What it connects to" };
const devTabs = new Set(["vectors", "json", "log"]);
const tabOrder = ["source", "xray", "compare", "behavior", "errors", "architecture", "vectors", "json", "log"];
const ignoredDirs = new Set(["node_modules", "venv", "env", "dist", "build", "vendor", "__pycache__", "site-packages", "coverage", "target", "bin", "obj", "out", "Pods", "bower_components"]);
const providerName = (name) => name === "gemini" ? "Google Gemini" : name === "openai" ? "OpenAI" : "Offline";
// Extension points used by features.js (graph, playbooks, X-ray, share links, GitHub import).
const hooks = { renderTab: {}, onSelection: [], onRepository: [], onView: [], onIngested: [], onSearch: [], ingestModes: {} };
window.CBA = { state, hooks, api: (...args) => api(...args), element: (...args) => element(...args), button: (...args) => button(...args),
  hidden: (...args) => hidden(...args), toast: (...args) => toast(...args), copyText: (...args) => copyText(...args),
  alertText: (...args) => alertText(...args), selectUnit: (...args) => selectUnit(...args), setTab: (...args) => setTab(...args),
  switchView: (...args) => switchView(...args), loadWorkspace: (...args) => loadWorkspace(...args), renderInspector: () => renderInspector(),
  confirmProviderUse: () => confirmProviderUse(), elapsedLabel: (...args) => elapsedLabel(...args), providerName, lenses,
  get prefs() { return prefs; },
  setPref: (...args) => setPref(...args) };

// ---------- Preferences (persisted locally; never sent to the server) ----------
const FONT_STEPS = [87.5, 93.75, 100, 106.25, 112.5, 125];
const defaults = { theme: "system", fontScale: 100, layout: "columns", split: 46, wrap: false, lineNumbers: true, dev: false };
function loadJSON(key, fallback) {
  try { return JSON.parse(localStorage.getItem(key) || "null") ?? fallback; } catch { return fallback; }
}
const prefs = { ...defaults, ...loadJSON("cba.prefs", {}) };
function savePrefs() { try { localStorage.setItem("cba.prefs", JSON.stringify(prefs)); } catch { /* storage disabled */ } }
const systemDark = window.matchMedia("(prefers-color-scheme: dark)");
function applyPrefs() {
  const root = document.documentElement;
  root.dataset.theme = prefs.theme === "system" ? (systemDark.matches ? "dark" : "light") : prefs.theme;
  root.style.fontSize = `${prefs.fontScale}%`;
  $("font-size-value").textContent = `${Math.round(16 * prefs.fontScale / 100)} px`;
  $("font-dec").disabled = prefs.fontScale <= FONT_STEPS[0];
  $("font-inc").disabled = prefs.fontScale >= FONT_STEPS[FONT_STEPS.length - 1];
  const night = root.dataset.theme === "dark";
  $("theme-toggle").setAttribute("aria-checked", String(night));
  $("theme-toggle").title = night ? "Night mode is on. Click for day mode" : "Day mode is on. Click for night mode";
  root.dataset.dev = prefs.dev ? "on" : "off";
  $("dev-mode").checked = prefs.dev;
  if (!prefs.dev && devTabs.has(state.tab)) { state.tab = "source"; renderInspector(); }
  const workspace = $("workspace");
  workspace.dataset.layout = prefs.layout;
  workspace.style.setProperty("--split", `${prefs.split}%`);
  $("splitter").setAttribute("aria-orientation", prefs.layout === "columns" ? "vertical" : "horizontal");
  $("splitter").setAttribute("aria-valuenow", String(Math.round(prefs.split)));
  $("layout-columns").setAttribute("aria-pressed", String(prefs.layout === "columns"));
  $("layout-rows").setAttribute("aria-pressed", String(prefs.layout === "rows"));
  $("wrap-lines").checked = prefs.wrap;
  $("line-numbers").checked = prefs.lineNumbers;
  $("inspector-body").classList.toggle("wrap", prefs.wrap);
  $("inspector-body").classList.toggle("no-gutter", !prefs.lineNumbers);
}
function setPref(key, value) { prefs[key] = value; savePrefs(); applyPrefs(); }
function stepFont(direction) {
  const index = FONT_STEPS.findIndex((step) => step >= prefs.fontScale);
  const next = FONT_STEPS[Math.min(FONT_STEPS.length - 1, Math.max(0, (index < 0 ? 2 : index) + direction))];
  setPref("fontScale", next);
}

// ---------- Small DOM helpers ----------
function element(tag, className = "", text = "") {
  const item = document.createElement(tag);
  if (className) item.className = className;
  if (text !== "") item.textContent = text;
  return item;
}
function hidden(item, value = true) { item.classList.toggle("hidden", value); }
function alertText(id, message = "") {
  $(id).textContent = message;
  hidden($(id), !message);
}
let toastTimer;
function toast(message) {
  $("toast").textContent = message;
  hidden($("toast"), false);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => hidden($("toast")), 3200);
}
async function copyText(text, label) {
  try { await navigator.clipboard.writeText(text); toast(`${label} copied.`); }
  catch { toast("Clipboard access is unavailable in this browser."); }
}
function button(label, onClick, className = "btn btn-sm") {
  const item = element("button", className, label);
  item.type = "button";
  item.addEventListener("click", onClick);
  return item;
}
// Honest elapsed-time feedback (no fake percentage) for slow model-backed requests.
function elapsedLabel(id, base, slowHint, slowAfter) {
  const started = Date.now();
  $(id).textContent = base;
  const timer = setInterval(() => {
    const seconds = Math.round((Date.now() - started) / 1000);
    $(id).textContent = `${base} ${seconds}s${seconds >= slowAfter ? ` · ${slowHint}` : ""}`;
  }, 1000);
  return () => { clearInterval(timer); $(id).textContent = base; };
}
function confirmProviderUse() {
  const provider = state.health?.configured_provider;
  if (!provider || provider === "offline") return true;
  return window.confirm(`Selected function source/context will be sent to ${providerName(provider)}. API quotas and charges may apply.${provider === "gemini" ? " Google may use free-tier content to improve products." : ""} Continue?`);
}

// ---------- API client with request log ----------
function logRequest(entry) {
  state.log.unshift(entry);
  state.log.length = Math.min(state.log.length, 100);
  $("log-count").textContent = state.log.length;
  $("status-last").textContent = `${entry.method} ${entry.path.split("?")[0]} → ${entry.status} · ${entry.ms} ms`;
  if (state.tab === "log") renderInspector();
}
// Optional visitor-supplied Gemini key (public deployments). Kept in sessionStorage only: it is gone when
// the tab closes, sent only to this site's own /api over HTTPS in a header, and never stored server-side.
const KEY_STORE = "cba.geminiKey";
function visitorKey() {
  try { return sessionStorage.getItem(KEY_STORE) || ""; } catch { return ""; }
}
function setVisitorKey(value) {
  try {
    if (value) sessionStorage.setItem(KEY_STORE, value);
    else sessionStorage.removeItem(KEY_STORE);
  } catch { /* storage disabled: the key simply is not remembered */ }
  window.dispatchEvent(new CustomEvent("cba:keychange"));
}
window.CBA = window.CBA || {};
window.CBA.visitorKey = visitorKey;
window.CBA.setVisitorKey = setVisitorKey;

class QuotaError extends Error {
  constructor(message, ownKey) { super(message); this.name = "QuotaError"; this.quota = true; this.ownKey = ownKey; }
}

async function api(path, body) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), body ? 900000 : 20000);
  const method = body === undefined ? "GET" : "POST";
  const started = performance.now();
  let status = "ERR";
  try {
    const headers = body === undefined ? {} : { "Content-Type": "application/json" };
    const key = visitorKey();
    if (key) headers["X-Gemini-Key"] = key;
    const response = await fetch(path, {
      method, headers,
      body: body === undefined ? undefined : JSON.stringify(body), signal: controller.signal,
      credentials: "same-origin", cache: "no-store",
    });
    status = response.status;
    const data = await response.json();
    if (!/^\/api\/(health|stats)$/.test(path)) state.lastResponse = { method, path, status, request: body ?? null, response: data };
    if (!response.ok) {
      let detail = data.detail || "The request could not be completed.";
      if (Array.isArray(detail)) detail = detail.map((item) => item.msg).join("; ");
      if (response.status === 401 && data.auth) {
        // Session missing or expired: return to the sign-in screen instead of showing a raw error.
        window.dispatchEvent(new CustomEvent("cba:signed-out"));
        throw new Error("Your session ended. Please sign in again.");
      }
      if (response.status === 429) {
        const error = new QuotaError(String(detail), Boolean(data.own_key));
        window.dispatchEvent(new CustomEvent("cba:quota", { detail: error }));
        throw error;
      }
      throw new Error(String(detail));
    }
    return data;
  } catch (error) {
    if (error.name === "AbortError") throw new Error("The request timed out. Ingestion may still be running on the server; check before retrying.");
    if (error instanceof TypeError) throw new Error(state.health?.deploy_mode === "public"
      ? "Cannot reach the server. Check your connection and refresh."
      : "Cannot reach the local server. Run ./run.sh start and refresh.");
    throw error;
  } finally {
    clearTimeout(timer);
    logRequest({ time: new Date(), method, path, status, ms: Math.round(performance.now() - started) });
  }
}

// ---------- Workspace / health ----------
// ---- Public deployment: optional visitor key, quota prompts, no server-folder ingestion --------------
function applyDeployMode(health) {
  const isPublic = health.deploy_mode === "public";
  document.documentElement.dataset.deploy = isPublic ? "public" : "local";
  hidden($("tab-local"), isPublic);
  // A visitor's own key works even when the server has none, so the panel is always offered publicly.
  hidden($("key-panel"), !isPublic && health.configured_provider === "offline");
  if (isPublic && (state.ingestMode || "local") === "local") setIngestMode("github");
  const cap = health.max_functions;
  $("ingest-cap-note").textContent = cap
    ? `The public site indexes projects of up to ${cap} functions. Use a /tree/<branch>/<folder> URL for part of a larger repository.`
    : "";
  hidden($("ingest-cap-note"), !cap);
}
function updateKeyUi() {
  const own = Boolean(visitorKey());
  const sharedKey = state.health?.configured_provider === "gemini";
  $("key-panel-hint").textContent = own
    ? "Using your own key for this tab."
    : sharedKey ? "Using the shared key. Add your own free Gemini key for higher limits."
    : "AI answers are off on this site. Add your own free Gemini key to turn them on.";
  hidden($("key-clear"), !own);
  $("key-input").value = "";
  $("key-input").placeholder = own ? "Your key is set (hidden)" : "AIza…";
  const badge = $("key-badge");
  const shared = state.health?.configured_provider === "gemini";
  badge.textContent = own ? "Your key" : shared ? "Shared key" : "Add API key";
  badge.title = own ? "Requests use the Gemini key you pasted (kept in this tab only)."
    : shared ? "Requests use this site's shared Gemini key. Click to use your own."
    : "Paste your own free Gemini key for AI answers.";
  badge.classList.toggle("own", own);
  hidden(badge, state.health?.deploy_mode !== "public" && !own);
}
function openKeyPanel(message) {
  $("view-menu").open = true;
  $("key-panel").open = true;
  if (message) toast(message);
  setTimeout(() => $("key-input").focus(), 50);
}
window.CBA.openKeyPanel = openKeyPanel;

function updateSearchAvailability() {
  const repo = state.repos.find((item) => item.name === state.repository);
  const mismatch = !!repo && repo.active_profile_id !== state.health?.profile_id;
  hidden($("profile-warning"), !mismatch);
  if (mismatch && state.health?.deploy_mode === "public") {
    // Re-indexing is off publicly: say what to do instead of offering a button that would be refused.
    $("profile-warning").querySelector("span").textContent =
      "This project was indexed with different AI settings, so Ask is unavailable for it here. Code, Map, "
      + "Playbooks and Impact analysis still work. Re-import it from GitHub to ask questions.";
    hidden($("reindex-button"), true);
  }
  $("ask-button").disabled = state.asking || !state.health || !repo || mismatch;
  $("repository-select").disabled = state.asking;
  $("perspective-select").disabled = state.asking;
  $("question").disabled = state.asking;
}
async function loadWorkspace(preferredRepo) {
  try {
    const [health, stats] = await Promise.all([api("/api/health"), api("/api/stats")]);
    state.health = health;
    state.repos = stats.repositories;
    const previousRepository = state.repository;
    const preferred = preferredRepo || state.repository;
    state.repository = state.repos.some((repo) => repo.name === preferred)
      ? preferred : (state.repos.find((repo) => repo.name === "sample_repo")?.name || state.repos[0]?.name || "");
    if (state.repository !== previousRepository) {
      $("library-filter").value = "";
      resetSearch();
      hooks.onRepository.forEach((fn) => fn(state.repository));
    }
    const select = $("repository-select");
    select.replaceChildren();
    if (!state.repos.length) {
      const empty = element("option", "", "No projects yet");
      empty.value = "";
      select.append(empty);
    }
    state.repos.forEach((repo) => {
      // With accounts on, label which projects everyone can see; the rest are private to this account.
      const option = element("option", "", auth.user ? `${repo.name}${repo.shared ? "  —  shared" : "  —  private"}` : repo.name);
      option.value = repo.name;
      option.title = auth.user ? (repo.shared ? "Shared demo project: visible to every account" : "Private: only you can see this project") : repo.name;
      select.append(option);
    });
    select.value = state.repository;
    select.title = state.repository ? `Project: ${state.repository}` : "Which project to look in";
    const total = state.repos.reduce((count, repo) => count + repo.code_units, 0);
    const vectors = state.repos.reduce((count, repo) => count + (repo.annotation_vectors ?? repo.code_units * 3), 0);
    $("status-counts").textContent = prefs.dev
      ? `${state.repos.length} projects · ${total} functions · ${vectors} vectors`
      : `${state.repos.length} ${state.repos.length === 1 ? "project" : "projects"} · ${total} functions`;
    $("db-status").textContent = "Ready";
    $("db-status").title = "Database connected";
    $("db-version").textContent = `postgres ${health.postgresql_version} · pgvector ${health.pgvector_version} · schema v${health.schema_version}`;
    $("db-status-dot").classList.add("online");
    const offline = health.configured_provider === "offline";
    hidden($("offline-banner"), !offline);
    $("provider-badge").textContent = offline ? "AI: demo mode" : `AI: ${providerName(health.configured_provider)}${prefs.dev ? ` · ${health.annotation_model}` : ""}`;
    $("provider-badge").title = `${health.annotation_model} · ${health.embedding_model} · ${health.dimensions} dimensions · profile ${health.profile_id}`;
    $("provider-badge").classList.toggle("live", !offline);
    $("status-profile").textContent = `${health.embedding_model} · ${health.dimensions}d · profile ${health.profile_id.slice(0, 8)}`;
    $("status-profile").title = health.profile_id;
    $("ingest-provider-notice").textContent = offline
      ? "Demo mode: your code stays on this computer and gets basic summaries."
      : `Your code will be sent to ${providerName(health.configured_provider)} to be summarised. Usage limits may apply.${health.configured_provider === "gemini" ? " On the free tier, Google may use it to improve its products." : ""}`;
    applyDeployMode(health);
    updateKeyUi();
    alertText("connection-error");
    updateSearchAvailability();
    if (state.view === "library") await loadLibrary(true);
  } catch (error) {
    state.health = null;
    alertText("connection-error", error.message);
    $("db-status").textContent = "Can't reach the server";
    $("db-status-dot").classList.remove("online");
    $("ask-button").disabled = true;
  }
}

// ---------- Search ----------
function resetSearch() {
  state.searchRequest += 1;
  state.response = null;
  hidden($("results-area"));
  hidden($("welcome-card"), false);
  hidden($("route-card"));
  $("route-state").textContent = "idle";
  $("route-reason").textContent = "";
  $("route-card").classList.remove("routed");
  document.querySelectorAll("[data-route]").forEach((item) => item.classList.remove("chosen"));
  hidden($("route-details"));
  alertText("ask-error");
}
function displayRoute(route, elapsed) {
  hidden($("route-card"), false);
  $("route-card").classList.add("routed");
  document.querySelectorAll("[data-route]").forEach((item) => item.classList.toggle("chosen", item.dataset.route === route.perspective));
  $("route-state").textContent = route.source === "manual" ? "manual override" : `routed · ${route.source}`;
  $("route-reason").textContent = route.reason;
  $("searched-column").textContent = route.vector_column;
  $("route-confidence").textContent = route.source === "manual"
    ? "chosen by you" : `${Math.round(route.confidence * 100)}% routing signal${route.ambiguous ? " · mixed intent" : ""} (heuristic, not a probability)`;
  $("route-time").textContent = `${Math.round(elapsed).toLocaleString()} ms`;
  hidden($("route-details"), false);
}
function askPayload() {
  const topK = Math.min(8, Math.max(1, Math.round(Number($("top-k").value) || 4)));
  $("top-k").value = topK;
  return {
    question: $("question").value.trim(), repository: state.repository,
    perspective: $("perspective-select").value || null, top_k: topK,
  };
}
async function submitQuestion(event) {
  event.preventDefault();
  if (state.asking || !$("ask-form").reportValidity() || !state.repository) return;
  resetSearch();
  const request = state.searchRequest;
  const payload = askPayload();
  state.asking = true;
  updateSearchAvailability();
  hidden($("search-loading"), false);
  hidden($("welcome-card"));
  $("ask-button").querySelector("span").textContent = "Looking…";
  $("route-state").textContent = "searching";
  const stopTimer = elapsedLabel("search-loading-text", "Looking through your code…",
    "the AI service is busy, still trying (this can take up to a minute)", 15);
  try {
    const response = await api("/api/ask", payload);
    if (request !== state.searchRequest) return;
    state.response = response;
    rememberQuery(payload);
    displayRoute(response.route, response.elapsed_ms);
    renderAnswer(response);
    renderMatches(response);
    hidden($("results-area"), false);
    hooks.onSearch.forEach((fn) => fn(payload, response));
    if (response.hits.length) selectHit(response.hits[0]);
  } catch (error) {
    if (request !== state.searchRequest) return;
    alertText("ask-error", error.message);
    $("route-state").textContent = "failed";
    hidden($("welcome-card"), false);
  } finally {
    state.asking = false;
    stopTimer();
    hidden($("search-loading"));
    $("ask-button").querySelector("span").textContent = "Ask";
    updateSearchAvailability();
  }
}
function renderAnswer(response) {
  const offline = response.provider === "offline";
  $("answer-title").textContent = response.answer.abstained
    ? "Couldn't find a clear answer" : (offline ? "Preview (demo mode)" : "Answer");
  $("answer-mode").textContent = offline ? "offline · not synthesized" : `${response.status} · source-cited`;
  $("answer-reason").textContent = response.answer.reason;
  $("answer-disclaimer").textContent = response.notice;
  const target = $("answer-claims");
  target.replaceChildren();
  response.answer.claims.forEach((claim) => {
    const paragraph = element("p", "answer-claim");
    paragraph.append(document.createTextNode(claim.text));
    claim.citations.forEach((citation) => {
      const source = response.hits.find((hit) => hit.citation === citation);
      const chip = button(citation, () => { if (source) { state.tab = "source"; selectHit(source); } }, "citation");
      chip.title = source ? `${source.file_path}:${source.start_line}–${source.end_line}` : citation;
      paragraph.append(chip);
    });
    target.append(paragraph);
  });
}
function resultRow(item, { id, score, note }) {
  const row = element("button", "result-row");
  row.type = "button";
  row.dataset.unitId = item.id;
  row.append(element("span", "result-id", id));
  const name = element("span");
  const title = element("span", "result-name", item.qualname);
  if (item.language && item.language !== "python") title.append(element("span", `lang-badge lang-${item.language}`, languageLabel(item.language)));
  name.append(title, element("span", "result-path", `${item.file_path}:${item.start_line}–${item.end_line}`));
  row.append(name);
  const right = element("span", "result-score");
  if (typeof score === "number" && prefs.dev) {
    right.append(document.createTextNode(score.toFixed(3)));
    const bar = element("span", "score-bar");
    const fill = element("span");
    fill.style.width = `${Math.max(0, Math.min(1, score)) * 100}%`;
    bar.append(fill);
    right.append(bar);
  }
  if (note) right.append(element("small", "", note));
  row.append(right);
  return row;
}
function renderMatches(response) {
  $("match-count").textContent = response.hits.length;
  const target = $("source-matches");
  target.replaceChildren();
  response.hits.forEach((hit) => {
    const row = resultRow(hit, { id: hit.citation, score: hit.similarity, note: hit.used_for_answer ? "used in answer" : "" });
    row.addEventListener("click", () => selectHit(hit));
    target.append(row);
  });
  if (!response.hits.length) target.append(element("p", "empty", "No matching code found. Try rephrasing your question."));
  markSelectedRow(); // keep the current selection highlighted after a re-render
}

// ---------- Query history ----------
function queryHistory() { return loadJSON("cba.history", []).filter((item) => item && typeof item.question === "string"); }
function rememberQuery(payload) {
  const items = queryHistory().filter((item) => !(item.question === payload.question && item.perspective === payload.perspective));
  items.unshift({ question: payload.question, perspective: payload.perspective, repository: payload.repository, top_k: payload.top_k });
  try { localStorage.setItem("cba.history", JSON.stringify(items.slice(0, 25))); } catch { /* storage disabled */ }
  renderHistory();
}
function renderHistory() {
  const select = $("history-select");
  const items = queryHistory();
  select.replaceChildren(element("option", "", items.length ? `Recent (${items.length})` : "Recent"));
  select.firstChild.value = "";
  items.forEach((item, index) => {
    const label = `${item.question.length > 60 ? `${item.question.slice(0, 57)}…` : item.question}${item.perspective ? ` [${item.perspective}]` : ""}`;
    const option = element("option", "", label);
    option.value = String(index);
    select.append(option);
  });
  if (items.length) {
    const clear = element("option", "", "Clear recent questions");
    clear.value = "clear";
    select.append(clear);
  }
}
function useHistory(event) {
  const value = event.target.value;
  event.target.value = "";
  if (value === "clear") { try { localStorage.removeItem("cba.history"); } catch { /* ignore */ } renderHistory(); return; }
  const item = queryHistory()[Number(value)];
  if (!item) return;
  $("question").value = item.question;
  $("perspective-select").value = item.perspective || "";
  $("top-k").value = item.top_k || 4;
  $("question").focus();
}
function shellQuote(text) { return `'${text.replace(/'/g, "'\\''")}'`; }
function copyCurl() {
  const payload = askPayload();
  if (!payload.question) payload.question = $("question").placeholder;
  const command = `curl -s -X POST ${shellQuote(`${location.origin}/api/ask`)} \\\n  -H 'Content-Type: application/json' \\\n  -d ${shellQuote(JSON.stringify(payload))}`;
  copyText(command, "cURL command");
}

// ---------- Inspector ----------
function selectHit(hit) {
  state.detailRequest += 1;
  state.selection = { item: hit, searched: state.response?.route?.perspective || null, citation: hit.citation };
  renderInspector();
  markSelectedRow();
  hooks.onSelection.forEach((fn) => fn(state.selection));
}
async function selectUnit(item, tab) {
  const request = ++state.detailRequest;
  if (tab && tabOrder.includes(tab) && (prefs.dev || !devTabs.has(tab))) state.tab = tab;
  state.selection = { item: { ...item, source_code: null }, searched: null, loading: true };
  renderInspector();
  markSelectedRow();
  try {
    const unit = await api(`/api/code-units/${item.id}`);
    if (request !== state.detailRequest) return;
    state.selection = { item: unit, searched: null };
    renderInspector();
    hooks.onSelection.forEach((fn) => fn(state.selection));
  } catch (error) {
    if (request === state.detailRequest) { state.selection = null; renderInspector(); toast(error.message); }
  }
}
function markSelectedRow() {
  const id = state.selection?.item?.id;
  document.querySelectorAll(".result-row").forEach((row) => row.classList.toggle("selected", row.dataset.unitId === id));
  document.querySelector(".result-row.selected")?.scrollIntoView({ block: "nearest" });
}
function moveSelection(direction) {
  const rows = Array.from(document.querySelectorAll(`#${state.view === "library" ? "library-list" : "source-matches"} .result-row`));
  if (!rows.length) return;
  const current = rows.findIndex((row) => row.classList.contains("selected"));
  const next = rows[Math.max(0, Math.min(rows.length - 1, current < 0 ? 0 : current + direction))];
  next.click();
  next.focus();
}
function setTab(tab) {
  if (!tabOrder.includes(tab)) return;
  state.tab = tab;
  renderInspector();
  hooks.onSelection.forEach((fn) => fn(state.selection));
}
// Per-language keyword sets for the (deliberately small) highlighter; comment markers too.
const KEYWORDS = {
  python: "async|def|class|if|else|elif|return|raise|await|try|except|finally|with|as|import|from|for|in|not|and|or|is|None|True|False|pass|lambda|yield|while|break|continue|global|nonlocal|assert|del",
  c_like: "async|await|function|class|interface|extends|implements|const|let|var|if|else|return|throw|try|catch|finally|new|import|export|from|for|while|do|switch|case|break|continue|default|null|undefined|true|false|this|super|static|public|private|protected|readonly|final|void|int|long|double|float|boolean|bool|string|String|char|struct|enum|type|package|func|go|defer|chan|map|range|select|fn|mut|impl|trait|pub|use|mod|match|where|self|Self|Some|None|Ok|Err|namespace|using|override|virtual|abstract|sealed|throws|fun|val|when|object|companion|suspend|nil|end|def|begin|rescue|ensure|module|unless|elsif|yield|require|echo|elseif",
};
const LINE_COMMENT = { python: "#", ruby: "#", shell: "#", yaml: "#", toml: "#", ini: "#", dockerfile: "#", makefile: "#", r: "#", elixir: "#", terraform: "#", graphql: "#", sql: "--", lua: "--" };
const highlighters = new Map();
function highlighter(language = "python") {
  if (highlighters.has(language)) return highlighters.get(language);
  const prose = ["markdown", "text", "rst", "html", "css", "json"].includes(language);
  const comment = LINE_COMMENT[language] || "//";
  const keywords = language === "python" ? KEYWORDS.python : KEYWORDS.c_like;
  const escaped = comment.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&");
  const pattern = prose
    ? /(^\s*#{1,6} .*$)|("(?:[^"\\]|\\.)*"|`[^`]*`)|(\bnever-a-keyword\b)|(\b\d+(?:\.\d+)?\b)/g
    : new RegExp(`(${escaped}.*$|/\\*.*?\\*/)|("(?:[^"\\\\]|\\\\.)*"|'(?:[^'\\\\]|\\\\.)*'|\`(?:[^\`\\\\]|\\\\.)*\`)|\\b(${keywords})\\b|\\b(\\d+(?:\\.\\d+)?)\\b`, "g");
  highlighters.set(language, pattern);
  return pattern;
}
function codeLine(text, language = "python") {
  const container = element("span", "line-content");
  const token = highlighter(language);
  token.lastIndex = 0;
  let previous = 0;
  for (const match of text.matchAll(token)) {
    if (!match[0]) continue;
    container.append(document.createTextNode(text.slice(previous, match.index)));
    const className = match[1] ? "syntax-comment" : match[2] ? "syntax-string" : match[3] ? "syntax-keyword" : "syntax-number";
    container.append(element("span", className, match[0]));
    previous = match.index + match[0].length;
  }
  container.append(document.createTextNode(text.slice(previous)));
  return container;
}
function codeBlock(item) {
  const pre = element("pre", "code-lines");
  pre.setAttribute("aria-label", "Exact original source code");
  const lines = item.source_code.split(/\r\n|\n|\r/);
  if (lines[lines.length - 1] === "") lines.pop();
  lines.forEach((line, index) => {
    const row = element("span", "code-line");
    const lineNo = item.start_line + index;
    const number = element("span", "line-number", String(lineNo));
    number.title = `Copy ${item.file_path}:${lineNo}`;
    number.addEventListener("click", () => {
      pre.querySelectorAll(".code-line.highlight").forEach((other) => other.classList.remove("highlight"));
      row.classList.add("highlight");
      copyText(`${item.file_path}:${lineNo}`, `${item.file_path}:${lineNo}`);
    });
    row.append(number, codeLine(line, item.language || "python"));
    pre.append(row);
  });
  return pre;
}
function annotationText(item, lens) {
  const data = item.annotations?.[lens];
  return typeof data === "string" ? data : data?.text || "";
}
function vectorStats(values) {
  let sum = 0; let min = Infinity; let max = -Infinity; let nonzero = 0;
  for (const value of values) { sum += value * value; min = Math.min(min, value); max = Math.max(max, value); if (value !== 0) nonzero += 1; }
  return { norm: Math.sqrt(sum), min, max, nonzero };
}
async function loadVectors(id) {
  if (state.vectors.has(id)) return;
  state.vectors.set(id, "loading");
  try {
    const unit = await api(`/api/code-units/${id}?include_vectors=true`);
    state.vectors.set(id, unit.annotations);
  } catch (error) {
    state.vectors.set(id, { error: error.message });
  }
  if (state.selection?.item?.id === id && state.tab === "vectors") renderInspector();
}
function renderVectors(body, item) {
  const data = state.vectors.get(item.id);
  if (!data) { loadVectors(item.id); }
  if (!data || data === "loading") { body.append(element("p", "inspector-empty", "Loading stored vectors…")); return; }
  if (data.error) { body.append(element("p", "inspector-empty", data.error)); return; }
  const wrap = element("div", "prose");
  Object.keys(lenses).forEach((lens) => {
    const vector = data[lens]?.vector || [];
    const stats = vectorStats(vector);
    const head = element("div", "section-head");
    const title = element("h2");
    title.append(element("span", `lens-dot ${lens}`), document.createTextNode(`${lens}_vector`));
    if (lens === state.selection.searched) title.append(element("span", "tag", "searched"));
    head.append(title, button("Copy vector", () => copyText(JSON.stringify(vector), `${lens}_vector`)));
    const kv = element("dl", "kv");
    [["dimensions", vector.length], ["L2 norm", stats.norm.toFixed(6)], ["min / max", `${stats.min.toFixed(5)} / ${stats.max.toFixed(5)}`],
      ["nonzero", `${stats.nonzero} / ${vector.length}`], ["first 8", vector.slice(0, 8).map((value) => value.toFixed(4)).join(", ")]]
      .forEach(([key, value]) => kv.append(element("dt", "", key), element("dd", "", String(value))));
    wrap.append(head, kv);
  });
  body.append(wrap);
}
function renderJson(body) {
  const toolbar = element("div", "pane-toolbar");
  const modes = element("span", "segmented");
  [["selection", "Selection"], ["response", "Last API response"]].forEach(([mode, label]) => {
    const item = button(label, () => { state.jsonMode = mode; renderInspector(); }, "");
    item.setAttribute("aria-pressed", String(state.jsonMode === mode));
    modes.append(item);
  });
  const value = state.jsonMode === "selection" ? state.selection?.item ?? null : state.lastResponse;
  const text = JSON.stringify(value, null, 2) ?? "null";
  toolbar.append(modes, element("span", "spacer"), button("Copy JSON", () => copyText(text, "JSON")));
  body.append(toolbar, element("pre", "pre-block", text));
}
function renderLog(body) {
  const toolbar = element("div", "pane-toolbar");
  toolbar.append(element("span", "fineprint", "Requests made by this tab (newest first, max 100)"), element("span", "spacer"),
    button("Clear", () => { state.log = []; $("log-count").textContent = "0"; renderInspector(); }));
  body.append(toolbar);
  if (!state.log.length) { body.append(element("p", "inspector-empty", "No requests yet.")); return; }
  const table = element("table", "log-table");
  const head = element("tr");
  ["time", "method", "path", "status", "ms"].forEach((label) => head.append(element("th", "", label)));
  table.append(head);
  state.log.forEach((entry) => {
    const row = element("tr");
    const ok = typeof entry.status === "number" && entry.status < 400;
    row.append(element("td", "", entry.time.toLocaleTimeString()), element("td", "", entry.method), element("td", "path", entry.path),
      element("td", ok ? "status-ok" : "status-err", String(entry.status)), element("td", "", String(entry.ms)));
    table.append(row);
  });
  body.append(table);
}
function renderInspector() {
  const body = $("inspector-body");
  const foot = $("inspector-foot");
  const selection = state.selection;
  const item = selection?.item;
  body.replaceChildren();
  foot.replaceChildren();
  body.scrollTop = 0;
  document.querySelectorAll("#inspector-tabs [data-tab]").forEach((tab) => {
    tab.setAttribute("aria-selected", String(tab.dataset.tab === state.tab));
    tab.querySelector(".searched")?.remove();
    if (selection?.searched && tab.dataset.tab === selection.searched) tab.append(element("span", "searched", "searched"));
  });
  $("inspector-name").textContent = item ? item.qualname : "Code viewer";
  $("inspector-name").classList.toggle("placeholder", !item);
  $("inspector-path").textContent = item ? `${item.repository || state.repository} / ${item.file_path}:${item.start_line}–${item.end_line}${item.language && item.language !== "python" ? ` · ${languageLabel(item.language)}` : ""}` : "";
  $("copy-source").disabled = !item?.source_code;
  $("copy-location").disabled = !item;
  $("share-function").disabled = !item;
  if (state.tab === "log") { renderLog(body); return; }
  if (state.tab === "json") { renderJson(body); return; }
  if (!item) {
    const empty = element("div", "inspector-empty blank");
    const icon = element("span", "empty-icon");
    icon.innerHTML = '<svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="m8 8-4 4 4 4M16 8l4 4-4 4M13.5 5l-3 14"/></svg>';
    empty.append(icon, element("h3", "", "No function selected"));
    empty.append(element("p", "", "Ask a question, or pick a function under Code or on the Map. Its exact code, X-ray and summaries show up here."));
    empty.append(element("p", "fineprint", "Tip: click a line number to copy its location."));
    body.append(empty);
    return;
  }
  if (selection.loading) { body.append(element("p", "inspector-empty", "Loading code…")); return; }
  if (state.tab === "source") body.append(codeBlock(item));
  else if (state.tab === "vectors") renderVectors(body, item);
  else if (hooks.renderTab[state.tab]) hooks.renderTab[state.tab](body, item, { codeBlock });
  else {
    const prose = element("div", "prose");
    prose.append(element("p", "", annotationText(item, state.tab) || "No summary stored."));
    if (prefs.dev) prose.append(element("p", "fineprint", `${state.tab}_vector · ${(item.embedding_dimensions || "").toLocaleString()} dimensions`));
    else prose.append(element("p", "fineprint", "AI-written summary. Check it against the code."));
    body.append(prose);
  }
  foot.append(element("span", "", item.source_verified ? "✓ Code matches the indexed original" : "Original indexed code"));
  foot.append(element("span", "", `${item.end_line - item.start_line + 1} lines`));
  if (!prefs.dev) return;
  const hash = element("span", "", `sha256 ${item.source_sha256.slice(0, 16)}…`);
  hash.title = item.source_sha256;
  foot.append(hash);
  if (typeof item.similarity === "number") foot.append(element("span", "", `similarity ${item.similarity.toFixed(4)}`));
  foot.append(element("span", "", `id ${item.id}`));
}

// ---------- Library ----------
async function switchView(view) {
  if (!["search", "library", "graph", "playbooks"].includes(view)) view = "search";
  state.view = view;
  document.querySelectorAll("[data-view]").forEach((item) => {
    const selected = item.dataset.view === view;
    item.classList.toggle("active", selected);
    item.setAttribute("aria-pressed", String(selected));
  });
  const library = view === "library";
  hidden($("library-view"), !library);
  hidden($("search-view"), view !== "search");
  hidden($("graph-view"), view !== "graph");
  hidden($("playbooks-view"), view !== "playbooks");
  $("workspace").dataset.view = view;
  hooks.onView.forEach((fn) => fn(view));
  if (library) await loadLibrary(true);
}
async function loadLibrary(reset = false) {
  if (state.libraryLoading && !reset) return;
  const request = ++state.libraryRequest;
  state.libraryLoading = true;
  $("library-more").disabled = true;
  $("library-refresh").disabled = true;
  try {
    if (reset) {
      state.library = []; state.offset = 0;
      $("library-list").replaceChildren();
      $("library-count").textContent = "Loading…";
      hidden($("library-empty")); hidden($("library-more"));
    }
    const path = `/api/code-units?limit=200&offset=${state.offset}${state.repository ? `&repo=${encodeURIComponent(state.repository)}` : ""}`;
    const data = await api(path);
    if (request !== state.libraryRequest) return;
    state.library.push(...data.items);
    state.offset += data.items.length;
    hidden($("library-more"), data.items.length < 200);
    renderLibrary();
  } catch (error) {
    if (request === state.libraryRequest) {
      $("library-count").textContent = "Could not load functions";
      toast(error.message);
    }
  } finally {
    if (request === state.libraryRequest) {
      state.libraryLoading = false;
      $("library-more").disabled = false;
      $("library-refresh").disabled = false;
    }
  }
}
function renderLibrary() {
  const filter = $("library-filter").value.trim().toLowerCase();
  const items = state.library.filter((item) => `${item.qualname} ${item.file_path}`.toLowerCase().includes(filter));
  const container = $("library-list");
  container.replaceChildren();
  // Group by file so larger projects stay scannable; rows keep their original order.
  let currentFile = null;
  items.forEach((item) => {
    if (item.file_path !== currentFile) {
      currentFile = item.file_path;
      const label = element("div", "group-label", item.file_path);
      label.append(element("span", "count", String(items.filter((other) => other.file_path === currentFile).length)));
      container.append(label);
    }
    const row = resultRow(item, { id: "", note: `${item.end_line - item.start_line + 1} lines` });
    row.addEventListener("click", () => selectUnit(item));
    container.append(row);
  });
  markSelectedRow();
  $("library-count").textContent = filter ? `${items.length} of ${state.library.length}` : `${items.length} functions`;
  $("library-empty").textContent = filter
    ? "Nothing matches that search."
    : "Nothing here yet. Use Add code to index a Python folder.";
  hidden($("library-empty"), items.length > 0);
}

// ---------- Ingestion ----------
function openIngest() {
  // The public site cannot read server folders: start on GitHub URL instead of the hidden local tab.
  if (state.health?.deploy_mode === "public" && (state.ingestMode || "local") === "local") setIngestMode("github");
  $("ingest-dialog").showModal();
  if (state.ingestMode === "github") $("github-url").focus();
  else if (!state.uploadMode) $("folder-path").focus();
}
function setIngestMode(upload) {
  if (state.ingesting) return;
  const mode = upload === true ? "upload" : upload === false ? "local" : upload;
  state.uploadMode = mode === "upload";
  state.ingestMode = mode;
  [["local", "local-fields", "tab-local"], ["upload", "upload-fields", "tab-upload"], ["github", "github-fields", "tab-github"]].forEach(([name, fields, tab]) => {
    hidden($(fields), mode !== name);
    $(tab).classList.toggle("selected", mode === name);
    $(tab).setAttribute("aria-selected", String(mode === name));
  });
  $("ingest-button").textContent = hooks.ingestModes[mode]?.buttonLabel?.() || "Add code";
  alertText("ingest-error");
  hidden($("ingest-success"));
  hidden($("ingest-summary"));
}
window.CBA.setIngestMode = (mode) => setIngestMode(mode);
window.CBA.openIngest = () => { if (!$("ingest-dialog").open) $("ingest-dialog").showModal(); };
// Paths are relative to the chosen folder (its own name is never filtered), matching the server rules.
const SECRET_FILE = /(^|\/)(\.env[^/]*|[^/]*secrets?[^/]*|[^/]*credentials?[^/]*|[^/]*passwords?[^/]*|id_(rsa|dsa|ecdsa|ed25519)[^/]*|[^/]*\.(pem|key|p12|pfx|jks|keystore|crt|cer|asc|gpg|kdbx)|[^/]*\.tfvars|service[-_]account[^/]*\.json)$/i;
const LOCK_FILE = /(^|\/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|uv\.lock|Cargo\.lock|composer\.lock|Gemfile\.lock|go\.sum|[^/]*\.min\.(js|css)|[^/]*\.map|[^/]*\.lock)$/i;
function supportedFile(name) {
  const catalog = state.health?.languages;
  if (!catalog) return name.endsWith(".py");
  if (catalog.filenames.includes(name) || /^dockerfile/i.test(name)) return true;
  const dot = name.lastIndexOf(".");
  if (dot <= 0) return false;
  const extension = name.slice(dot);
  return catalog.extensions.includes(extension) || catalog.extensions.includes(extension.toLowerCase());
}
function languageLabel(id) {
  return state.health?.languages?.languages.find((item) => item.id === id)?.label || id;
}
window.CBA.languageLabel = (id) => languageLabel(id);
function languageMix(languages) {
  const entries = Object.entries(languages || {});
  if (!entries.length) return "";
  const files = entries.reduce((total, [, count]) => total + count, 0);
  return ` across ${entries.map(([id, count]) => `${count} ${languageLabel(id)}`).join(", ")} file${files === 1 ? "" : "s"}`;
}
window.CBA.languageMix = (languages) => languageMix(languages);
function acceptedPath(path) {
  const parts = path.split("/");
  return supportedFile(parts[parts.length - 1]) && !SECRET_FILE.test(path) && !LOCK_FILE.test(path)
    && parts.every((part) => part && !part.startsWith("."))
    && parts.slice(0, -1).every((part) => !ignoredDirs.has(part));
}
function setSelection(entries, name) {
  const seen = new Set();
  state.files = entries.filter(({ path }) => {
    const key = path.normalize("NFC").toLowerCase();
    if (!acceptedPath(path) || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  state.uploadName = name || "uploaded";
  alertText("ingest-error");
  hidden($("ingest-success"));
  const bytes = state.files.reduce((total, { file }) => total + file.size, 0);
  const skipped = entries.length - state.files.length;
  $("upload-selection").textContent = state.files.length
    ? `${state.files.length} source/doc files (${(bytes / 1024).toFixed(1)} KB) ready from "${state.uploadName}".${skipped ? ` ${skipped} other files skipped (binary, secret, lock or dependency files).` : ""} Click Add code to continue.`
    : `No supported files found${entries.length ? ` (${entries.length} other/hidden/dependency files skipped)` : ""}. Choose a folder with code (Python, JS/TS, Go, Java, Rust, C#, Ruby, PHP, C/C++, Kotlin...) or docs.`;
}
function selectFiles(event) {
  const input = event.target;
  const all = Array.from(input.files || []);
  const folder = all[0]?.webkitRelativePath ? all[0].webkitRelativePath.split("/")[0] : "";
  setSelection(all.map((file) => ({
    file, path: file.webkitRelativePath ? file.webkitRelativePath.split("/").slice(1).join("/") : file.name,
  })), folder || (all.length === 1 ? all[0].name.replace(/\.[^.]+$/, "") : "uploaded-files"));
  input.value = ""; // Allow choosing the same folder/files again after fixing them.
}
function readDirectory(reader) {
  return new Promise((resolve, reject) => reader.readEntries(resolve, reject));
}
async function collectEntry(entry, prefix, out) {
  if (entry.isFile) {
    out.push({ file: await new Promise((resolve, reject) => entry.file(resolve, reject)), path: prefix + entry.name });
  } else if (entry.isDirectory && !entry.name.startsWith(".") && !ignoredDirs.has(entry.name)) {
    const reader = entry.createReader();
    for (let batch = await readDirectory(reader); batch.length; batch = await readDirectory(reader)) {
      for (const child of batch) await collectEntry(child, `${prefix}${entry.name}/`, out);
    }
  }
}
async function dropFiles(event) {
  event.preventDefault();
  $("upload-dropzone").classList.remove("dragging");
  if (state.ingesting) return;
  const entries = Array.from(event.dataTransfer.items || [])
    .filter((item) => item.kind === "file").map((item) => item.webkitGetAsEntry?.()).filter(Boolean);
  const out = [];
  try {
    if (entries.length === 1 && entries[0].isDirectory) {
      // A single dropped folder behaves like the folder picker: paths are relative to it.
      const reader = entries[0].createReader();
      for (let batch = await readDirectory(reader); batch.length; batch = await readDirectory(reader)) {
        for (const child of batch) await collectEntry(child, "", out);
      }
      setSelection(out, entries[0].name);
    } else if (entries.length) {
      for (const entry of entries) await collectEntry(entry, "", out);
      setSelection(out, entries.length === 1 ? entries[0].name.replace(/\.[^.]+$/, "") : "uploaded-files");
    } else {
      setSelection(Array.from(event.dataTransfer.files || []).map((file) => ({ file, path: file.name })), "uploaded-files");
    }
  } catch { alertText("ingest-error", "Could not read the dropped items. Use the folder or file picker instead."); }
}
async function uploadPayload() {
  if (!state.files.length) throw new Error("Choose or drop a folder or source files first.");
  const limit = state.health?.max_upload_bytes || 8000000;
  const bytes = state.files.reduce((total, { file }) => total + file.size, 0);
  if (bytes > limit || state.files.length > 500) throw new Error("Upload is limited to 500 files and 8 MB. Choose a smaller folder.");
  const name = state.uploadName.replace(/[^A-Za-z0-9_.-]+/g, "-").replace(/^[^A-Za-z0-9]+/, "").slice(0, 60) || "uploaded";
  const files = [];
  const decoder = new TextDecoder("utf-8", { fatal: true });
  for (const { file, path } of state.files) {
    let content;
    try { content = decoder.decode(await file.arrayBuffer()); }
    catch { throw new Error(`${path} is not UTF-8 text. Remove it or use local-folder ingestion for other encodings.`); }
    files.push({ path, content });
  }
  const payload = { name, files };
  if (new Blob([JSON.stringify(payload)]).size > limit + 65536) throw new Error("Encoded upload exceeds the 8 MB request limit. Choose a smaller folder.");
  return payload;
}
async function submitIngestion(event) {
  event.preventDefault();
  if (state.ingesting) return;
  const custom = hooks.ingestModes[state.ingestMode];
  if (custom) { await custom.submit(); return; }
  if (!confirmProviderUse()) return;
  state.ingesting = true;
  ["ingest-button", "tab-local", "tab-upload", "tab-github", "close-ingest"].forEach((id) => { $(id).disabled = true; });
  hidden($("ingest-progress"), false);
  hidden($("ingest-success"));
  hidden($("ingest-summary"));
  alertText("ingest-error");
  const stopTimer = elapsedLabel("ingest-progress-text", "Reading and summarising your code…",
    "this takes a few seconds per function with an AI service", 20);
  try {
    let result;
    if (state.uploadMode) result = await api("/api/ingest-upload", await uploadPayload());
    else {
      const folder = $("folder-path").value.trim();
      if (!folder) throw new Error("Enter a local folder path.");
      const name = $("repo-name").value.trim();
      result = await api("/api/ingest", { folder, ...(name ? { name } : {}) });
    }
    $("ingest-success").textContent = prefs.dev
      ? `${result.repository_name}: ${result.units_discovered} functions indexed, ${result.vectors_generated} vectors generated. ${result.created} new · ${result.updated} updated · ${result.skipped} unchanged · ${result.deleted} removed. Provider: ${result.provider}. ${result.elapsed_seconds.toFixed(1)} s.`
      : `Done! "${result.repository_name}" is ready: ${result.units_discovered} functions and sections (${result.created} new, ${result.updated} updated, ${result.skipped} unchanged)${languageMix(result.languages)}.${result.skipped_files?.length ? ` Skipped ${result.skipped_files.length} file(s) that looked like secrets or large data.` : ""}`;
    hidden($("ingest-success"), false);
    await loadWorkspace(result.repository_name);
    resetSearch();
    hooks.onIngested.forEach((fn) => fn(result));
    toast("Project ready. Ask it a question.");
  } catch (error) { alertText("ingest-error", error.message); }
  finally {
    state.ingesting = false;
    stopTimer();
    ["ingest-button", "tab-local", "tab-upload", "tab-github", "close-ingest"].forEach((id) => { $(id).disabled = false; });
    hidden($("ingest-progress"));
  }
}
async function reindex() {
  if (!state.repository || state.ingesting) return;
  if (!confirmProviderUse()) return;
  $("reindex-button").disabled = true;
  $("reindex-button").textContent = "Re-indexing… (this can take a few minutes)";
  try {
    const summary = await api("/api/reindex", { repository: state.repository });
    await loadWorkspace(summary.repository_name);
    resetSearch();
    hooks.onIngested.forEach((fn) => fn(summary));
    toast(`Done. ${summary.units_discovered} functions are ready.`);
  } catch (error) { alertText("ask-error", error.message); }
  finally { $("reindex-button").disabled = false; $("reindex-button").textContent = "Re-index now"; }
}

// ---------- Split pane ----------
function splitterSetup() {
  const splitter = $("splitter");
  const workspace = $("workspace");
  const clamp = (value) => Math.min(80, Math.max(20, value));
  let dragging = false;
  const update = (event) => {
    const rect = workspace.getBoundingClientRect();
    const ratio = prefs.layout === "columns" ? (event.clientX - rect.left) / rect.width : (event.clientY - rect.top) / rect.height;
    prefs.split = clamp(ratio * 100);
    applyPrefs();
  };
  splitter.addEventListener("pointerdown", (event) => {
    dragging = true;
    splitter.setPointerCapture(event.pointerId);
    splitter.classList.add("dragging");
    document.body.classList.add("resizing", prefs.layout === "columns" ? "cols" : "rows");
  });
  splitter.addEventListener("pointermove", (event) => { if (dragging) update(event); });
  const stop = (event) => {
    if (!dragging) return;
    if (event.type === "pointerup") update(event); // the last pointermove can be coalesced away
    dragging = false;
    splitter.classList.remove("dragging");
    document.body.classList.remove("resizing", "cols", "rows");
    savePrefs();
  };
  splitter.addEventListener("pointerup", stop);
  splitter.addEventListener("pointercancel", stop);
  splitter.addEventListener("dblclick", () => setPref("split", defaults.split));
  splitter.addEventListener("keydown", (event) => {
    const step = event.shiftKey ? 10 : 2;
    const keys = prefs.layout === "columns" ? ["ArrowLeft", "ArrowRight"] : ["ArrowUp", "ArrowDown"];
    if (event.key === keys[0]) setPref("split", clamp(prefs.split - step));
    else if (event.key === keys[1]) setPref("split", clamp(prefs.split + step));
    else if (event.key === "Home") setPref("split", 20);
    else if (event.key === "End") setPref("split", 80);
    else return;
    event.preventDefault();
  });
}

// ---------- Wiring ----------
$("ask-form").addEventListener("submit", submitQuestion);
$("ingest-form").addEventListener("submit", submitIngestion);
$("open-ingest").addEventListener("click", openIngest);
$("close-ingest").addEventListener("click", () => $("ingest-dialog").close());
$("ingest-dialog").addEventListener("cancel", (event) => { if (state.ingesting) event.preventDefault(); });
$("tab-local").addEventListener("click", () => setIngestMode(false));
$("tab-upload").addEventListener("click", () => setIngestMode(true));
$("folder-upload").addEventListener("change", selectFiles);
$("file-upload").addEventListener("change", selectFiles);
$("choose-folder").addEventListener("click", () => $("folder-upload").click());
$("choose-files").addEventListener("click", () => $("file-upload").click());
$("upload-dropzone").addEventListener("dragover", (event) => {
  event.preventDefault();
  event.dataTransfer.dropEffect = "copy";
  $("upload-dropzone").classList.add("dragging");
});
$("upload-dropzone").addEventListener("dragleave", () => $("upload-dropzone").classList.remove("dragging"));
$("upload-dropzone").addEventListener("drop", dropFiles);
// Dropping outside the zone must not navigate the dashboard away to the file.
for (const type of ["dragover", "drop"]) window.addEventListener(type, (event) => event.preventDefault());
$("refresh-btn").addEventListener("click", () => loadWorkspace());
$("reindex-button").addEventListener("click", reindex);
$("repository-select").addEventListener("change", async (event) => {
  state.repository = event.target.value;
  event.target.title = `Project: ${state.repository}`;
  $("library-filter").value = "";
  resetSearch(); updateSearchAvailability();
  hooks.onRepository.forEach((fn) => fn(state.repository));
  if (state.view === "library") await loadLibrary(true);
});
$("perspective-select").addEventListener("change", resetSearch);
$("library-filter").addEventListener("input", renderLibrary);
$("library-refresh").addEventListener("click", () => loadLibrary(true));
$("library-more").addEventListener("click", () => loadLibrary(false));
$("history-select").addEventListener("change", useHistory);
$("copy-curl").addEventListener("click", copyCurl);
$("copy-source").addEventListener("click", () => { if (state.selection?.item?.source_code) copyText(state.selection.item.source_code, "Exact source"); });
$("copy-location").addEventListener("click", () => {
  const item = state.selection?.item;
  if (item) copyText(`${item.file_path}:${item.start_line}`, `${item.file_path}:${item.start_line}`);
});
document.querySelectorAll("[data-view]").forEach((item) => item.addEventListener("click", () => switchView(item.dataset.view)));
document.querySelectorAll("#inspector-tabs [data-tab]").forEach((tab) => tab.addEventListener("click", () => setTab(tab.dataset.tab)));
document.querySelectorAll("[data-question]").forEach((item) => item.addEventListener("click", () => {
  if (state.asking) return;
  $("question").value = item.dataset.question;
  $("perspective-select").value = item.dataset.lens;
  $("question").focus();
  $("ask-form").requestSubmit();
}));
$("font-dec").addEventListener("click", () => stepFont(-1));
$("font-inc").addEventListener("click", () => stepFont(1));
$("theme-toggle").addEventListener("click", () => setPref("theme", document.documentElement.dataset.theme === "dark" ? "light" : "dark"));
$("dev-mode").addEventListener("change", (event) => {
  setPref("dev", event.target.checked);
  loadWorkspace();
  if (state.response) renderMatches(state.response);
  if (state.view === "library") renderLibrary();
  renderInspector();
});
systemDark.addEventListener("change", applyPrefs);
$("layout-columns").addEventListener("click", () => setPref("layout", "columns"));
$("layout-rows").addEventListener("click", () => setPref("layout", "rows"));
$("reset-split").addEventListener("click", () => setPref("split", defaults.split));
$("wrap-lines").addEventListener("change", (event) => setPref("wrap", event.target.checked));
$("line-numbers").addEventListener("change", (event) => setPref("lineNumbers", event.target.checked));
document.addEventListener("click", (event) => {
  const menu = $("view-menu");
  // The status-bar key badge opens this menu from outside it; do not close it on that same click.
  if (menu.open && !menu.contains(event.target) && !event.target.closest("#key-badge")) menu.open = false;
});
document.addEventListener("keydown", (event) => {
  const mod = event.metaKey || event.ctrlKey;
  if ($("ingest-dialog").open) return;
  if (event.key === "Escape" && $("view-menu").open) { $("view-menu").open = false; return; }
  if (mod && event.key.toLowerCase() === "k") { event.preventDefault(); switchView("search"); $("question").focus(); return; }
  if (mod && event.key === "Enter" && state.view === "search") { event.preventDefault(); $("ask-form").requestSubmit(); return; }
  if (mod && event.key === "\\") { event.preventDefault(); setPref("layout", prefs.layout === "columns" ? "rows" : "columns"); return; }
  const typing = event.target.closest?.("input, textarea, select, [contenteditable]");
  if (typing || mod || event.altKey) return;
  if (event.key === "/") { event.preventDefault(); (state.view === "library" ? $("library-filter") : $("question")).focus(); }
  else if (event.key === "j") moveSelection(1);
  else if (event.key === "k") moveSelection(-1);
  else if (/^[1-9]$/.test(event.key)) { const tab = tabOrder[Number(event.key) - 1]; if (prefs.dev || !devTabs.has(tab)) setTab(tab); }
});

applyPrefs();

// Optional visitor API key (Settings → API key).
$("key-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const value = $("key-input").value.trim();
  if (!/^AIza[0-9A-Za-z_-]{35}$/.test(value)) {
    toast("That does not look like a Gemini API key. They start with \u201cAIza\u201d and are 39 characters long.");
    $("key-input").focus();
    return;
  }
  setVisitorKey(value);
  toast("Using your own Gemini key for this tab.");
});
$("key-clear").addEventListener("click", () => { setVisitorKey(""); toast("Back to the shared key."); });
$("key-badge").addEventListener("click", () => openKeyPanel());
window.addEventListener("cba:keychange", updateKeyUi);
// Quota or rate limit hit: explain, and offer the key box when the visitor is on the shared key.
window.addEventListener("cba:quota", (event) => {
  if (!event.detail.ownKey && state.health?.configured_provider !== "offline") {
    setTimeout(() => openKeyPanel(), 400);
  }
});

splitterSetup();
renderHistory();
renderInspector();
// ---- Accounts: sign-in gate ------------------------------------------------------------------------------
// When the server requires an account, the sign-in screen is shown first; the workspace (and any shared deep
// link in the URL) loads only after a session exists. Local installs without accounts skip straight to the app.
function initials(name) {
  return (name || "?").split(/\s+/).filter(Boolean).slice(0, 2).map((part) => part[0].toUpperCase()).join("") || "?";
}
const AUTH_COPY = {
  login: ["Welcome back", "Sign in to CodePrism", "Welcome back. Sign in to your projects."],
  signup: ["Get started", "Create your CodePrism account", "Free. Your projects stay private to you."],
  forgot: ["Account recovery", "Reset your password", "Enter your account email and we'll send you a link to choose a new password."],
  reset: ["Account recovery", "Choose a new password", "Pick a new password for your account."],
};
function setAuthMode(mode) {
  auth.mode = mode;
  const signup = mode === "signup";
  const recovery = mode === "forgot" || mode === "reset";
  const [kicker, title, sub] = AUTH_COPY[mode];
  $("auth-kicker").textContent = kicker;
  $("auth-title").textContent = title;
  $("auth-sub").textContent = sub;
  hidden($("auth-form"), recovery);
  hidden($("forgot-form"), mode !== "forgot");
  hidden($("reset-form"), mode !== "reset");
  hidden(document.querySelector(".auth-switch"), recovery);
  hidden($("google-signin"), recovery || !auth.google);
  hidden($("google-divider"), recovery || !auth.google);
  hidden($("demo-divider"), recovery || !auth.demos.length);
  hidden($("auth-demos"), recovery);
  // Lets CSS compact the card when the Google button is shown as well (so short screens still need no scroll).
  document.querySelector(".auth-card").classList.toggle("with-google", auth.google && !recovery);
  document.querySelector(".auth-card").dataset.mode = mode;
  hidden($("forgot-open"), signup || !auth.reset);
  ["forgot-error", "forgot-done", "reset-error"].forEach((id) => alertText(id));
  hidden($("auth-name-field"), !signup);
  hidden($("auth-password-hint"), !signup);
  $("auth-password").autocomplete = signup ? "new-password" : "current-password";
  $("auth-submit").textContent = signup ? "Create account" : "Sign in";
  [["auth-tab-login", !signup], ["auth-tab-signup", signup]].forEach(([id, on]) => {
    $(id).setAttribute("aria-selected", String(on));
    $(id).setAttribute("aria-pressed", String(on));
  });
  alertText("auth-error");
}
function renderDemos() {
  const box = $("auth-demos");
  box.replaceChildren();
  auth.demos.forEach((demo) => {
    const button = element("button", "btn demo-login");
    button.type = "button";
    const label = element("span", "demo-label");
    label.append(element("strong", "", demo.name), element("small", "", `${demo.email} / ${demo.password}`));
    button.title = `Sign in as ${demo.name}`;
    button.append(label, element("span", "demo-go", "→"));
    button.addEventListener("click", () => signInWith("/api/auth/demo", { account: demo.id }, button));
    box.append(button);
  });
}
function showAuthScreen(show) {
  hidden($("auth-screen"), !show);
  document.querySelector(".app").classList.toggle("hidden", show);
  document.documentElement.classList.toggle("auth-open", show);
  const first = { signup: "auth-name", forgot: "forgot-email", reset: "reset-password" }[auth.mode] || "auth-email";
  if (show) setTimeout(() => $(first).focus(), 50);
}
function authNotice(message, kind = "success") {
  const box = $("auth-notice");
  box.className = `alert ${kind}`;
  box.textContent = message;
  hidden(box, !message);
}
$("forgot-open").addEventListener("click", () => {
  $("forgot-email").value = $("auth-email").value.trim();
  setAuthMode("forgot");
  $("forgot-email").focus();
});
["forgot-back", "reset-back"].forEach((id) => $(id).addEventListener("click", () => { setAuthMode("login"); $("auth-email").focus(); }));
$("forgot-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const email = $("forgot-email").value.trim();
  alertText("forgot-error"); alertText("forgot-done");
  if (!email) { alertText("forgot-error", "Enter the email you signed up with."); return; }
  $("forgot-submit").disabled = true;
  try {
    const data = await api("/api/auth/forgot", { email });
    alertText("forgot-done", data.detail);
  } catch (error) { alertText("forgot-error", error.message); }
  finally { $("forgot-submit").disabled = false; }
});
$("reset-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const password = $("reset-password").value;
  alertText("reset-error");
  if (password.length < 8) { alertText("reset-error", "Use at least 8 characters."); return; }
  if (password !== $("reset-confirm").value) { alertText("reset-error", "The two passwords don't match."); return; }
  $("reset-submit").disabled = true;
  try {
    const data = await api("/api/auth/reset", { token: auth.resetToken, password });
    auth.resetToken = "";
    auth.user = data.user;
    renderAccount();
    showAuthScreen(false);
    await startWorkspace();
    toast("Password updated. You're signed in.");
  } catch (error) { alertText("reset-error", error.message); }
  finally { $("reset-submit").disabled = false; }
});
function renderAccount() {
  const user = auth.user;
  hidden($("account-menu"), !user);
  if (!user) return;
  const letters = initials(user.name);
  $("account-avatar").textContent = letters;
  $("account-avatar-lg").textContent = letters;
  $("account-name").textContent = user.name;
  $("account-email").textContent = user.demo ? `${user.email} · demo account` : user.email;
  $("account-menu").querySelector("summary").title = `${user.name} (${user.email})`;
  refreshAccountActions();
}
let workspaceStarted = false;
function startWorkspace() {
  if (workspaceStarted) return loadWorkspace(state.repository || undefined);
  workspaceStarted = true;
  // features.js restores a shared deep link (if any) once the workspace is loaded.
  const sharedRepo = new URLSearchParams(location.hash.slice(1)).get("repo") || undefined;
  window.CBA.ready = loadWorkspace(sharedRepo).then(() => hooks.onReady?.());
  return window.CBA.ready;
}
async function signInWith(path, body, busyButton) {
  const submit = busyButton || $("auth-submit");
  const original = submit.innerHTML;
  submit.disabled = true;
  alertText("auth-error");
  try {
    const data = await api(path, body);
    auth.user = data.user;
    renderAccount();
    showAuthScreen(false);
    $("auth-password").value = "";
    await startWorkspace();
  } catch (error) {
    alertText("auth-error", error.message);
  } finally {
    submit.disabled = false;
    submit.innerHTML = original;
  }
}
$("auth-reveal").addEventListener("click", () => {
  const input = $("auth-password");
  const show = input.type === "password";
  input.type = show ? "text" : "password";
  $("auth-reveal").setAttribute("aria-pressed", String(show));
  $("auth-reveal").setAttribute("aria-label", show ? "Hide password" : "Show password");
  $("auth-reveal").title = show ? "Hide password" : "Show password";
  input.focus();
});
$("auth-tab-login").addEventListener("click", () => setAuthMode("login"));
$("auth-tab-signup").addEventListener("click", () => setAuthMode("signup"));
$("auth-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const email = $("auth-email").value.trim();
  const password = $("auth-password").value;
  if (!email || !password) { alertText("auth-error", "Enter your email and password."); return; }
  if (auth.mode === "signup") {
    const name = $("auth-name").value.trim();
    if (!name) { alertText("auth-error", "Enter your name."); $("auth-name").focus(); return; }
    if (password.length < 8) { alertText("auth-error", "Use at least 8 characters for your password."); return; }
    signInWith("/api/auth/signup", { name, email, password });
  } else {
    signInWith("/api/auth/login", { email, password });
  }
});
$("sign-out").addEventListener("click", async () => {
  try { await api("/api/auth/logout", {}); } catch { /* the session is cleared below either way */ }
  location.hash = "";
  location.reload();
});
// ---- Account and project deletion ---------------------------------------------------------------------
async function apiDelete(path, body) {
  const response = await fetch(path, {
    method: "DELETE", credentials: "same-origin", cache: "no-store",
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    let detail = data.detail || "The request could not be completed.";
    if (Array.isArray(detail)) detail = detail.map((item) => item.msg).join("; ");
    throw new Error(String(detail));
  }
  return data;
}
function ownProjects() { return state.repos.filter((repo) => !repo.shared); }
function refreshAccountActions() {
  const repo = state.repos.find((item) => item.name === state.repository);
  const own = Boolean(auth.user && repo && !repo.shared);
  hidden($("delete-project"), !own);
  $("delete-project").textContent = own ? `Delete “${repo.name}”` : "Delete this project";
  hidden($("open-delete-account"), !auth.user || auth.user.demo);
  $("account-note").textContent = auth.user?.demo
    ? "This is a shared demo account: anyone can sign in to it, so anything you import here is visible to other demo users."
    : "Projects you add are private to this account. Shared projects are available to everyone.";
}
hooks.onRepository.push(refreshAccountActions);
$("account-menu").addEventListener("toggle", refreshAccountActions);
$("delete-project").addEventListener("click", async () => {
  const name = state.repository;
  if (!name || !window.confirm(`Delete “${name}”? Its indexed code and annotations are removed for good.`)) return;
  try {
    await apiDelete(`/api/repos/${encodeURIComponent(name)}`);
    $("account-menu").open = false;
    state.repository = "";
    await loadWorkspace();
    toast(`Deleted “${name}”.`);
  } catch (error) { toast(error.message); }
});
function syncDeleteButton() {
  const needsPassword = Boolean(auth.user?.has_password);
  $("confirm-delete").disabled = !((!needsPassword || $("delete-password").value) && $("delete-confirm").value.trim().toUpperCase() === "DELETE");
}
$("open-delete-account").addEventListener("click", () => {
  $("account-menu").open = false;
  const mine = ownProjects();
  $("delete-summary").textContent = mine.length
    ? `Will be deleted: ${mine.length === 1 ? "1 project" : `${mine.length} projects`} (${mine.map((repo) => repo.name).join(", ")}).`
    : "You have no private projects. Only your account will be deleted.";
  ["delete-password", "delete-confirm"].forEach((id) => { $(id).value = ""; });
  hidden($("delete-password").closest("label"), !auth.user?.has_password);
  alertText("delete-error");
  syncDeleteButton();
  $("delete-dialog").showModal();
  (auth.user?.has_password ? $("delete-password") : $("delete-confirm")).focus();
});
["delete-password", "delete-confirm"].forEach((id) => $(id).addEventListener("input", syncDeleteButton));
["close-delete", "cancel-delete"].forEach((id) => $(id).addEventListener("click", () => $("delete-dialog").close()));
$("delete-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = $("confirm-delete");
  submit.disabled = true;
  submit.textContent = "Deleting…";
  try {
    await apiDelete("/api/auth/account", { password: $("delete-password").value, confirm: $("delete-confirm").value });
    location.hash = "";
    location.replace("/?deleted=1");
  } catch (error) {
    alertText("delete-error", error.message);
    submit.textContent = "Delete account";
    syncDeleteButton();
  }
});
window.addEventListener("cba:signed-out", () => {
  if (!auth.user) return;
  auth.user = null;
  renderAccount();
  setAuthMode("login");
  showAuthScreen(true);
  alertText("auth-error", "Your session ended. Please sign in again.");
});
(async function boot() {
  let session = { required: false, user: null, demo_accounts: [] };
  try {
    const response = await fetch("/api/auth/session", { credentials: "same-origin", cache: "no-store" });
    if (response.ok) session = await response.json();
  } catch { /* server unreachable: loadWorkspace reports it */ }
  auth.demos = session.demo_accounts || [];
  auth.user = session.user;
  auth.google = Boolean(session.google);
  auth.reset = Boolean(session.password_reset);
  renderDemos();
  renderAccount();
  if (session.required && !session.user) {
    const params = new URLSearchParams(location.search);
    setAuthMode(params.get("signup") ? "signup" : "login");
    showAuthScreen(true);
    if (params.get("deleted")) authNotice("Your account and its projects were deleted.");
    const googleErrors = {
      google_cancelled: "Google sign-in was cancelled.",
      google_failed: "Google sign-in didn't complete. Please try again.",
      google_reserved: "That Google address is reserved for a demo account.",
      google_off: "Google sign-in isn't set up on this site yet.",
    };
    if (googleErrors[params.get("auth_error")]) authNotice(googleErrors[params.get("auth_error")], "error");
    const token = params.get("reset");
    if (token && auth.reset) {
      // Keep the token out of the address bar (and browser history) once it has been read.
      auth.resetToken = token;
      let valid = false;
      try { valid = (await api(`/api/auth/reset/check?token=${encodeURIComponent(token)}`)).valid; } catch { valid = false; }
      if (valid) setAuthMode("reset");
      else authNotice("This reset link has expired or was already used. Ask for a new one below.", "error");
      if (!valid) setAuthMode("forgot");
      showAuthScreen(true);
    }
    if (["deleted", "reset", "auth_error"].some((key) => params.has(key))) history.replaceState(null, "", "/");
    return;
  }
  startWorkspace();
})();
