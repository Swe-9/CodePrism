"use strict";

// Map, playbooks, summary card, GitHub import, X-ray, perspective compare and share links.
// Like app.js, every dynamic string is rendered with textContent / DOM nodes, never HTML.
(function () {
  const cba = window.CBA;
  if (!cba) return;
  const { state, hooks, element, button, hidden, toast, copyText, api } = cba;
  const $ = (id) => document.getElementById(id);
  const cache = { graph: new Map(), summary: new Map(), playbooks: new Map(), xray: new Map() };
  const LENSES = ["behavior", "errors", "architecture"];
  const VERDICT = {
    confirmed: ["Agrees", "ok", "The AI annotation and the code agree."],
    code_only: ["Code only", "info", "Visible in the code; the annotation does not mention it."],
    annotation_only: ["AI only", "warn", "The annotation mentions it but it is not in this function's code."],
    contradiction: ["Contradiction", "bad", "The annotation says it is not used, but the code uses it."],
    agreed_absent: ["Not used", "muted", "The annotation says it is not used and the code agrees."],
    context_only: ["Context only", "muted", "Mentioned only as module/class context."],
  };
  const MARK_LABEL = { io: "I/O", sql: "SQL", raise: "Raise", handler: "Handles", guard: "Guard", return: "Return", timeout: "Timeout", retry: "Retry", log: "Log" };
  let graph = null;
  let graphRepo = null;
  let restoring = true; // until the initial deep link (if any) has been restored
  let playbookFilter = "all";
  let openPlaybook = null;
  let lastSearch = null;
  let activeSim = null;

  // ---------- helpers ----------
  const enc = encodeURIComponent;
  function text(tag, cls, value) { return element(tag, cls, value == null ? "" : String(value)); }
  function plural(count, word, suffix = "s") { return `${count} ${word}${count === 1 ? "" : suffix}`; }
  async function cached(map, key, loader) {
    if (map.has(key)) return map.get(key);
    const value = await loader();
    map.set(key, value);
    return value;
  }
  function invalidate(repo) {
    [cache.graph, cache.summary, cache.playbooks].forEach((map) => map.delete(repo));
    cache.xray.clear();
    if (graphRepo === repo) graphRepo = null;
  }
  function chip(label, cls = "") { return text("span", `chip ${cls}`.trim(), label); }
  function verdictChip(verdict) {
    const [label, tone, help] = VERDICT[verdict] || [verdict, "muted", ""];
    const item = chip(label, `verdict ${tone}`);
    item.title = help;
    return item;
  }
  function unitLink(ref, label) {
    const link = button(label || ref.qualname, () => openUnit(ref.id, "source"), "unit-link");
    link.title = `${ref.file}:${ref.line}`;
    return link;
  }
  async function openUnit(id, tab) {
    const listItem = state.library.find((item) => item.id === id) || { id, qualname: "…", file_path: "", start_line: 1, end_line: 1 };
    await cba.selectUnit(listItem, tab);
  }

  // ---------- share links ----------
  // Links use the hash so nothing is sent to the server (and they survive reloads).
  // Functions are keyed by repo + file + qualname, which stay stable across re-indexing.
  function currentLink() {
    const params = new URLSearchParams();
    if (state.repository) params.set("repo", state.repository);
    const item = state.selection?.item;
    if (state.view !== "search") params.set("view", state.view);
    if (state.view === "graph" && graph?.focused && !activeSim) params.set("node", graph.focused);
    if (state.view === "graph" && activeSim) {
      params.set("simulate", activeSim.target.id);
      params.set("scenario", activeSim.scenario.id);
    }
    if (state.view === "playbooks" && openPlaybook) params.set("playbook", openPlaybook);
    if (state.view === "search" && lastSearch && state.response) {
      params.set("q", lastSearch.question);
      if (lastSearch.perspective) params.set("lens", lastSearch.perspective);
    }
    if (item?.qualname && item.file_path) {
      params.set("fn", item.qualname);
      params.set("file", item.file_path);
      if (state.tab && state.tab !== "source") params.set("tab", state.tab);
    }
    return `${location.origin}${location.pathname}#${params.toString()}`;
  }
  function searchLink() {
    const params = new URLSearchParams({ repo: state.repository, q: lastSearch?.question || $("question").value.trim() });
    if (lastSearch?.perspective) params.set("lens", lastSearch.perspective);
    return `${location.origin}${location.pathname}#${params.toString()}`;
  }
  function functionLink() {
    const item = state.selection?.item;
    if (!item) return currentLink();
    const params = new URLSearchParams({ repo: item.repository || state.repository, fn: item.qualname, file: item.file_path });
    if (state.tab && state.tab !== "source") params.set("tab", state.tab);
    return `${location.origin}${location.pathname}#${params.toString()}`;
  }
  function slackText(url, label) { return `${label}\n${url}`; }
  function syncHash() {
    if (restoring) return;
    const url = currentLink();
    const hash = url.slice(url.indexOf("#"));
    if (hash !== location.hash) history.replaceState(null, "", hash === "#" ? location.pathname : hash);
  }
  async function restoreFromHash() {
    const params = new URLSearchParams(location.hash.slice(1));
    // #github=<url> (or ?repo_url=<url>) opens the GitHub import with that repo already previewed.
    const shared = params.get("github") || new URLSearchParams(location.search).get("repo_url");
    if (shared) {
      restoring = false;
      history.replaceState(null, "", location.pathname);
      openGithubImport(shared, { preview: true });
      return;
    }
    if (![...params.keys()].length) { restoring = false; return; }
    restoring = true;
    try {
      const repo = params.get("repo");
      if (repo && repo !== state.repository) {
        if (!state.repos.some((item) => item.name === repo)) { toast(`Project "${repo}" is not indexed on this computer.`); return; }
        $("repository-select").value = repo;
        $("repository-select").dispatchEvent(new Event("change"));
        await new Promise((resolve) => setTimeout(resolve, 0));
      }
      const view = params.get("view") || "search";
      const q = params.get("q");
      await cba.switchView(view);
      if (view === "search" && q) {
        $("question").value = q;
        $("perspective-select").value = params.get("lens") || "";
        if (!$("ask-button").disabled) $("ask-form").requestSubmit();
      }
      if (view === "graph" && params.get("node")) await focusWhenReady(params.get("node"));
      if (view === "graph" && params.get("simulate")) await runSimulation(params.get("simulate"), params.get("scenario") || "outage");
      if (view === "playbooks" && params.get("playbook")) { openPlaybook = params.get("playbook"); await renderPlaybooks(); }
      const fn = params.get("fn");
      if (fn) {
        try {
          const found = await api(`/api/resolve-unit?repo=${enc(state.repository)}&qualname=${enc(fn)}&file=${enc(params.get("file") || "")}`);
          await cba.selectUnit(found.items[0], params.get("tab") || "source");
        } catch (error) { toast(`Shared function not found: ${error.message}`); }
      }
    } finally {
      restoring = false;
      syncHash();
    }
  }

  // ---------- summary card ----------
  function sourceLine(source) {
    if (!source) return null;
    const line = element("p", "summary-source");
    if (source.kind === "github") {
      const link = element("a", "", `github.com/${source.owner}/${source.repo}${source.subpath ? `/${source.subpath}` : ""}`);
      link.href = source.url; link.target = "_blank"; link.rel = "noopener noreferrer";
      line.append(chip("GitHub"), link, text("span", "fineprint", `${source.ref}${source.commit ? ` @ ${source.commit.slice(0, 7)}` : ""}`));
      const latest = button("Re-import latest", () => openGithubImport(source.url, { preview: true }), "link-btn");
      latest.title = "Check GitHub for newer commits; unchanged functions are not re-annotated";
      line.append(latest);
    } else {
      line.append(chip(source.kind === "upload" ? "Upload" : "Local folder"), text("span", "fineprint", source.label || ""));
    }
    return line;
  }
  function renderSummary(target, summary, { compact = false } = {}) {
    target.replaceChildren();
    hidden(target, !summary);
    if (!summary) return;
    const head = element("div", "summary-head");
    const title = element("div");
    title.append(text("h2", "", compact ? "Code summary" : summary.repository), text("p", "summary-headline", summary.headline));
    head.append(title);
    if (!compact) {
      const actions = element("div", "head-actions");
      actions.append(button("Copy summary", () => copyText(summaryMarkdown(summary), "Summary")), button("Open map", () => cba.switchView("graph")));
      head.append(actions);
    }
    target.append(head);
    const source = sourceLine(summary.source);
    if (source) target.append(source);
    if (summary.languages?.length) {
      const row = element("div", "summary-row");
      row.append(text("span", "summary-label", "Languages"));
      const chips = element("div", "chips");
      summary.languages.forEach((lang) => {
        const item = chip(`${lang.label} \u00b7 ${lang.files}`, `lang-badge lang-${lang.id}${lang.code ? "" : " muted"}`);
        item.title = `${plural(lang.files, "file")}, ${plural(lang.units, lang.code ? "indexed unit" : "section")}`;
        chips.append(item);
      });
      row.append(chips);
      target.append(row);
    }
    const stats = element("div", "summary-stats");
    [["functions", "Functions"], ["sections", "Doc sections"], ["files", "Files"], ["resources", "Services"], ["tables", "Tables"], ["entry_points", "Entry points"], ["call_edges", "Calls"]]
      .forEach(([key, label]) => { const cell = element("div", "stat"); cell.append(text("strong", "", summary.counts[key]), text("span", "", label)); stats.append(cell); });
    target.append(stats);
    if (summary.dependencies.length) {
      const row = element("div", "summary-row");
      row.append(text("span", "summary-label", "Connects to"));
      const chips = element("div", "chips");
      summary.dependencies.forEach((dep) => {
        const docsOnly = !dep.functions;
        const item = button(docsOnly ? `${dep.label} · docs only` : `${dep.label} · ${dep.functions}`, () => { cba.switchView("graph").then(() => focusWhenReady(`res:${dep.id}`)); }, `chip kind-${dep.kind} clickable${docsOnly ? " muted" : ""}`);
        item.title = docsOnly
          ? `Named in ${plural(dep.documents || 0, "doc/config section")}, but no code using it was recognised. Click to see it on the map.`
          : `${plural(dep.functions, "function")} directly${dep.indirect ? `, ${dep.indirect} more through calls` : ""}. Click to see them on the map.`;
        chips.append(item);
      });
      row.append(chips);
      target.append(row);
    }
    if (!compact && summary.tables.length) {
      const row = element("div", "summary-row");
      row.append(text("span", "summary-label", "Tables"));
      const chips = element("div", "chips");
      summary.tables.forEach((table) => {
        const item = button(table.name, () => { cba.switchView("graph").then(() => focusWhenReady(`table:${table.name}`)); }, "chip table clickable");
        item.title = `${plural(table.functions, "function")} · ${Object.entries(table.ops).map(([op, n]) => `${op} ×${n}`).join(", ")}`;
        chips.append(item);
      });
      row.append(chips);
      target.append(row);
    }
    if (!compact && summary.error_surface.length) {
      const row = element("div", "summary-row");
      row.append(text("span", "summary-label", "Errors raised"));
      const chips = element("div", "chips");
      summary.error_surface.forEach((item) => {
        const pill = button(`${item.status} · ${item.count}`, () => { openPlaybook = `failure:http:${item.status}`; cba.switchView("playbooks"); }, `chip status s${String(item.status)[0]} clickable`);
        pill.title = `${item.phrase}: raised at ${plural(item.count, "place")}. Click for its playbook.`;
        chips.append(pill);
      });
      row.append(chips);
      target.append(row);
    }
    if (!compact) {
      const grid = element("div", "summary-grid");
      const listBlock = (title, items, render) => {
        if (!items.length) return;
        const block = element("div", "summary-block");
        block.append(text("h3", "", title));
        const list = element("ul");
        items.forEach((item) => { const li = element("li"); render(li, item); list.append(li); });
        block.append(list);
        grid.append(block);
      };
      listBlock("Entry points", summary.entry_points.slice(0, 6), (li, item) => li.append(text("span", "fineprint", item.label), document.createTextNode(" "), unitLink(item)));
      listBlock("Most complex", summary.hotspots.complex, (li, item) => li.append(unitLink(item), text("span", "fineprint", ` complexity ${item.complexity}`)));
      listBlock("Most called", summary.hotspots.most_called, (li, item) => li.append(unitLink(item), text("span", "fineprint", ` ${plural(item.callers, "caller")}`)));
      listBlock("Watch out", summary.risks, (li, item) => { li.className = `risk ${item.level}`; li.textContent = item.text; });
      if (grid.children.length) target.append(grid);
      if (summary.counts.playbooks) {
        const row = element("p", "summary-foot");
        row.append(button(`View ${plural(summary.counts.playbooks, "playbook")}`, () => cba.switchView("playbooks"), "link-btn"));
        row.append(text("span", "fineprint", ` · ${summary.method}`));
        target.append(row);
      }
    } else if (summary.risks.length) {
      target.append(text("p", "fineprint", summary.risks.map((item) => item.text).join(" · ")));
    }
  }
  function summaryMarkdown(summary) {
    const lines = [`*${summary.repository}*: ${summary.headline}`];
    if (summary.tables.length) lines.push(`Tables: ${summary.tables.map((t) => t.name).join(", ")}`);
    if (summary.error_surface.length) lines.push(`HTTP errors raised: ${summary.error_surface.map((e) => `${e.status}×${e.count}`).join(", ")}`);
    summary.risks.forEach((risk) => lines.push(`- ${risk.text}`));
    lines.push(`${location.origin}${location.pathname}#${new URLSearchParams({ repo: summary.repository, view: "library" })}`);
    return lines.join("\n");
  }
  async function loadSummary() {
    const repo = state.repository;
    if (!repo) { hidden($("summary-card")); return; }
    try {
      const summary = await cached(cache.summary, repo, () => api(`/api/repos/${enc(repo)}/summary`));
      if (repo === state.repository) renderSummary($("summary-card"), summary);
    } catch { hidden($("summary-card")); }
  }

  // ---------- map ----------
  function ensureGraph() {
    if (graph) return graph;
    graph = new window.CodeGraph($("graph-canvas"), { onFocus: (id, info) => { renderGraphPanel(id, info); syncHash(); } });
    return graph;
  }
  let graphLoading = null;
  function loadGraph() {
    // Share one in-flight load: a second setData() would wipe a focus applied meanwhile.
    const repo = state.repository;
    if (graphLoading && graphLoading.repo === repo) return graphLoading.promise;
    const promise = loadGraphNow().finally(() => { if (graphLoading?.promise === promise) graphLoading = null; });
    graphLoading = { repo, promise };
    return promise;
  }
  async function loadGraphNow() {
    const repo = state.repository;
    if (!repo) { $("graph-status").textContent = "Add code to see its map."; hidden($("graph-status"), false); return; }
    if (graphRepo === repo && graph) return;
    hidden($("graph-status"), false);
    $("graph-status").textContent = "Building the map…";
    try {
      const data = await cached(cache.graph, repo, () => api(`/api/repos/${enc(repo)}/graph`));
      if (repo !== state.repository) return;
      ensureGraph().setData(data);
      graphRepo = repo;
      const list = $("graph-node-list");
      list.replaceChildren();
      data.nodes.slice().sort((a, b) => (a.type === "function") - (b.type === "function") || a.label.localeCompare(b.label)).forEach((node) => {
        const option = element("option");
        option.value = node.type === "function" ? node.qualname : node.label;
        option.label = node.type === "function" ? node.file : node.type;
        list.append(option);
      });
      const { stats } = data;
      $("graph-status").textContent = `${plural(stats.functions, "function")} · ${plural(stats.resources, "service")} · ${plural(stats.tables, "table")} · ${plural(stats.call_edges, "call")}`;
      renderGraphPanel(null, null);
    } catch (error) {
      $("graph-status").textContent = `Could not build the map: ${error.message}`;
    }
  }
  async function focusWhenReady(id) {
    await loadGraph();
    if (!graph?.byId?.has(id)) { toast("That item is not on this project's map."); return; }
    graph.focus(id, { center: true });
  }
  function findNode(query) {
    if (!graph?.nodes) return null;
    const q = query.trim().toLowerCase();
    if (!q) return null;
    return graph.nodes.find((node) => node.label.toLowerCase() === q || node.qualname?.toLowerCase() === q)
      || graph.nodes.find((node) => node.type !== "function" && node.label.toLowerCase().includes(q))
      || graph.nodes.find((node) => (node.qualname || node.label).toLowerCase().includes(q));
  }
  function evidenceLine(edge) {
    const parts = [];
    if (edge.lines?.length) parts.push(`line${edge.lines.length > 1 ? "s" : ""} ${edge.lines.slice(0, 4).join(", ")}${edge.lines.length > 4 ? "…" : ""}`);
    if (edge.ops?.length) parts.push(edge.ops.join("/"));
    return parts.join(" · ");
  }
  function provenanceChip(edge) {
    const map = { confirmed: ["code + AI", "ok"], code: ["code", "info"], annotation: ["AI only", "warn"] };
    const [label, tone] = map[edge.provenance] || [edge.provenance, "muted"];
    const item = chip(label, `verdict ${tone}`);
    item.title = edge.provenance === "annotation" ? "Only the AI annotation names this link; it was not found in the code." : edge.provenance === "confirmed" ? "Found in the code and named by the AI annotation." : "Found in the code by static analysis.";
    return item;
  }
  function fnRow(id, edges) {
    const node = graph.byId.get(id);
    const row = element("li", "graph-fn");
    const name = button(node.qualname, () => openUnit(id, "xray"), "unit-link");
    name.title = `Open ${node.qualname} in the X-ray`;
    const focus = button("◎", () => graph.focus(id, { center: true }), "icon-mini");
    focus.title = "Focus this function on the map";
    focus.setAttribute("aria-label", `Focus ${node.qualname} on the map`);
    row.append(name, focus, text("span", "fineprint", `${node.file}:${node.start_line}`));
    if (node.language && node.language !== "python") row.append(chip(cba.languageLabel(node.language), `lang-badge lang-${node.language}`));
    (edges || []).slice(0, 2).forEach((edge) => {
      const meta = element("span", "edge-meta");
      meta.append(provenanceChip(edge), text("span", "fineprint", evidenceLine(edge)));
      if (edge.flag === "contradiction") meta.append(chip("contradiction", "verdict bad"));
      row.append(meta);
      if (edge.quote) { const quote = text("q", "edge-quote", edge.quote); row.append(quote); }
    });
    return row;
  }
  function renderGraphPanel(id, info) {
    const panel = $("graph-panel");
    panel.replaceChildren();
    panel.classList.remove("sim-mode");
    if (id) activeSim = null;
    if (!id || !info) {
      panel.append(text("p", "fineprint", "Click a service like Redis, a table like payments, or any function to highlight everything connected to it, then press Analyze impact to trace what would break if it went down, slowed down or changed (static analysis of the code; nothing is run). Drag to pan, scroll to zoom, drag a node to move it."));
      return;
    }
    const node = info.node;
    const head = element("div", "graph-panel-head");
    const title = element("div");
    const kind = node.type === "resource" ? node.kind : node.type;
    title.append(chip(kind), text("h3", "", node.type === "function" ? node.qualname : node.label));
    const actions = element("div", "head-actions");
    actions.append(button("Copy link", () => copyText(slackText(currentLink(), `${node.label} on the ${state.repository} map`), "Map link")));
    actions.prepend(simulateControl(node));
    if (node.type === "resource") {
      const book = `incident:${node.resource}`;
      actions.append(button("Incident playbook", () => { openPlaybook = book; cba.switchView("playbooks"); }));
    }
    if (node.type === "function") actions.append(button("Open X-ray", () => openUnit(node.id, "xray")));
    actions.append(button("Clear", () => graph.clear()));
    head.append(title, actions);
    panel.append(head);
    if (node.type !== "function") {
      panel.append(text("p", "graph-panel-sum", `${plural(info.direct.length, "function")} connect${info.direct.length === 1 ? "s" : ""} directly${info.indirect.length ? `; ${info.indirect.length} more reach ${node.type === "table" ? "it" : "it"} through calls` : ""}.`));
      if (node.type === "table" && node.stores?.length) panel.append(text("p", "fineprint", `Stored in ${node.stores.join(", ")}`));
      const list = element("ul", "graph-fn-list");
      info.direct.sort((a, b) => graph.byId.get(a).file.localeCompare(graph.byId.get(b).file)).forEach((fid) => list.append(fnRow(fid, info.evidence.get(fid))));
      panel.append(list);
      if (info.indirect.length) {
        panel.append(text("h4", "", "Reached through calls"));
        const more = element("ul", "graph-fn-list weak");
        info.indirect.forEach((fid) => more.append(fnRow(fid)));
        panel.append(more);
      }
      return;
    }
    panel.append(text("p", "fineprint", `${node.file}:${node.start_line}–${node.end_line}${node.entry_points?.length ? ` · ${node.entry_points.map((e) => e.label).join(", ")}` : ""}${node.complexity ? ` · complexity ${node.complexity}` : ""}`));
    const group = (title, ids, render) => {
      if (!ids.length) return;
      panel.append(text("h4", "", `${title} (${ids.length})`));
      const wrap = element("div", "chips");
      ids.forEach((nid) => wrap.append(render(nid)));
      panel.append(wrap);
    };
    const nodeChip = (nid) => {
      const target = graph.byId.get(nid);
      const edge = info.evidence.get(nid)?.[0];
      const item = button(target.type === "function" ? target.qualname : target.label, () => graph.focus(nid, { center: true }), `chip clickable type-${target.type}${edge ? ` prov-${edge.provenance}` : ""}`);
      item.title = edge ? `${edge.provenance === "annotation" ? "AI annotation only" : edge.provenance === "confirmed" ? "Code + AI agree" : "Found in code"}${evidenceLine(edge) ? ` · ${evidenceLine(edge)}` : ""}` : target.file || "";
      return item;
    };
    group("Uses", info.resources, nodeChip);
    group("Tables", info.tables, nodeChip);
    group("Calls", info.callees, nodeChip);
    group("Called by", info.callers, nodeChip);
    group("Reached from", info.indirect, nodeChip);
    if (![...info.resources, ...info.tables, ...info.callees, ...info.callers].length) panel.append(text("p", "fineprint", "No external services, tables or resolved calls were found for this function."));
  }

  // ---------- static impact analysis (what breaks if this fails or changes) ----------
  const SCENARIO_LABELS = {
    outage: { label: "Outage", resource: "Down / unreachable", table: "Unavailable / locked", function: "Throws an error" },
    latency: { label: "Slowdown", resource: "Very slow", table: "Slow / blocked queries", function: "Very slow" },
    schema_change: { label: "Breaking change", resource: "API contract changes", table: "Column renamed / dropped", function: "Signature / return changes" },
    bad_data: { label: "Bad data", resource: "Returns bad data", table: "Rows have bad values", function: "Returns wrong data" },
  };
  const VERDICTS = {
    propagates: ["Propagates", "bad", "Not handled here: the error keeps travelling up the chain."],
    converts: ["Converted", "warn", "Caught and turned into an explicit HTTP error for its caller."],
    contained: ["Contained", "ok", "Caught with a fallback: the failure stops here (degraded, not broken)."],
    deferred: ["Queued", "warn", "Only enqueues the work: it returns success now and the job fails later in the worker, silently."],
    background: ["After response", "warn", "Runs as a background task after the response is sent: the request succeeds and the failure is silent."],
    gate: ["Gate only", "muted", "Injected as a check (Depends) whose value is never read: it fails only if the dependency raises."],
    partial: ["Partly guarded", "warn", "Some values are checked, but missing or renamed fields still break it."],
    unknown: ["Unknown", "muted", "Could not be statically analysed."],
  };
  function simulateControl(node) {
    const wrap = element("span", "sim-control");
    const select = element("select", "control control-sm");
    select.setAttribute("aria-label", "Scenario to analyze");
    const kind = node.type === "resource" ? "resource" : node.type === "table" ? "table" : "function";
    Object.entries(SCENARIO_LABELS).forEach(([id, item]) => {
      const option = element("option", "", item[kind]);
      option.value = id;
      select.append(option);
    });
    if (activeSim && activeSim.target.id === node.id) select.value = activeSim.scenario.id;
    const run = button("Analyze impact", () => runSimulation(node.id, select.value), "btn btn-sm btn-danger");
    run.title = "Trace, from the code, what would break if this failed or changed (static: nothing is executed)";
    wrap.append(select, run);
    return wrap;
  }
  async function runSimulation(targetId, scenario = "outage") {
    await loadGraph();
    if (!graph?.byId?.has(targetId)) { toast("That item is not on this project's map."); return; }
    const panel = $("graph-panel");
    panel.replaceChildren(text("p", "loading", "Tracing impact\u2026"));
    try {
      const result = await api(`/api/repos/${enc(state.repository)}/simulate`, { target: targetId, scenario });
      activeSim = result;
      graph.simulate(result);
      renderSimulation(result);
      // Stacked (mobile) layout: the panel is below a tall map, so bring the result into view.
      if (window.matchMedia("(max-width: 900px)").matches) panel.scrollIntoView({ block: "start", behavior: "smooth" });
      syncHash();
    } catch (error) {
      panel.replaceChildren(text("p", "alert error", `Impact analysis failed: ${error.message}`));
    }
  }
  function clearSim() {
    activeSim = null;
    graph?.clearSimulation();
    renderGraphPanel(null, null);
    syncHash();
  }
  // Impact is a coarse level on purpose (the underlying weights are uncalibrated), shown next to a
  // confidence level that says how much of the picture static analysis could actually see.
  const IMPACT_TEXT = {
    high: "Many functions or user-facing paths are affected.",
    medium: "Some functions or user-facing paths are affected.",
    low: "Few functions are affected, as far as the code shows.",
    unknown: "Not enough is visible to judge the impact (see what this analysis can't see).",
  };
  function impactSummary(risk) {
    const box = element("div", `impact-box impact-${risk.level}`);
    const impact = element("div", "impact-cell");
    impact.append(text("span", "impact-label", "Impact"), text("strong", `impact-level ${risk.level}`, risk.level),
      text("span", "fineprint", IMPACT_TEXT[risk.level] || ""));
    const confidence = element("div", "impact-cell");
    confidence.append(text("span", "impact-label", "Confidence"),
      text("strong", `confidence-level ${risk.confidence.level}`, risk.confidence.level),
      text("span", "fineprint", risk.confidence.reason));
    box.append(impact, confidence);
    box.title = "Heuristic rating from static analysis of the indexed code; not a measured probability.";
    return box;
  }
  function blindSpotsView(spots) {
    const section = element("section", "sim-section blind-spots");
    section.append(text("h4", "", `What this analysis can't see (${spots.length})`));
    const list = element("ul", "blind-list");
    spots.forEach((spot) => {
      const li = element("li", `blind-${spot.severity}`);
      li.append(text("span", "blind-icon", spot.severity === "high" ? "!" : spot.severity === "warn" ? "?" : "i"), text("span", "", spot.text));
      if (spot.items.length) {
        const items = element("div", "chips blind-items");
        spot.items.forEach((item) => items.append(unitLink(item)));
        li.append(items);
      }
      list.append(li);
    });
    section.append(list);
    return section;
  }
  function verdictBadge(verdict) {
    const [label, tone, help] = VERDICTS[verdict] || [verdict, "muted", ""];
    const badge = chip(label, `verdict ${tone}`);
    badge.title = help;
    return badge;
  }
  function chainView(chain, result) {
    const list = element("ol", `sim-chain ends-${chain.ends}`);
    const root = element("li", "sim-step sim-root");
    root.append(text("span", "sim-dot"), text("strong", "", result.target.label), text("span", "fineprint", ` ${result.scenario.label.toLowerCase()}`));
    list.append(root);
    chain.steps.forEach((step) => {
      const li = element("li", `sim-step v-${step.verdict}`);
      const head = element("div", "sim-step-head");
      head.append(text("span", "sim-dot"), unitLink({ id: step.id, qualname: step.qualname, file: step.file, line: step.line }), verdictBadge(step.verdict));
      if (step.status) head.append(chip(`HTTP ${step.status}`, `chip status s${String(step.status)[0]}`));
      step.entry_points.forEach((ep) => head.append(chip(ep, "verdict info")));
      li.append(head, text("p", "sim-step-text", step.text));
      list.append(li);
    });
    const end = element("li", "sim-step sim-end");
    end.append(text("span", "sim-dot"), text("span", "", chain.ends === "user" ? "Reaches users" : chain.ends === "contained" ? "Stops here (contained)" : chain.ends === "deferred" ? "Fails later in a background job (silent to the user)" : "Reaches internal callers"));
    list.append(end);
    return list;
  }
  function renderSimulation(result) {
    const panel = $("graph-panel");
    panel.replaceChildren();
    panel.classList.add("sim-mode");
    const head = element("div", "graph-panel-head");
    const title = element("div");
    title.append(chip("Impact analysis \u00b7 static", "verdict bad"), text("h3", "", result.scenario.description));
    const actions = element("div", "head-actions");
    const again = element("span", "sim-control");
    const select = element("select", "control control-sm");
    select.setAttribute("aria-label", "Scenario");
    const kind = result.target.type === "resource" ? "resource" : result.target.type === "table" ? "table" : "function";
    Object.entries(SCENARIO_LABELS).forEach(([id, item]) => { const option = element("option", "", item[kind]); option.value = id; select.append(option); });
    select.value = result.scenario.id;
    select.addEventListener("change", () => runSimulation(result.target.id, select.value));
    again.append(select);
    actions.append(again,
      button("Copy report", async () => {
        try {
          const response = await fetch(`/api/repos/${enc(state.repository)}/simulate.md`, {
            method: "POST", headers: { "Content-Type": "application/json" }, credentials: "same-origin",
            body: JSON.stringify({ target: result.target.id, scenario: result.scenario.id }),
          });
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          copyText(await response.text(), "Impact report");
        } catch (error) { toast(`Could not build the report: ${error.message}`); }
      }),
      button("Copy link", () => copyText(slackText(currentLink(), `Impact analysis: ${result.scenario.description} (${state.repository})`), "Impact link")),
      button("Close", clearSim));
    head.append(title, actions);
    panel.append(head);

    const top = element("div", "sim-top");
    top.append(impactSummary(result.risk));
    const stats = element("div", "sim-stats");
    const STAT_TIPS = {
      direct: "Functions that use the target themselves",
      indirect: "Callers reached through the call chain",
      entry_points: "HTTP routes, jobs and CLI commands that users can hit",
      unhandled: "Places where the error is not caught",
      converted: "Places that catch it and turn it into an explicit error (for example HTTP 503)",
      contained: "Places that catch it and fall back (degraded, not broken)",
      deferred: "Queued jobs and background tasks: the request still succeeds, the failure happens later and nobody is told",
    };
    [["direct", "Direct"], ["indirect", "Cascaded"], ["entry_points", "Entry points"], ["unhandled", "Unhandled"], ["converted", "Converted"], ["contained", "Contained"], ["deferred", "Silent"]]
      .forEach(([key, label]) => {
        const cell = element("div", `stat stat-${key}`);
        cell.title = STAT_TIPS[key];
        cell.append(text("strong", "", result.counts[key]), text("span", "", label));
        stats.append(cell);
      });
    top.append(stats);
    panel.append(top);

    const impact = element("section", "sim-section");
    impact.append(text("h4", "", "What users will notice"));
    const impactList = element("ul", "pb-list");
    result.user_impact.forEach((line) => impactList.append(text("li", "", line)));
    impact.append(impactList);
    if (result.critical_paths.length) {
      const paths = element("div", "chips");
      paths.append(text("span", "fineprint", "Critical paths hit: "));
      result.critical_paths.forEach((path) => paths.append(chip(path, "verdict bad")));
      impact.append(paths);
    }
    panel.append(impact);
    if (result.blind_spots?.length) panel.append(blindSpotsView(result.blind_spots));

    const chains = element("section", "sim-section");
    chains.append(text("h4", "", `Cascading error chains (${result.chains.length})`));
    if (!result.chains.length) chains.append(text("p", "fineprint", "Nothing in the index calls into this target, so no cascade was found."));
    result.chains.slice(0, 4).forEach((chain) => chains.append(chainView(chain, result)));
    if (result.chains.length > 4) {
      const more = element("details", "sim-more");
      more.append(text("summary", "", `${result.chains.length - 4} more chains`));
      result.chains.slice(4).forEach((chain) => more.append(chainView(chain, result)));
      chains.append(more);
    }
    panel.append(chains);

    const risk = element("section", "sim-section");
    risk.append(text("h4", "", "Why this impact level"));
    risk.append(text("p", "fineprint", "Heuristic factors, not a calibrated score. Read the chains above for the evidence."));
    const factors = element("ul", "risk-factors");
    result.risk.factors.forEach((factor) => {
      const li = element("li", factor.points > 0 ? "up" : factor.points < 0 ? "down" : "note");
      li.append(text("span", "risk-points", factor.points > 0 ? "\u2191" : factor.points < 0 ? "\u2193" : "\u00b7"), text("span", "", factor.label));
      li.title = factor.points > 0 ? "Raises the impact level" : factor.points < 0 ? "Lowers the impact level" : "Note";
      factors.append(li);
    });
    risk.append(factors);
    panel.append(risk);

    const detail = element("details", "sim-section sim-affected");
    detail.append(text("summary", "", `Every affected function (${result.affected.length}) with its errors and behavior`));
    result.affected.forEach((item) => {
      const card = element("div", `sim-card v-${item.outcome.verdict}`);
      const cardHead = element("div", "sim-step-head");
      cardHead.append(text("span", "hop", `hop ${item.depth}`), unitLink(item), verdictBadge(item.outcome.verdict));
      if (item.language !== "python") cardHead.append(chip(cba.languageLabel(item.language), `lang-badge lang-${item.language}`));
      item.entry_points.forEach((ep) => cardHead.append(chip(ep, "verdict info")));
      const SOURCE_LABELS = { graph: "static analysis", annotation: "Connections annotation", architecture_text: "Connections annotation", raw_code: "raw code", "call graph": "call graph" };
      const found = [...new Set((item.reference?.sources || []).map((source) => SOURCE_LABELS[source] || source))];
      card.append(cardHead, text("p", "fineprint", `${item.file}:${item.line} \u00b7 via ${item.via}${found.length ? ` \u00b7 found by ${found.join(", ")}` : ""}${item.reference?.lines?.length ? ` (line ${item.reference.lines.slice(0, 3).join(", ")})` : ""}`));
      card.append(text("p", "sim-step-text", item.outcome.text));
      if (item.errors.length) {
        const block = element("div", "sim-annot errors");
        block.append(text("span", "sim-annot-label", "What can go wrong"));
        item.errors.forEach((sentence) => block.append(text("p", "", sentence)));
        card.append(block);
      }
      if (item.behavior.length) {
        const block = element("div", "sim-annot behavior");
        block.append(text("span", "sim-annot-label", "What it does"));
        item.behavior.forEach((sentence) => block.append(text("p", "", sentence)));
        card.append(block);
      }
      if (item.safeguards.length) {
        const guards = element("div", "chips");
        item.safeguards.forEach((guard) => guards.append(chip(guard, "verdict ok")));
        card.append(guards);
      }
      detail.append(card);
    });
    panel.append(detail);

    if (result.recommendations.length) {
      const recs = element("section", "sim-section");
      recs.append(text("h4", "", "Recommended hardening"));
      const list = element("ul", "pb-list");
      result.recommendations.forEach((rec) => {
        const li = element("li");
        if (rec.id) li.append(unitLink({ id: rec.id, qualname: rec.qualname, file: rec.file, line: rec.line }), text("span", "fineprint", ` ${rec.file}:${rec.line}`));
        li.append(text("div", "pb-note", rec.text));
        list.append(li);
      });
      recs.append(list);
      panel.append(recs);
    }
    if (result.references.length) {
      const refs = element("section", "sim-section");
      refs.append(text("h4", "", "Docs & config that mention it (update these too)"));
      const list = element("ul", "pb-list");
      result.references.forEach((ref) => { const li = element("li"); li.append(unitLink(ref), text("span", "fineprint", ` ${ref.file}:${ref.line}`)); list.append(li); });
      refs.append(list);
      panel.append(refs);
    }
    panel.append(text("p", "fineprint", result.method));
    panel.scrollTop = 0;
  }
  cba.runSimulation = runSimulation;

  // ---------- playbooks ----------
  async function renderPlaybooks() {
    const repo = state.repository;
    const list = $("playbook-list");
    if (!repo) { list.replaceChildren(text("p", "empty", "Add code to generate playbooks.")); return; }
    $("playbooks-download").href = `/api/repos/${enc(repo)}/playbooks.md`;
    $("playbooks-download").setAttribute("download", `${repo}-playbooks.md`);
    let data;
    try { data = await cached(cache.playbooks, repo, () => api(`/api/repos/${enc(repo)}/playbooks`)); }
    catch (error) { list.replaceChildren(text("p", "empty", `Could not generate playbooks: ${error.message}`)); return; }
    if (repo !== state.repository) return;
    const books = data.playbooks.filter((book) => playbookFilter === "all" || book.kind === playbookFilter);
    $("playbook-count").textContent = data.playbooks.length;
    list.replaceChildren();
    if (!books.length) { list.append(text("p", "empty", "No playbooks of this type: the code shows no such dependencies or error signals.")); return; }
    books.forEach((book) => list.append(playbookCard(book)));
    if (openPlaybook) {
      const card = list.querySelector(`[data-playbook="${CSS.escape(openPlaybook)}"]`);
      if (card) { card.open = true; card.scrollIntoView({ block: "start" }); }
    }
  }
  // Turns `backticked` fragments in generated playbook text into <code> nodes (text nodes only, never HTML).
  function richText(tag, cls, value) {
    const node = element(tag, cls);
    String(value ?? "").split(/(`[^`]+`)/).forEach((part) => {
      if (/^`[^`]+`$/.test(part)) node.append(text("code", "", part.slice(1, -1)));
      else if (part) node.append(document.createTextNode(part));
    });
    return node;
  }
  function refList(items, extra) {
    const list = element("ul", "pb-list");
    items.forEach((item) => {
      const li = element("li");
      li.append(unitLink(item), text("span", "fineprint", `${item.file}:${item.line}`));
      if (extra) extra(li, item);
      list.append(li);
    });
    return list;
  }
  function playbookCard(book) {
    const card = element("details", `playbook sev-${book.severity}`);
    card.dataset.playbook = book.id;
    const summary = element("summary");
    summary.append(text("span", `sev-badge ${book.severity}`, book.severity), text("strong", "", book.title), richText("span", "fineprint", book.summary));
    card.append(summary);
    card.addEventListener("toggle", () => { if (card.open) { openPlaybook = book.id; syncHash(); } else if (openPlaybook === book.id) { openPlaybook = null; syncHash(); } });
    const body = element("div", "playbook-body");
    const actions = element("div", "head-actions");
    actions.append(
      button("Copy as Markdown", () => copyText(book.markdown, "Playbook")),
      button("Copy link", () => { openPlaybook = book.id; copyText(slackText(currentLink(), `${book.title} playbook (${state.repository})`), "Playbook link"); }),
    );
    if (book.kind === "incident") {
      actions.append(button("Show on map", () => cba.switchView("graph").then(() => focusWhenReady(`res:${book.resource}`))),
        button("Analyze impact", () => cba.switchView("graph").then(() => runSimulation(`res:${book.resource}`, "outage")), "btn btn-sm btn-danger"));
    }
    body.append(richText("p", "fineprint", book.severity_reason), actions);
    const section = (title, content) => { if (!content) return; body.append(text("h4", "", title), content); };
    const bullets = (items, ordered = false) => {
      if (!items?.length) return null;
      const list = element(ordered ? "ol" : "ul", "pb-list");
      items.forEach((item) => list.append(richText("li", "", item)));
      return list;
    };
    if (book.kind === "incident") {
      if (book.entry_points.length) section("Entry points affected", refList(book.entry_points, (li, item) => { const route = chip(item.label); route.classList.add("route"); li.prepend(route); }));
      section("How you'll notice", bullets(book.detection));
      if (book.behavior.length) section("What the code does when it fails", refList(book.behavior, (li, item) => li.append(richText("div", "pb-note", item.text))));
      section("Existing safeguards", bullets(book.safeguards));
      section("Immediate actions", bullets(book.actions, true));
      if (book.hardening.length) section("Follow-up hardening", refList(book.hardening, (li, item) => li.append(richText("div", "pb-note", item.text))));
      section(`Directly affected (${book.affected.length})`, refList(book.affected));
      if (book.indirect.length) section(`Reached through calls (${book.indirect.length})`, refList(book.indirect));
      if (book.ai_notes.length) section("From the stored “What can go wrong” annotations (AI-written)", refList(book.ai_notes, (li, item) => li.append(richText("div", "pb-note ai", item.text))));
    } else {
      section("Where and when it is raised", refList(book.occurrences, (li, item) => {
        li.append(richText("div", "pb-note", item.text));
        if (item.when) { const when = element("div", "pb-when"); when.append(text("span", "fineprint", "when "), text("code", "", item.when)); li.append(when); }
      }));
      section("First checks", bullets(book.actions, true));
      if (book.indirect.length) section(`Callers that can surface it (${book.indirect.length})`, refList(book.indirect));
    }
    card.append(body);
    return card;
  }

  // ---------- X-ray ----------
  async function loadXray(id) {
    return cached(cache.xray, id, () => api(`/api/code-units/${id}/xray`));
  }
  function renderAsync(body, item, render) {
    const data = cache.xray.get(item.id);
    if (data) { render(body, item, data); return; }
    body.append(text("p", "inspector-empty", "Analysing this function…"));
    loadXray(item.id).then(() => {
      if (state.selection?.item?.id === item.id && ["xray", "compare"].includes(state.tab)) cba.renderInspector();
    }).catch((error) => {
      body.replaceChildren(text("p", "inspector-empty", error.message));
    });
  }
  function annotatedCode(item, data, codeBlock) {
    const pre = codeBlock(item);
    pre.classList.add("xray-code");
    const marks = data.xray.marks;
    pre.querySelectorAll(".code-line").forEach((row, index) => {
      const line = item.start_line + index;
      const list = marks[String(line)];
      if (!list) return;
      const kinds = [...new Set(list.map((mark) => mark.kind))];
      row.classList.add("marked", ...kinds.map((kind) => `mk-${kind}`));
      const gutter = element("span", "xray-marks");
      kinds.slice(0, 3).forEach((kind) => gutter.append(text("span", `xmark mk-${kind}`, MARK_LABEL[kind] || kind)));
      row.append(gutter);
      row.title = list.map((mark) => `${MARK_LABEL[mark.kind] || mark.kind}: ${mark.label}`).join("\n");
    });
    return pre;
  }
  function renderXray(body, item, { codeBlock }) {
    renderAsync(body, item, (target, unit, data) => {
      const x = data.xray;
      const wrap = element("div", "xray");
      const top = element("div", "xray-top");
      const sig = element("div", "xray-sig");
      sig.append(text("code", "", x.signature));
      if (x.docstring) sig.append(text("p", "fineprint", x.docstring));
      const facts = element("div", "chips");
      facts.append(chip(`complexity ${x.complexity}`, x.complexity >= 10 ? "verdict warn" : ""));
      if (x.is_async) facts.append(chip("async"));
      x.entry_points.forEach((entry) => facts.append(chip(entry.label, "verdict info")));
      x.decorators.forEach((dec) => facts.append(chip(dec.text)));
      sig.append(facts);
      top.append(sig);
      wrap.append(top);

      // Grounding: does the stored AI annotation agree with the code?
      const grounding = data.grounding;
      const ground = element("section", "xray-section");
      ground.append(text("h3", "", "AI annotation vs. code"));
      const table = element("table", "xray-table");
      const head = element("tr");
      ["Item", "Verdict", "Evidence"].forEach((label) => head.append(text("th", "", label)));
      table.append(head);
      const addRow = (label, verdict, evidence, onClick) => {
        const row = element("tr");
        const cell = element("td");
        if (onClick) cell.append(button(label, onClick, "unit-link")); else cell.textContent = label;
        const verdictCell = element("td");
        verdictCell.append(verdictChip(verdict));
        row.append(cell, verdictCell, text("td", "fineprint", evidence));
        table.append(row);
      };
      grounding.dependencies.forEach((dep) => addRow(dep.label, dep.verdict, dep.lines.length ? `lines ${dep.lines.join(", ")} · ${dep.evidence.join(", ")}` : dep.note,
        () => cba.switchView("graph").then(() => focusWhenReady(`res:${dep.resource}`))));
      grounding.tables.forEach((t) => addRow(`table ${t.table}`, t.verdict, t.lines.length ? `${t.ops.join("/")} · lines ${t.lines.join(", ")}` : "",
        () => cba.switchView("graph").then(() => focusWhenReady(`table:${t.table}`))));
      grounding.errors.statuses.forEach((s) => addRow(`HTTP ${s.value}`, s.verdict, ""));
      grounding.errors.exceptions.forEach((e) => addRow(e.value, e.verdict, ""));
      if (table.children.length > 1) ground.append(table);
      else ground.append(text("p", "fineprint", "No external dependencies, tables or error codes in this function."));
      wrap.append(ground);

      const grid = element("div", "xray-grid");
      const block = (title, rows, render, empty) => {
        const sec = element("section", "xray-section");
        sec.append(text("h3", "", `${title}${rows.length ? ` (${rows.length})` : ""}`));
        if (!rows.length) { sec.append(text("p", "fineprint", empty)); grid.append(sec); return; }
        const list = element("ul", "xray-list");
        rows.forEach((row) => { const li = element("li"); render(li, row); list.append(li); });
        sec.append(list);
        grid.append(sec);
      };
      const lineTag = (line) => { const tag = button(`L${line}`, () => jumpToLine(line), "line-tag"); tag.title = `Show line ${line}`; return tag; };
      block("External I/O", x.calls.filter((c) => c.resources.length), (li, c) => {
        li.append(lineTag(c.line), text("code", "", `${c.name}()`), document.createTextNode(" "));
        c.resources.forEach((r) => li.append(chip(r)));
        li.append(c.guarded_by.length ? chip(`handled L${c.guarded_by.join(",")}`, "verdict ok") : chip("no handler", "verdict warn"));
        if (c.has_timeout) li.append(chip("timeout", "verdict ok"));
      }, "No database, cache, HTTP or other external calls found.");
      block("SQL", x.sql, (li, s) => { li.append(lineTag(s.line), chip(s.operation), text("span", "", s.tables.join(", ") || "(no table)")); li.title = s.statement; }, "No SQL statements.");
      block("Raises", x.raises, (li, r) => {
        li.append(lineTag(r.line), text("code", "", r.status ? `HTTP ${r.status}` : r.text.split("(")[0]));
        if (r.detail) li.append(text("span", "", ` ${r.detail}`));
        if (r.when) li.append(text("div", "fineprint", `when ${r.when}`));
      }, "Raises nothing explicitly.");
      block("Handles", x.handlers, (li, h) => { li.append(lineTag(h.line), text("code", "", h.catches.join(", ")), text("span", "", ` → ${h.detail}`)); if (h.broad) li.append(chip("broad", "verdict warn")); }, "No exception handlers.");
      block("Guards", x.guards, (li, g) => li.append(lineTag(g.line), text("code", "", g.text)), "No conditional branches.");
      block("Timeouts & retries", [...x.timeouts.map((t) => ({ line: t.line, text: `timeout=${t.value} on ${t.call}()` })), ...x.retries], (li, t) => li.append(lineTag(t.line), text("span", "", t.text)), "No explicit timeouts or retries.");
      wrap.append(grid);
      const links = element("section", "xray-section");
      links.append(text("h3", "", "Call graph"));
      const row = element("div", "xray-calls");
      const side = (title, refs) => { const col = element("div"); col.append(text("h4", "", `${title} (${refs.length})`)); if (!refs.length) col.append(text("p", "fineprint", "None resolved")); refs.forEach((ref) => { col.append(unitLink(ref)); }); return col; };
      row.append(side("Called by", data.callers), side("Calls", data.callees));
      links.append(row);
      links.append(button("Show on map", () => cba.switchView("graph").then(() => focusWhenReady(item.id)), "btn btn-sm"),
        button("Analyze impact", () => cba.switchView("graph").then(() => runSimulation(item.id, "outage")), "btn btn-sm btn-danger"));
      wrap.append(links);
      const codeSection = element("section", "xray-section");
      codeSection.append(text("h3", "", "Annotated source"));
      const legend = element("div", "chips xray-legend");
      Object.entries(MARK_LABEL).forEach(([kind, label]) => legend.append(text("span", `xmark mk-${kind}`, label)));
      codeSection.append(legend, annotatedCode(item, data, codeBlock));
      wrap.append(codeSection);
      wrap.append(text("p", "fineprint", data.method));
      target.append(wrap);
    });
  }
  function jumpToLine(line) {
    const pre = document.querySelector("#inspector-body .xray-code");
    if (!pre) return;
    const first = Number(state.selection?.item?.start_line || 1);
    const row = pre.querySelectorAll(".code-line")[line - first];
    if (!row) return;
    pre.querySelectorAll(".code-line.highlight").forEach((other) => other.classList.remove("highlight"));
    row.classList.add("highlight");
    row.scrollIntoView({ block: "center" });
  }

  // ---------- perspective compare ----------
  function highlightTerms(textValue, diff) {
    const unique = new Set(diff.unique); const shared = new Set(diff.shared_all);
    const out = element("p", "compare-text");
    const parts = textValue.split(/([A-Za-z_][\w.]*\w|\d{3})/);
    parts.forEach((part) => {
      let term = part.toLowerCase().replace(/\.$/, "");
      if (term.endsWith("s") && term.length > 4 && !term.endsWith("ss")) term = term.slice(0, -1);
      if (unique.has(term)) out.append(text("mark", "term-unique", part));
      else if (shared.has(term)) out.append(text("mark", "term-shared", part));
      else out.append(document.createTextNode(part));
    });
    return out;
  }
  function renderCompare(body, item) {
    renderAsync(body, item, (target, unit, data) => {
      const view = element("div", "compare");
      const intro = element("div", "compare-head");
      intro.append(text("p", "fineprint", "The three stored annotations side by side. Highlighted words appear only in that view; underlined words appear in all three."));
      const overlap = element("div", "chips");
      Object.entries(data.perspectives.term_overlap).forEach(([pair, value]) => {
        const [a, b] = pair.split(":");
        overlap.append(chip(`${cba.lenses[a].split(" ").slice(-1)[0]} ↔ ${cba.lenses[b].split(" ").slice(-1)[0]}: ${Math.round(value * 100)}% shared terms`));
      });
      intro.append(overlap);
      view.append(intro);
      const columns = element("div", "compare-cols");
      LENSES.forEach((lens) => {
        const col = element("section", `compare-col lens-${lens}`);
        if (state.selection?.searched === lens) col.classList.add("searched");
        const head = element("h3");
        head.append(element("span", `lens-dot ${lens}`), document.createTextNode(cba.lenses[lens]));
        if (state.selection?.searched === lens) head.append(chip("searched", "verdict info"));
        col.append(head);
        const diff = data.perspectives.lenses[lens];
        col.append(highlightTerms(data.perspectives.texts[lens], diff));
        if (diff.unique.length) {
          const only = element("div", "chips");
          only.append(text("span", "fineprint", "Only here: "));
          diff.unique.slice(0, 10).forEach((term) => only.append(chip(term, "term")));
          col.append(only);
        }
        columns.append(col);
      });
      view.append(columns);
      const facts = element("section", "compare-facts");
      facts.append(text("h3", "", "What the code itself shows"));
      const x = data.xray;
      const factRow = (label, values) => { const row = element("div", "summary-row"); row.append(text("span", "summary-label", label)); const chips = element("div", "chips"); (values.length ? values : ["none"]).forEach((value) => chips.append(chip(value))); row.append(chips); facts.append(row); };
      factRow("Connects to", data.grounding.dependencies.filter((d) => d.lines.length).map((d) => d.label));
      factRow("Tables", data.grounding.tables.filter((t) => t.lines.length).map((t) => `${t.table} (${t.ops.join("/")})`));
      factRow("Raises", [...new Set(x.raises.map((r) => (r.status ? `HTTP ${r.status}` : r.text.split("(")[0])))]);
      factRow("Handles", [...new Set(x.handlers.flatMap((h) => h.catches))]);
      const mismatches = [...data.grounding.dependencies, ...data.grounding.tables].filter((d) => ["annotation_only", "contradiction"].includes(d.verdict));
      if (mismatches.length) facts.append(text("p", "alert warning", `Check: ${mismatches.map((d) => `${d.label || d.table} (${VERDICT[d.verdict][0]})`).join(", ")}. See the X-ray tab for evidence.`));
      view.append(facts);
      target.append(view);
    });
  }
  hooks.renderTab.xray = renderXray;
  hooks.renderTab.compare = renderCompare;

  // ---------- GitHub import ----------
  const gh = { preview: null };
  function githubPayload(dryRun) {
    const payload = { url: $("github-url").value.trim(), include_tests: $("github-tests").checked, dry_run: dryRun };
    const name = $("github-name").value.trim();
    if (name) payload.name = name;
    if (!dryRun && gh.preview?.source?.commit) payload.commit = gh.preview.source.commit;
    return payload;
  }
  function resetGithubPreview() { gh.preview = null; hidden($("github-preview")); $("ingest-button").textContent = "Check repository"; }
  function showPreview(preview) {
    const box = $("github-preview");
    box.replaceChildren();
    const r = preview.report;
    const line = element("p");
    line.append(text("strong", "", `${preview.source.owner}/${preview.source.repo}`), text("span", "", ` @ ${preview.source.commit ? preview.source.commit.slice(0, 7) : preview.source.ref}${preview.source.subpath ? ` / ${preview.source.subpath}` : ""}`));
    box.append(line);
    box.append(text("p", "", `${plural(r.python_files, "file")}, ${plural(r.functions, "function/section", "s")} (${(r.bytes / 1024).toFixed(0)} KB)${cba.languageMix(r.languages)}.${r.skipped_tests ? ` ${r.skipped_tests} test/doc files skipped.` : ""}${r.skipped_unparsable_count ? ` ${r.skipped_unparsable_count} files skipped (could not be parsed).` : ""}${r.skipped_sensitive?.length ? ` ${r.skipped_sensitive.length} skipped as possible secrets or large data.` : ""}`));
    const minutes = preview.estimated_seconds / 60;
    box.append(text("p", "fineprint", `${preview.provider === "offline" ? "Demo mode: summaries are generated locally" : `Estimated annotation time with ${cba.providerName(preview.provider)}: ${minutes < 1 ? "under a minute" : `about ${Math.ceil(minutes)} min`}`}${preview.already_indexed ? ". Already indexed: unchanged functions are skipped." : "."}`));
    if (preview.provider !== "offline" && r.functions > 300) box.append(text("p", "alert warning", "That is a large import for a free-tier quota. Consider pasting a /tree/<branch>/<folder> URL to import part of it."));
    hidden(box, false);
    $("ingest-button").textContent = `Import ${plural(r.functions, "function")}`;
  }
  async function submitGithub() {
    if (!$("github-url").value.trim()) { cba.alertText("ingest-error", "Paste a public GitHub repository URL."); return; }
    const dryRun = !gh.preview;
    if (!dryRun && !cba.confirmProviderUse()) return;
    state.ingesting = true;
    ["ingest-button", "tab-local", "tab-upload", "tab-github", "close-ingest", "github-url"].forEach((id) => { $(id).disabled = true; });
    hidden($("ingest-progress"), false);
    hidden($("ingest-success")); hidden($("ingest-summary"));
    cba.alertText("ingest-error");
    const stop = cba.elapsedLabel("ingest-progress-text", dryRun ? "Downloading and scanning the repository…" : "Annotating functions…",
      dryRun ? "large repositories take a little longer" : "this takes a few seconds per function with an AI service", dryRun ? 10 : 20);
    try {
      const result = await api("/api/ingest-github", githubPayload(dryRun));
      if (dryRun) { gh.preview = result; showPreview(result); return; }
      $("ingest-success").textContent = `Done! "${result.repository_name}" is ready: ${result.units_discovered} functions (${result.created} new, ${result.updated} updated, ${result.skipped} unchanged).`;
      hidden($("ingest-success"), false);
      resetGithubPreview();
      $("ingest-button").textContent = "Check repository";
      await cba.loadWorkspace(result.repository_name);
      hooks.onIngested.forEach((fn) => fn(result));
      toast("Repository imported. Ask it a question.");
    } catch (error) {
      cba.alertText("ingest-error", error.message);
      if (dryRun) resetGithubPreview();
    } finally {
      state.ingesting = false;
      stop();
      ["ingest-button", "tab-local", "tab-upload", "tab-github", "close-ingest", "github-url"].forEach((id) => { $(id).disabled = false; });
      hidden($("ingest-progress"));
    }
  }
  hooks.ingestModes.github = { submit: submitGithub, buttonLabel: () => (gh.preview ? `Import ${plural(gh.preview.report.functions, "function")}` : "Check repository") };
  $("tab-github").addEventListener("click", () => { cba.setIngestMode("github"); $("github-url").focus(); });

  // One-click entry points: title-bar button, quick forms, dropping or pasting a GitHub link anywhere.
  const GITHUB_URL = /^\s*<?\s*((https?:\/\/)?(www\.)?github\.com\/[^\s>]+|git@github\.com:[^\s>]+)/i;
  function openGithubImport(url = "", { preview = false } = {}) {
    if (state.ingesting) { cba.openIngest(); return; }
    cba.openIngest();
    cba.setIngestMode("github");
    if (url) { $("github-url").value = url.trim().replace(/^<|>$/g, ""); resetGithubPreview(); }
    $("github-url").focus();
    if (preview && $("github-url").value.trim()) submitGithub();
  }
  cba.openGithubImport = openGithubImport;
  $("open-github").addEventListener("click", () => openGithubImport());
  document.querySelectorAll("[data-quick-github]").forEach((form) => form.addEventListener("submit", (event) => {
    event.preventDefault();
    const input = form.querySelector("input");
    const url = input.value.trim();
    if (!url) { input.focus(); return; }
    input.value = "";
    openGithubImport(url, { preview: true });
  }));
  $("github-url").addEventListener("keydown", (event) => {
    if (event.key === "Enter") { event.preventDefault(); $("ingest-form").requestSubmit(); }
  });
  // Pasting a GitHub URL straight into the URL box previews it immediately.
  $("github-url").addEventListener("paste", () => setTimeout(() => {
    if (!state.ingesting && GITHUB_URL.test($("github-url").value)) submitGithub();
  }, 0));
  document.addEventListener("paste", (event) => {
    if (event.target.closest?.("input, textarea, [contenteditable]") || $("ingest-dialog").open) return;
    const text = event.clipboardData?.getData("text") || "";
    if (GITHUB_URL.test(text) && text.trim().split(/\s+/).length === 1) { event.preventDefault(); openGithubImport(text, { preview: true }); }
  });
  window.addEventListener("drop", (event) => {
    if ($("ingest-dialog").open && state.ingestMode !== "github") return;
    const text = event.dataTransfer?.getData("text/uri-list") || event.dataTransfer?.getData("text/plain") || "";
    if (GITHUB_URL.test(text)) { event.preventDefault(); openGithubImport(text.split(/\r?\n/)[0], { preview: true }); }
  });
  $("tab-local").addEventListener("click", () => cba.setIngestMode("local"));
  $("tab-upload").addEventListener("click", () => cba.setIngestMode("upload"));
  ["github-url", "github-name", "github-tests"].forEach((id) => $(id).addEventListener("input", resetGithubPreview));
  $("github-tests").addEventListener("change", resetGithubPreview);
  document.querySelectorAll("[data-github-example]").forEach((item) => item.addEventListener("click", () => { $("github-url").value = item.dataset.githubExample; resetGithubPreview(); $("github-url").focus(); }));
  // Pasting a GitHub URL anywhere in the dialog's local-path field switches to the GitHub tab.
  $("folder-path").addEventListener("paste", (event) => {
    const value = event.clipboardData?.getData("text") || "";
    if (/^\s*(https?:\/\/)?(www\.)?github\.com\//i.test(value)) {
      event.preventDefault();
      cba.setIngestMode("github");
      $("github-url").value = value.trim();
      resetGithubPreview();
      $("github-url").focus();
    }
  });

  // ---------- wiring ----------
  hooks.onIngested.push((result) => {
    invalidate(result.repository_name);
    if (result.code_summary) {
      cache.summary.set(result.repository_name, result.code_summary);
      renderSummary($("ingest-summary"), result.code_summary, { compact: true });
    }
    if (state.view === "library") loadSummary();
  });
  hooks.onRepository.push(() => {
    openPlaybook = null;
    lastSearch = null;
    if (graph) graph.clear({ silent: true });
    graphRepo = graphRepo === state.repository ? graphRepo : null;
    if (state.view === "library") loadSummary();
    if (state.view === "graph") loadGraph();
    if (state.view === "playbooks") renderPlaybooks();
    syncHash();
  });
  hooks.onView.push((view) => {
    if (view === "library") loadSummary();
    if (view === "graph") loadGraph().then(() => { if (graph && !graph.focused) graph.fit(); });
    if (view === "playbooks") renderPlaybooks();
    syncHash();
  });
  hooks.onSelection.push(() => syncHash());
  hooks.onSearch.push((payload) => { lastSearch = payload; syncHash(); });
  hooks.onReady = () => restoreFromHash();
  window.addEventListener("hashchange", () => { if (!restoring && location.hash !== currentLink().slice(currentLink().indexOf("#"))) restoreFromHash(); });

  $("share-view").addEventListener("click", () => copyText(currentLink(), "Link"));
  $("share-search").addEventListener("click", () => copyText(slackText(searchLink(), `“${lastSearch?.question || $("question").value.trim()}” in ${state.repository}`), "Search link"));
  $("share-function").addEventListener("click", () => {
    const item = state.selection?.item;
    if (item) copyText(slackText(functionLink(), `\`${item.qualname}\` (${item.file_path}:${item.start_line})`), "Function link");
  });
  // Enter and picking a suggestion both commit; blur re-fires "change", so ignore repeats.
  let lastGraphQuery = "";
  function searchGraph() {
    const query = $("graph-search").value.trim();
    if (!query || query === lastGraphQuery || !graph) return;
    lastGraphQuery = query;
    const node = findNode(query);
    if (node) graph.focus(node.id, { center: true }); else toast("No matching node on the map.");
  }
  $("graph-search").addEventListener("change", searchGraph);
  $("graph-search").addEventListener("input", () => { lastGraphQuery = ""; });
  $("graph-search").addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); lastGraphQuery = ""; searchGraph(); } });
  $("graph-calls").addEventListener("change", (event) => graph?.setFilters({ calls: event.target.checked }));
  $("graph-tables").addEventListener("change", (event) => graph?.setFilters({ tables: event.target.checked }));
  $("graph-annotation").addEventListener("change", (event) => graph?.setFilters({ annotation: event.target.checked }));
  $("graph-zoom-in").addEventListener("click", () => graph?.zoomBy(1.3));
  $("graph-zoom-out").addEventListener("click", () => graph?.zoomBy(1 / 1.3));
  $("graph-fit").addEventListener("click", () => graph?.fit());
  $("graph-expand").addEventListener("click", () => {
    const wide = cba.prefs.split < 60;
    cba.setPref("split", wide ? 68 : 46);
    $("graph-expand").textContent = wide ? "Shrink" : "Expand";
    setTimeout(() => graph?.fit(), 50);
  });
  $("graph-canvas").addEventListener("keydown", (event) => {
    if (event.key === "Escape") graph?.clear();
    else if (event.key === "+" || event.key === "=") graph?.zoomBy(1.2);
    else if (event.key === "-") graph?.zoomBy(1 / 1.2);
  });
  document.querySelectorAll("[data-pb-filter]").forEach((item) => item.addEventListener("click", () => {
    playbookFilter = item.dataset.pbFilter;
    document.querySelectorAll("[data-pb-filter]").forEach((other) => other.setAttribute("aria-pressed", String(other === item)));
    renderPlaybooks();
  }));
}());
