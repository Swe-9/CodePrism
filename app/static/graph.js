"use strict";

// Interactive dependency/architecture graph: deterministic force layout + SVG, no libraries.
// All labels are set with textContent; nothing from the repository is inserted as HTML.
(function () {
  const SVG = "http://www.w3.org/2000/svg";
  const svgEl = (tag, attrs = {}, cls = "") => {
    const node = document.createElementNS(SVG, tag);
    if (cls) node.setAttribute("class", cls);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
    return node;
  };
  const SPRING = { uses: 170, sql: 120, calls: 70, stored_in: 90 };
  const WEIGHT = { resource: 4, table: 2.2, function: 1 };

  // Small deterministic PRNG so the same snapshot always gets the same picture.
  function rng(seed) {
    let value = seed >>> 0 || 1;
    return () => { value = (value * 1664525 + 1013904223) >>> 0; return value / 4294967296; };
  }
  function hashString(text) {
    let hash = 2166136261;
    for (let index = 0; index < text.length; index += 1) { hash ^= text.charCodeAt(index); hash = Math.imul(hash, 16777619); }
    return hash >>> 0;
  }
  function moduleHue(index, total) { return Math.round((index * 360 / Math.max(1, total) + 205) % 360); }

  class CodeGraph {
    constructor(container, { onFocus } = {}) {
      this.container = container;
      this.onFocus = onFocus || (() => {});
      this.view = { k: 1, tx: 0, ty: 0 };
      this.filters = { calls: true, tables: true, annotation: true };
      this.focused = null;
      this.svg = svgEl("svg", { role: "img", "aria-label": "Dependency and architecture graph" }, "graph-svg");
      const defs = svgEl("defs");
      const marker = svgEl("marker", { id: "graph-arrow", viewBox: "0 0 10 10", refX: 10, refY: 5, markerWidth: 7, markerHeight: 7, orient: "auto-start-reverse" });
      marker.append(svgEl("path", { d: "M0,0 L10,5 L0,10 z" }, "graph-arrow"));
      defs.append(marker);
      this.viewport = svgEl("g", {}, "graph-viewport");
      this.edgeLayer = svgEl("g", {}, "graph-edges");
      this.nodeLayer = svgEl("g", {}, "graph-nodes");
      this.viewport.append(this.edgeLayer, this.nodeLayer);
      this.svg.append(defs, this.viewport);
      container.replaceChildren(this.svg);
      this.bindPointer();
      this.resizeObserver = new ResizeObserver(() => this.resize());
      this.resizeObserver.observe(container);
    }

    setData(graph) {
      this.clearSimulation();
      this.graph = graph;
      this.nodes = graph.nodes.map((node) => ({ ...node }));
      this.byId = new Map(this.nodes.map((node) => [node.id, node]));
      this.edges = graph.edges.filter((edge) => this.byId.has(edge.source) && this.byId.has(edge.target));
      this.out = new Map(); this.in = new Map();
      for (const edge of this.edges) {
        if (!this.out.has(edge.source)) this.out.set(edge.source, []);
        if (!this.in.has(edge.target)) this.in.set(edge.target, []);
        this.out.get(edge.source).push(edge);
        this.in.get(edge.target).push(edge);
      }
      const modules = [...new Set(this.nodes.filter((node) => node.type === "function").map((node) => node.module))].sort();
      this.moduleIndex = new Map(modules.map((module, index) => [module, index]));
      this.moduleCount = modules.length;
      this.layout();
      this.render();
      this.focused = null;
      this.fitted = false;
      // A focus applied before the next frame (e.g. from a share link) keeps its framing.
      requestAnimationFrame(() => { if (!this.focused) this.fit(); });
    }

    // ---------- layout ----------
    layout() {
      const random = rng(hashString(this.nodes.map((node) => node.id).join("|")));
      const modules = this.moduleCount || 1;
      const ringFunctions = 300 + 22 * Math.sqrt(this.nodes.length);
      const hubs = this.nodes.filter((node) => node.type !== "function");
      hubs.forEach((node, index) => {
        const angle = (index / Math.max(1, hubs.length)) * Math.PI * 2;
        const radius = node.type === "resource" ? 120 : 200;
        node.x = Math.cos(angle) * radius; node.y = Math.sin(angle) * radius;
      });
      for (const node of this.nodes) {
        if (node.type !== "function") continue;
        const angle = (this.moduleIndex.get(node.module) / modules) * Math.PI * 2;
        node.x = Math.cos(angle) * ringFunctions + (random() - 0.5) * 80;
        node.y = Math.sin(angle) * ringFunctions + (random() - 0.5) * 80;
      }
      for (const node of this.nodes) { node.vx = 0; node.vy = 0; }
      const nodes = this.nodes;
      const iterations = 360;
      for (let step = 0; step < iterations; step += 1) {
        const cooling = 1 - step / iterations;
        const centroids = new Map();
        for (const node of nodes) {
          if (node.type !== "function") continue;
          const entry = centroids.get(node.module) || { x: 0, y: 0, n: 0 };
          entry.x += node.x; entry.y += node.y; entry.n += 1;
          centroids.set(node.module, entry);
        }
        for (let i = 0; i < nodes.length; i += 1) {
          const a = nodes[i];
          for (let j = i + 1; j < nodes.length; j += 1) {
            const b = nodes[j];
            let dx = a.x - b.x; let dy = a.y - b.y;
            let d2 = dx * dx + dy * dy;
            if (d2 < 0.01) { dx = random() - 0.5; dy = random() - 0.5; d2 = 0.25; }
            if (d2 > 640000) continue;
            const force = (2600 * WEIGHT[a.type] * WEIGHT[b.type]) / d2;
            const d = Math.sqrt(d2);
            const fx = (dx / d) * force; const fy = (dy / d) * force;
            a.vx += fx / WEIGHT[a.type]; a.vy += fy / WEIGHT[a.type];
            b.vx -= fx / WEIGHT[b.type]; b.vy -= fy / WEIGHT[b.type];
          }
        }
        for (const edge of this.edges) {
          const a = this.byId.get(edge.source); const b = this.byId.get(edge.target);
          const dx = b.x - a.x; const dy = b.y - a.y;
          const d = Math.sqrt(dx * dx + dy * dy) || 1;
          const strength = edge.kind === "calls" ? 0.03 : 0.018;
          const force = (d - (SPRING[edge.kind] || 120)) * strength;
          const fx = (dx / d) * force; const fy = (dy / d) * force;
          a.vx += fx / WEIGHT[a.type]; a.vy += fy / WEIGHT[a.type];
          b.vx -= fx / WEIGHT[b.type]; b.vy -= fy / WEIGHT[b.type];
        }
        for (const node of nodes) {
          if (node.type === "function") {
            const c = centroids.get(node.module);
            if (c && c.n > 1) { node.vx += (c.x / c.n - node.x) * 0.035; node.vy += (c.y / c.n - node.y) * 0.035; }
          }
          node.vx -= node.x * 0.004; node.vy -= node.y * 0.004;
          const speed = Math.hypot(node.vx, node.vy);
          const limit = 40 * cooling + 1;
          if (speed > limit) { node.vx *= limit / speed; node.vy *= limit / speed; }
          node.x += node.vx; node.y += node.vy;
          node.vx *= 0.82; node.vy *= 0.82;
        }
      }
    }

    // ---------- rendering ----------
    radius(node) {
      if (node.type === "resource") return 16 + Math.min(14, Math.sqrt(node.direct_functions || 1) * 2.2);
      if (node.type === "table") return 10;
      return 5 + Math.min(6, Math.sqrt(node.degree || 1) * 1.2);
    }

    render() {
      this.edgeLayer.replaceChildren();
      this.nodeLayer.replaceChildren();
      this.edgeEls = new Map();
      this.nodeEls = new Map();
      this.edges.forEach((edge, index) => {
        const line = svgEl("line", {}, `graph-edge kind-${edge.kind} prov-${edge.provenance}${edge.flag ? ` flag-${edge.flag}` : ""}`);
        if (edge.kind === "calls") line.setAttribute("marker-end", "url(#graph-arrow)");
        edge.index = index;
        this.edgeEls.set(index, line);
        this.edgeLayer.append(line);
      });
      for (const node of this.nodes) {
        const group = svgEl("g", {}, `graph-node type-${node.type}${node.kind ? ` kind-${node.kind}` : ""}${node.entry_points?.length ? " entry" : ""}`);
        group.dataset.id = node.id;
        const r = this.radius(node);
        let shape;
        if (node.type === "resource") {
          shape = svgEl("circle", { r }, "graph-shape");
        } else if (node.type === "table") {
          shape = svgEl("rect", { x: -r, y: -r, width: r * 2, height: r * 2, rx: 3, transform: "rotate(45)" }, "graph-shape");
        } else {
          shape = svgEl("circle", { r }, "graph-shape");
          const hue = moduleHue(this.moduleIndex.get(node.module) || 0, this.moduleCount);
          shape.setAttribute("fill", `hsl(${hue} 62% 52%)`);
        }
        const title = svgEl("title");
        title.textContent = node.type === "function"
          ? `${node.qualname}\n${node.file}:${node.start_line}${node.entry_points?.length ? `\n${node.entry_points.map((item) => item.label).join(", ")}` : ""}`
          : node.direct_functions
            ? `${node.label} · ${node.direct_functions} function${node.direct_functions === 1 ? "" : "s"} directly${node.indirect_functions ? `, ${node.indirect_functions} through calls` : ""}`
            : `${node.label} · named in docs/config only (no code using it was recognised)`;
        const label = svgEl("text", { y: node.type === "function" ? -(r + 5) : (node.type === "table" ? r + 18 : 5), "text-anchor": "middle" }, `graph-label label-${node.type}`);
        label.textContent = node.type === "function" ? node.label : node.label;
        group.append(shape, title, label);
        this.nodeEls.set(node.id, group);
        this.nodeLayer.append(group);
      }
      this.positionAll();
      this.applyFilters();
    }

    positionAll() {
      for (const node of this.nodes) this.nodeEls.get(node.id).setAttribute("transform", `translate(${node.x.toFixed(1)},${node.y.toFixed(1)})`);
      for (const edge of this.edges) this.positionEdge(edge);
    }

    positionEdge(edge) {
      const a = this.byId.get(edge.source); const b = this.byId.get(edge.target);
      const line = this.edgeEls.get(edge.index);
      const dx = b.x - a.x; const dy = b.y - a.y; const d = Math.hypot(dx, dy) || 1;
      const ra = this.radius(a) + 1; const rb = this.radius(b) + (edge.kind === "calls" ? 3 : 1);
      line.setAttribute("x1", (a.x + (dx / d) * ra).toFixed(1)); line.setAttribute("y1", (a.y + (dy / d) * ra).toFixed(1));
      line.setAttribute("x2", (b.x - (dx / d) * rb).toFixed(1)); line.setAttribute("y2", (b.y - (dy / d) * rb).toFixed(1));
    }

    visibleNode(node) { return this.filters.tables || node.type !== "table"; }
    visibleEdge(edge) {
      if (!this.filters.calls && edge.kind === "calls") return false;
      if (!this.filters.annotation && edge.provenance === "annotation") return false;
      return this.visibleNode(this.byId.get(edge.source)) && this.visibleNode(this.byId.get(edge.target));
    }

    setFilters(filters) {
      Object.assign(this.filters, filters);
      this.applyFilters();
      if (this.focused) this.focus(this.focused, { silent: true });
    }

    applyFilters() {
      for (const node of this.nodes) this.nodeEls.get(node.id).classList.toggle("hidden-node", !this.visibleNode(node));
      for (const edge of this.edges) this.edgeEls.get(edge.index).classList.toggle("hidden-edge", !this.visibleEdge(edge));
    }

    // ---------- relationships ----------
    upstream(start) {
      const seen = new Set(start); const queue = [...start]; const found = new Set();
      while (queue.length) {
        const id = queue.shift();
        for (const edge of this.in.get(id) || []) {
          if (edge.kind !== "calls" || !this.visibleEdge(edge) || seen.has(edge.source)) continue;
          seen.add(edge.source); found.add(edge.source); queue.push(edge.source);
        }
      }
      return found;
    }

    relations(id) {
      const node = this.byId.get(id);
      if (!node) return null;
      const direct = new Set(); const related = new Set(); const evidence = new Map();
      const record = (fn, edge) => {
        direct.add(fn);
        if (!evidence.has(fn)) evidence.set(fn, []);
        evidence.get(fn).push(edge);
      };
      if (node.type === "resource" || node.type === "table") {
        const targets = new Set([id]);
        if (node.type === "resource") {
          for (const edge of this.in.get(id) || []) {
            if (edge.kind === "stored_in" && this.visibleNode(this.byId.get(edge.source))) { targets.add(edge.source); related.add(edge.source); }
          }
        } else {
          for (const edge of this.out.get(id) || []) if (edge.kind === "stored_in") related.add(edge.target);
        }
        for (const target of targets) {
          for (const edge of this.in.get(target) || []) {
            if (this.byId.get(edge.source).type === "function" && this.visibleEdge(edge)) record(edge.source, edge);
          }
        }
        const indirect = this.upstream(direct);
        for (const fn of direct) indirect.delete(fn);
        return { node, direct: [...direct], indirect: [...indirect], related: [...related], evidence };
      }
      const callees = []; const callers = []; const resources = []; const tables = [];
      for (const edge of this.out.get(id) || []) {
        if (!this.visibleEdge(edge)) continue;
        if (edge.kind === "calls") callees.push(edge.target);
        else if (edge.kind === "sql") tables.push(edge.target);
        else resources.push(edge.target);
        evidence.set(edge.target, [edge]);
      }
      for (const edge of this.in.get(id) || []) if (edge.kind === "calls" && this.visibleEdge(edge)) callers.push(edge.source);
      const indirect = this.upstream(new Set([id]));
      callers.forEach((caller) => indirect.delete(caller));
      return { node, callees, callers, resources, tables, indirect: [...indirect], evidence };
    }

    focus(id, { silent = false, center = false } = {}) {
      if (this.simulation) this.clearSimulation();
      const info = this.relations(id);
      if (!info) { this.clear(); return null; }
      this.focused = id;
      const strong = new Set([id]); const weak = new Set();
      if (info.direct) { info.direct.forEach((item) => strong.add(item)); info.related.forEach((item) => strong.add(item)); info.indirect.forEach((item) => weak.add(item)); }
      else { [...info.callees, ...info.callers, ...info.resources, ...info.tables].forEach((item) => strong.add(item)); info.indirect.forEach((item) => weak.add(item)); }
      this.svg.classList.add("has-focus");
      for (const [nodeId, el] of this.nodeEls) {
        el.classList.toggle("hl-focus", nodeId === id);
        el.classList.toggle("hl-direct", nodeId !== id && strong.has(nodeId));
        el.classList.toggle("hl-indirect", weak.has(nodeId));
      }
      for (const edge of this.edges) {
        const el = this.edgeEls.get(edge.index);
        const touchesFocus = edge.source === id || edge.target === id;
        const directPath = strong.has(edge.source) && strong.has(edge.target) && (touchesFocus || edge.kind === "stored_in"
          || (info.direct && info.direct.includes(edge.source) && (edge.target === id || info.related.includes(edge.target))));
        const callPath = edge.kind === "calls" && (strong.has(edge.target) || weak.has(edge.target)) && (weak.has(edge.source) || strong.has(edge.source))
          && (weak.has(edge.source) || weak.has(edge.target));
        el.classList.toggle("hl-edge", !!directPath);
        el.classList.toggle("hl-edge-weak", !directPath && !!callPath);
      }
      if (center) this.fitTo([...strong]);
      if (!silent) this.onFocus(id, info);
      return info;
    }

    clear({ silent = false } = {}) {
      this.focused = null;
      this.svg.classList.remove("has-focus");
      for (const el of this.nodeEls.values()) el.classList.remove("hl-focus", "hl-direct", "hl-indirect");
      for (const el of this.edgeEls.values()) el.classList.remove("hl-edge", "hl-edge-weak");
      if (!silent) this.onFocus(null, null);
    }

    // ---------- outage / change simulation overlay ----------
    // result: { target: {id, type}, affected: [{id, depth, via_id, outcome: {verdict}}], references: [{id}] }
    simulate(result, { animate = true } = {}) {
      this.clearSimulation();
      this.clear({ silent: true });
      this.simulation = result;
      this.svg.classList.add("has-sim");
      this.nodeEls.get(result.target.id)?.classList.add("sim-target");
      const sources = new Set([result.target.id]);
      if (result.target.type === "resource") {  // a datastore outage also breaks its tables
        for (const edge of this.in.get(result.target.id) || []) {
          if (edge.kind === "stored_in") {
            this.nodeEls.get(edge.source)?.classList.add("sim-target-table");
            sources.add(edge.source);
          }
        }
      }
      const byDepth = new Map();
      for (const item of result.affected) {
        if (!byDepth.has(item.depth)) byDepth.set(item.depth, []);
        byDepth.get(item.depth).push(item);
      }
      const apply = (items) => {
        for (const item of items) {
          this.nodeEls.get(item.id)?.classList.add("sim-hit", `sim-${item.outcome.verdict}`);
          for (const edge of this.out.get(item.id) || []) {
            if ((item.via_id && edge.target === item.via_id) || (!item.via_id && sources.has(edge.target))) {
              this.edgeEls.get(edge.index)?.classList.add("sim-edge", `sim-edge-${item.outcome.verdict}`);
            }
          }
        }
      };
      for (const ref of result.references || []) this.nodeEls.get(ref.id)?.classList.add("sim-hit", "sim-reference");
      const depths = [...byDepth.keys()].sort((a, b) => a - b);
      this.simTimers = [];
      if (!animate || window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
        depths.forEach((depth) => apply(byDepth.get(depth)));
      } else {
        depths.forEach((depth, index) => this.simTimers.push(setTimeout(() => apply(byDepth.get(depth)), 200 + index * 450)));
      }
      this.fitTo([result.target.id, ...result.affected.map((item) => item.id)]);
    }

    clearSimulation() {
      (this.simTimers || []).forEach(clearTimeout);
      this.simTimers = [];
      this.simulation = null;
      this.svg.classList.remove("has-sim");
      const nodeClasses = ["sim-target", "sim-target-table", "sim-hit", "sim-propagates", "sim-converts", "sim-contained", "sim-deferred", "sim-background",
        "sim-partial", "sim-unknown", "sim-reference"];
      const edgeClasses = ["sim-edge", "sim-edge-propagates", "sim-edge-converts", "sim-edge-contained", "sim-edge-partial", "sim-edge-unknown"];
      for (const el of this.nodeEls?.values() || []) el.classList.remove(...nodeClasses);
      for (const el of this.edgeEls?.values() || []) el.classList.remove(...edgeClasses);
    }

    // ---------- view ----------
    resize() {
      const { width, height } = this.container.getBoundingClientRect();
      if (!width || !height) return;
      this.svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
      this.size = { width, height };
      if (!this.fitted && this.nodes) this.fit();
    }

    applyView() {
      this.viewport.setAttribute("transform", `translate(${this.view.tx.toFixed(1)},${this.view.ty.toFixed(1)}) scale(${this.view.k.toFixed(3)})`);
      this.svg.classList.toggle("zoomed", this.view.k >= 1.5);
    }

    fit() {
      if (!this.nodes?.length) return;
      const rect = this.container.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      this.size = { width: rect.width, height: rect.height };
      this.svg.setAttribute("viewBox", `0 0 ${rect.width} ${rect.height}`);
      const visible = this.nodes.filter((node) => this.visibleNode(node));
      const xs = visible.map((node) => node.x); const ys = visible.map((node) => node.y);
      const minX = Math.min(...xs) - 40; const maxX = Math.max(...xs) + 40;
      const minY = Math.min(...ys) - 40; const maxY = Math.max(...ys) + 40;
      const k = Math.min(rect.width / (maxX - minX), rect.height / (maxY - minY), 2.2);
      this.view = { k, tx: rect.width / 2 - ((minX + maxX) / 2) * k, ty: rect.height / 2 - ((minY + maxY) / 2) * k };
      this.fitted = true;
      this.applyView();
    }

    // Frame a set of nodes (the focused node and its direct neighbours).
    fitTo(ids) {
      const rect = this.container.getBoundingClientRect();
      const nodes = ids.map((id) => this.byId.get(id)).filter((node) => node && this.visibleNode(node));
      if (!rect.width || !rect.height || !nodes.length) return;
      this.size = { width: rect.width, height: rect.height };
      this.svg.setAttribute("viewBox", `0 0 ${rect.width} ${rect.height}`);
      const xs = nodes.map((node) => node.x); const ys = nodes.map((node) => node.y);
      const minX = Math.min(...xs) - 60; const maxX = Math.max(...xs) + 60;
      const minY = Math.min(...ys) - 50; const maxY = Math.max(...ys) + 50;
      const k = Math.max(0.35, Math.min(rect.width / (maxX - minX), (rect.height - 40) / (maxY - minY), 2));
      this.view = { k, tx: rect.width / 2 - ((minX + maxX) / 2) * k, ty: (rect.height - 40) / 2 - ((minY + maxY) / 2) * k };
      this.fitted = true;
      this.applyView();
    }

    zoomBy(factor, cx, cy) {
      const size = this.size || this.container.getBoundingClientRect();
      const x = cx ?? size.width / 2; const y = cy ?? size.height / 2;
      const k = Math.min(6, Math.max(0.15, this.view.k * factor));
      const ratio = k / this.view.k;
      this.view = { k, tx: x - (x - this.view.tx) * ratio, ty: y - (y - this.view.ty) * ratio };
      this.applyView();
    }

    centerOn(node) {
      if (!node || !this.size) return;
      const k = Math.max(this.view.k, 1);
      this.view = { k, tx: this.size.width / 2 - node.x * k, ty: this.size.height / 2 - node.y * k };
      this.applyView();
    }

    toGraph(clientX, clientY) {
      const rect = this.svg.getBoundingClientRect();
      return { x: (clientX - rect.left - this.view.tx) / this.view.k, y: (clientY - rect.top - this.view.ty) / this.view.k, sx: clientX - rect.left, sy: clientY - rect.top };
    }

    bindPointer() {
      let drag = null;
      this.svg.addEventListener("pointerdown", (event) => {
        if (event.button !== 0) return;
        const target = event.target.closest?.(".graph-node");
        drag = { id: target?.dataset.id || null, x: event.clientX, y: event.clientY, tx: this.view.tx, ty: this.view.ty, moved: false };
        this.svg.setPointerCapture(event.pointerId);
      });
      this.svg.addEventListener("pointermove", (event) => {
        if (!drag) return;
        const dx = event.clientX - drag.x; const dy = event.clientY - drag.y;
        if (!drag.moved && Math.hypot(dx, dy) < 4) return;
        drag.moved = true;
        this.svg.classList.add("dragging");
        if (drag.id) {
          const node = this.byId.get(drag.id);
          const point = this.toGraph(event.clientX, event.clientY);
          node.x = point.x; node.y = point.y;
          this.nodeEls.get(node.id).setAttribute("transform", `translate(${node.x.toFixed(1)},${node.y.toFixed(1)})`);
          for (const edge of [...(this.out.get(node.id) || []), ...(this.in.get(node.id) || [])]) this.positionEdge(edge);
        } else {
          this.view.tx = drag.tx + dx; this.view.ty = drag.ty + dy;
          this.applyView();
        }
      });
      const end = (event) => {
        if (!drag) return;
        const { id, moved } = drag;
        drag = null;
        this.svg.classList.remove("dragging");
        if (event.type !== "pointerup" || moved) return;
        if (id) this.focus(id);
        else if (this.focused) this.clear();
      };
      this.svg.addEventListener("pointerup", end);
      this.svg.addEventListener("pointercancel", end);
      this.svg.addEventListener("wheel", (event) => {
        event.preventDefault();
        const point = this.toGraph(event.clientX, event.clientY);
        this.zoomBy(Math.exp(-event.deltaY * 0.0015), point.sx, point.sy);
      }, { passive: false });
    }
  }

  window.CodeGraph = CodeGraph;
}());
