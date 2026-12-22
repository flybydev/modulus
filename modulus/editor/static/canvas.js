/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

"use strict";

// The canvas: layout, viewport, and rendering of nodes, edges, chrome and the TOML preview.

// ---------- layout ----------

function columnOf(section) { return COLUMNS.findIndex(c => c.includes(section)); }

// Agent files place each section in its own column. Flows are laid out by where
// nodes sit in the graph: each one column right of the furthest node that leads to it.
function columnsFor(list) {
  if (!KIND_DEFS[KIND].graph) return new Map(list.map(b => [b.id, columnOf(b.section)]));
  const forward = edges().filter(e => !e.loop);
  const depth = new Map(list.map(b => [b.id, 0]));
  for (let pass = 0; pass < list.length; pass++) {
    let moved = false;
    for (const e of forward) {
      const d = (depth.get(e.from.id) ?? 0) + 1;
      if (depth.has(e.to.id) && d > depth.get(e.to.id)) { depth.set(e.to.id, d); moved = true; }
    }
    if (!moved) break;
  }
  return depth;
}

function layoutBlocks(list) {
  list = list.filter(b => !isHidden(b.section));
  const column = columnsFor(list);
  const used = [...new Set(list.map(b => column.get(b.id)))].sort((a, b) => a - b);
  const placed = new Map();
  const all = edges();
  let maxH = 0;
  const cols = used.map(c => {
    const members = list.filter(b => column.get(b.id) === c);
    // Order each column by where the nodes it references ended up, to keep wires short
    members.forEach((b, i) => {
      const ys = all.filter(e => e.to === b && placed.has(e.from.id)).map(e => placed.get(e.from.id));
      b._order = ys.length ? ys.reduce((a, y) => a + y, 0) / ys.length : 1e6 + i;
    });
    members.sort((a, b) => a._order - b._order || SECTIONS.indexOf(a.section) - SECTIONS.indexOf(b.section));
    let y = 0;
    for (const b of members) {
      placed.set(b.id, y + nodeHeight(b) / 2);
      b._y = y;
      y += nodeHeight(b) + ROW_GAP;
    }
    maxH = Math.max(maxH, y);
    return { members, height: y };
  });
  cols.forEach((col, i) => {
    const offset = (maxH - col.height) / 2;
    for (const b of col.members) {
      b.x = i * (NODE_W + COL_GAP);
      b.y = Math.round(b._y + offset);
      delete b._y;
      delete b._order;
    }
  });
}

function nodeHeight(b) { return nodeEls.get(b.id)?.offsetHeight || 120; }

function placeUnpositioned() {
  const shown = visibleBlocks();
  const missing = shown.filter(b => b.x == null);
  if (!missing.length) return;
  if (missing.length === shown.length) { layoutBlocks(shown); return; }
  // Put new blocks under the others in their column
  const column = columnsFor(shown);
  for (const b of missing) {
    const peers = shown.filter(o => o.x != null && column.get(o.id) === column.get(b.id));
    const anyX = shown.filter(o => o.x != null).map(o => o.x);
    b.x = peers.length ? peers[0].x : Math.min(...anyX) + column.get(b.id) * (NODE_W + COL_GAP);
    b.y = peers.length ? Math.max(...peers.map(o => o.y + nodeHeight(o))) + ROW_GAP : 0;
  }
}

function tidy() {
  if (!visibleBlocks().length) return;
  pushUndo();
  layoutBlocks(blocks);
  changed({ layout: true });
  fitView(true);
}

// ---------- viewport ----------

function applyView() {
  els.world.style.transform = `translate(${view.x}px, ${view.y}px) scale(${view.k})`;
  const g = 22 * view.k;
  els.canvas.style.backgroundSize = `${g}px ${g}px`;
  els.canvas.style.backgroundPosition = `${view.x}px ${view.y}px`;
  $("zoom-pct").textContent = Math.round(view.k * 100) + "%";
}

function toWorld(clientX, clientY) {
  const r = els.canvas.getBoundingClientRect();
  return { x: (clientX - r.left - view.x) / view.k, y: (clientY - r.top - view.y) / view.k };
}

function zoomAt(k, clientX, clientY) {
  const r = els.canvas.getBoundingClientRect();
  const cx = clientX ?? r.left + r.width / 2;
  const cy = clientY ?? r.top + r.height / 2;
  const p = toWorld(cx, cy);
  view.k = Math.min(2, Math.max(0.2, k));
  view.x = cx - r.left - p.x * view.k;
  view.y = cy - r.top - p.y * view.k;
  applyView();
}

let viewAnim = null;
function animateView(target) {
  cancelAnimationFrame(viewAnim);
  const from = { ...view };
  const t0 = performance.now();
  const step = now => {
    const t = Math.min(1, (now - t0) / 260);
    const e = 1 - Math.pow(1 - t, 3);
    view.x = from.x + (target.x - from.x) * e;
    view.y = from.y + (target.y - from.y) * e;
    view.k = from.k + (target.k - from.k) * e;
    applyView();
    if (t < 1) viewAnim = requestAnimationFrame(step);
  };
  viewAnim = requestAnimationFrame(step);
}

function fitView(animate = true, only) {
  const list = only || visibleBlocks();
  const r = els.canvas.getBoundingClientRect();
  if (!list.length) {
    const target = { x: r.width / 2, y: r.height / 3, k: 1 };
    animate ? animateView(target) : (Object.assign(view, target), applyView());
    return;
  }
  const minX = Math.min(...list.map(b => b.x));
  const minY = Math.min(...list.map(b => b.y));
  const maxX = Math.max(...list.map(b => b.x + NODE_W));
  const maxY = Math.max(...list.map(b => b.y + nodeHeight(b)));
  const pad = 64;
  const k = Math.min(1.1, Math.max(0.2, Math.min((r.width - pad * 2) / (maxX - minX), (r.height - pad * 2) / (maxY - minY))));
  const target = { k, x: (r.width - (maxX - minX) * k) / 2 - minX * k, y: (r.height - (maxY - minY) * k) / 2 - minY * k };
  animate ? animateView(target) : (Object.assign(view, target), applyView());
}

// ---------- rendering: nodes ----------

function nodeRows(b) {
  const rows = [];
  const known = new Set();
  for (const f of fieldsOf(b.section)) {
    known.add(f.key);
    if (f.nodeType && !f.show(b.values)) continue;
    const v = b.values[f.key];
    if (f.kind === "steptype" || f.kind === "onerror") continue;
    if (isRefField(f)) {
      // Unset references still get a row so there's a port to wire them up through
      if (v === undefined && f.show && !f.show(b.values)) continue;
      rows.push({ key: f.label || f.key, field: f, ref: true });
    } else if (f.kind === "lib") {
      if (!f.show || f.show(b.values)) rows.push({ key: f.key, field: f, lib: true });
    } else if (f.kind === "next" || f.kind === "routes" || f.noPort) {
      continue;
    } else if (v !== undefined && v !== "") {
      rows.push({ key: f.key, value: v });
    }
  }
  for (const [k, v] of Object.entries(b.values)) if (!known.has(k)) rows.push({ key: k, value: v });
  return rows;
}

function refValueEl(b, f) {
  const names = refNames(b, f);
  if (!names.length) return h("span", { class: "row-val empty" }, "—");
  const parts = [];
  names.forEach((n, i) => {
    if (i) parts.push(f.ordered ? h("span", { class: "arrow" }, "→") : ", ");
    parts.push(refTarget(f, n) ? n : h("span", { class: "missing" }, n));
  });
  const missing = names.some(n => !refTarget(f, n));
  return h("span", { class: "row-val" + (missing ? " missing" : ""), title: names.join(f.ordered ? " → " : ", ") }, parts);
}

// A step's agent or a flow node's flow, with what the library knows about it
function libValueEl(b, f) {
  const name = b.values[f.key];
  if (!name) return h("span", { class: "row-val missing" }, "choose…");
  const item = libraryItem(f.lib, name);
  if (!item) return h("span", { class: "row-val missing", title: `No ${f.lib} called ${name}` }, name);
  const detail = f.lib === "agent" ? item.model : (item.agents || []).join(" · ");
  return h("span", { class: "row-val lib", title: item.description || "" }, h("b", {}, name), detail ? h("span", { class: "detail" }, detail) : null);
}

function outPort(port, color) {
  return h("span", { class: "port out", "data-dir": "out", "data-port": port, style: { "--pc": color } });
}

function stepRows(b, body) {
  const color = typeColor("step");
  const routes = stepRoutes(b);
  if (routes.length) {
    routes.forEach((r, i) => {
      const exit = r.to === EXIT;
      const missing = !exit && !byName(STEP, r.to);
      const how = [r.when, r.contains && `contains “${r.contains}”`, r.regex && `matches /${r.regex}/`].filter(Boolean).join(" · ");
      body.append(h("div", { class: "row route", title: how },
        h("span", { class: "row-key" }, h("span", { class: "route-label" }, r.label || "?")),
        exit ? h("span", { class: "pill exit" }, "⏎ exit") : h("span", { class: "row-val" + (missing ? " missing" : "") }, "→ " + r.to),
        outPort(`route:${i}`, color)));
    });
  } else {
    const next = nextEntries(b).map(x => edgeLabel(x) ? `${edgeTo(x)} (${edgeLabel(x)})` : edgeTo(x)).filter(Boolean);
    body.append(h("div", { class: "row next" },
      h("span", { class: "row-key" }, "next"),
      next.length ? h("span", { class: "row-val", title: next.join("\n") }, next.join(", ")) : h("span", { class: "pill out" }, "⏎ output"),
      outPort("next", color)));
  }
  // Where the step's error goes when it fails (after its retries)
  const onError = b.values.on_error;
  const retries = isNum(b.values.retries) && Number(b.values.retries.$toml) > 0 ? `retry ${b.values.retries.$toml}×, then ` : "";
  body.append(h("div", { class: "row error-row", title: "Drag from this port to the step that handles this step's errors" },
    h("span", { class: "row-key" }, "on error"),
    onError === EXIT ? h("span", { class: "pill exit" }, retries + "⏎ exit")
      : typeof onError === "string" ? h("span", { class: "row-val" + (byName(STEP, onError) ? "" : " missing") }, retries + "→ " + onError)
      : h("span", { class: "row-val dim" }, retries + "fail"),
    outPort("error", "var(--c-error)")));
}

function buildNode(b) {
  const nodeStep = isStep(b) && !isAgentStep(b);
  const trigger = isTriggerBlock(b), reply = isReplyBlock(b);
  const color = trigger ? "var(--c-trigger)" : reply ? "var(--c-reply)" : nodeStep ? "var(--c-node)" : typeColor(b.section);
  const el = h("div", { class: "node" + (isStep(b) ? " step" : "") + (nodeStep ? " node-step" : "") + (trigger ? " trigger" : "")
                        + (reply ? " reply" : ""), "data-id": b.id, style: { "--tc": color } });
  const head = h("div", { class: "node-head" },
    h("span", { class: "node-kind", title: nodeStep ? nodeType(stepTypeOf(b.values))?.description || "" : null },
      nodeStep ? stepTypeOf(b.values) : b.section),
    h("span", { class: "node-name", title: b.name }, isSingle(b.section) ? (b.section === "agent" ? doc.name : "") : b.name),
  );
  if (isStep(b)) {
    // Nothing leads into a trigger: work comes into the flow through it
    if (!trigger) head.prepend(h("span", { class: "port in", "data-dir": "in", "data-port": "@in", style: { "--pc": typeColor("step") } }));
    if (trigger) {
      const port = b.values.port && (b.values.port.$toml || b.values.port);
      head.append(h("span", { class: "pill start", title: "Where work comes into this flow (`modulus run` serves it)" },
        port ? `▶ :${port}` : "▶ trigger"));
    } else if (reply) {
      head.append(h("span", { class: "pill out", title: "Where a result goes: it ends its path" }, "⏎ reply"));
    } else if (flowStarts().includes(b.name)) head.append(h("span", { class: "pill start", title: "Gets the flow's input" }, "▶ start"));
    // A flow node is the whole flow it runs, folded into one node: open it to see inside
    if (stepTypeOf(b.values) === FLOW_STEP && typeof b.values.flow === "string" && libraryItem("flow", b.values.flow)) {
      head.append(h("button", { class: "open-flow", type: "button", title: `Open flow ${b.values.flow}`,
                                onclick: e => { e.stopPropagation(); openDoc("flow", b.values.flow, { from: true }); } }, "open ↗"));
    }
  }
  if (hasSelfPort(b)) head.append(outPort("@self", typeColor(b.section)));
  const body = h("div", { class: "node-body" });
  for (const row of nodeRows(b)) {
    const r = h("div", { class: "row" + (row.ref ? " ref" : "") }, h("span", { class: "row-key" }, row.key));
    if (row.ref) {
      r.append(refValueEl(b, row.field));
      const color = typeColor(targetsOf(row.field).length > 1 ? "dflow" : row.field.to);
      r.prepend(h("span", { class: "port in", "data-dir": "in", "data-port": row.field.key, style: { "--pc": color } }));
    } else if (row.lib) {
      r.append(libValueEl(b, row.field));
    } else {
      const text = display(row.value);
      r.append(h("span", { class: "row-val", title: text }, text));
    }
    body.append(r);
  }
  if (isStep(b) && !reply) stepRows(b, body);
  else if (reply) body.append(h("div", { class: "row next" }, h("span", { class: "row-key" }, "sends"),
    h("span", { class: "row-val dim" }, nodeType(stepTypeOf(b.values))?.label || stepTypeOf(b.values))));
  el.append(head, body);
  return el;
}

function renderNodes() {
  const live = new Set();
  const linked = new Set();
  for (const e of edges()) { linked.add(`${e.from.id}:out:${e.fromPort}`); linked.add(`${e.to.id}:in:${e.toPort}`); }
  const starts = KIND === "flow" ? flowStarts().join("|") : "";

  for (const b of visibleBlocks()) {
    live.add(b.id);
    const sig = JSON.stringify([KIND, b.section, b.name, b.values, blocks.length, linked.size, problemsSig(), starts, librarySig()]);
    let el = nodeEls.get(b.id);
    if (!el || el._sig !== sig) {
      const fresh = buildNode(b);
      fresh._sig = sig;
      if (el) el.replaceWith(fresh); else els.nodes.append(fresh);
      el = fresh;
      nodeEls.set(b.id, el);
    }
    el.classList.toggle("selected", ui.selected.has(b.id));
    el.querySelectorAll(".port").forEach(p => {
      p.classList.toggle("linked", linked.has(`${b.id}:${p.dataset.dir}:${p.dataset.port}`));
    });
    if (b.x != null) el.style.transform = `translate(${b.x}px, ${b.y}px)`;
  }
  for (const [id, el] of nodeEls) if (!live.has(id)) { el.remove(); nodeEls.delete(id); }
  measurePorts();
  const empty = $("empty");
  empty.hidden = visibleBlocks().length > 0 || !!fileError;
  empty.querySelector(".empty-hint").textContent = KIND === "flow"
    ? "Double-click anywhere, or press A, to place an agent, a trigger (a chat, an API endpoint, Discord) or a reply."
    : "Double-click anywhere, or press A, to add one.";
}

// Node bodies show names of referenced blocks, so they need a refresh when any name changes
function problemsSig() { return blocks.map(keyOf).join("|"); }

function measurePorts() {
  portCache.clear();
  for (const b of visibleBlocks()) {
    const el = nodeEls.get(b.id);
    if (!el) continue;
    const entry = { in: {}, out: {} };
    el.querySelectorAll(".port").forEach(p => {
      let x = p.offsetLeft + p.offsetWidth / 2;
      let y = p.offsetTop + p.offsetHeight / 2;
      for (let n = p.offsetParent; n && n !== el; n = n.offsetParent) { x += n.offsetLeft; y += n.offsetTop; }
      entry[p.dataset.dir][p.dataset.port] = { x, y };
    });
    portCache.set(b.id, entry);
  }
}

function portPos(b, dir, port) {
  const local = portCache.get(b.id)?.[dir]?.[port];
  if (!local) return null;
  return { x: b.x + local.x, y: b.y + local.y };
}

// ---------- rendering: edges ----------

function curve(a, b) {
  const dx = Math.max(48, Math.abs(b.x - a.x) * 0.5);
  return `M${a.x},${a.y} C${a.x + dx},${a.y} ${b.x - dx},${b.y} ${b.x},${b.y}`;
}

// Wires that run backwards (loops) arc below both ends instead of crossing the nodes
function loopCurve(a, b) {
  const drop = Math.max(a.y, b.y) + 90 + Math.abs(a.x - b.x) * 0.08;
  return `M${a.x},${a.y} C${a.x + 140},${a.y} ${a.x + 60},${drop} ${(a.x + b.x) / 2},${drop} S${b.x - 140},${b.y} ${b.x},${b.y}`;
}

function renderEdges() {
  const svg = els.edges;
  const temp = svg.querySelector(".edge-temp");
  svg.replaceChildren();
  const focus = ui.selected.size ? ui.selected : null;
  for (const e of edges()) {
    const a = portPos(e.from, "out", e.fromPort);
    const b = portPos(e.to, "in", e.toPort);
    if (!a || !b) continue;
    const backwards = e.loop && b.x < a.x + 40;
    const d = backwards ? loopCurve(a, b) : curve(a, b);
    const g = s("g", { class: "edge-group" + (e.loop ? " loop" : "") + (e.cond ? " cond" : "") + (e.kind === "error" ? " error" : ""), "data-edge": e.id });
    if (ui.edge === e.id) g.classList.add("selected");
    if (focus) g.classList.add(focus.has(e.from.id) || focus.has(e.to.id) ? "lit" : "dim");
    const path = s("path", { class: "edge", d });
    path.style.setProperty("--ec", typeColor(e.from.section));
    g.append(path, s("path", { class: "edge-hit", d }));
    if (e.label) {
      const mid = backwards ? { x: (a.x + b.x) / 2, y: Math.max(a.y, b.y) + 90 + Math.abs(a.x - b.x) * 0.08 } : { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
      const label = s("text", { class: "edge-label", x: mid.x, y: mid.y - 5, "text-anchor": "middle" });
      label.textContent = e.label;
      g.append(label);
    }
    svg.append(g);
  }
  if (temp) svg.append(temp);
}

// ---------- rendering: chrome ----------

function allIssues() {
  const dirty = isDirty();
  const local = problems();
  const server = (dirty ? preview.issues : diskIssues) || [];
  return { local, server };
}

function renderChrome() {
  const dirty = isDirty();
  renderCrumbs();
  $("edited").hidden = !dirty;
  const btn = $("save-btn");
  btn.disabled = !dirty;
  btn.replaceChildren(dirty ? "Save" : "Saved");
  if (dirty) btn.append(h("kbd", {}, isMac ? "⌘S" : "Ctrl S"));
  document.title = (dirty ? "● " : "") + `${doc.file} · ${library.directory || "modulus"}`;

  const { local, server } = allIssues();
  const n = Math.max(local.length, server.length);
  const chip = $("issues-btn");
  chip.hidden = !!fileError;
  chip.classList.toggle("bad", n > 0);
  chip.textContent = n ? `${n} issue${n > 1 ? "s" : ""}` : "Valid";
  if (!$("issues").hidden) renderIssues();

  $("toml-btn").classList.toggle("on", ui.previewOpen);
  $("file-error").hidden = !fileError;
  $("file-error-text").textContent = fileError || "";
}

function renderIssues() {
  const pop = $("issues");
  const { local, server } = allIssues();
  pop.replaceChildren();
  for (const p of local) {
    pop.append(h("button", { class: "issue", type: "button", onclick: () => { if (p.id != null) { select(p.id); focusNode(p.id); } } }, p.text));
  }
  // `modulus verify` messages that the graph doesn't already explain
  if (!local.length) for (const text of server) pop.append(h("div", { class: "issue" }, text));
  if (!pop.children.length) pop.append(h("div", { class: "issue ok" }, `modulus verify passes for ${doc.file}.`));
}

// ---------- rendering: TOML preview ----------

function diffAdded(oldLines, newLines) {
  // Longest common subsequence; marks lines in the new text that aren't in the old one
  const n = oldLines.length, m = newLines.length;
  const dp = Array.from({ length: n + 1 }, () => new Uint16Array(m + 1));
  for (let i = n - 1; i >= 0; i--)
    for (let j = m - 1; j >= 0; j--)
      dp[i][j] = oldLines[i] === newLines[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
  const added = new Set(), removedAbove = new Set();
  let i = 0, j = 0;
  while (i < n || j < m) {
    if (i < n && j < m && oldLines[i] === newLines[j]) { i++; j++; }
    else if (j < m && (i >= n || dp[i][j + 1] >= dp[i + 1][j])) added.add(j++);
    else { if (!added.has(j - 1)) removedAbove.add(j); i++; }
  }
  return { added, removedAbove };
}

function highlight(line) {
  const frag = document.createDocumentFragment();
  const push = (cls, text) => frag.append(cls ? h("span", { class: cls }, text) : text);
  const trimmed = line.trimStart();
  if (trimmed.startsWith("#")) { push("t-comment", line); return frag; }
  const headerMatch = line.match(/^(\s*\[[^\]]*\])(.*)$/);
  if (headerMatch) { push("t-header", headerMatch[1]); highlightRest(headerMatch[2], push); return frag; }
  const kv = line.match(/^(\s*)([A-Za-z0-9_."'-]+)(\s*=)(.*)$/);
  if (kv) { push(null, kv[1]); push("t-key", kv[2]); push(null, kv[3]); highlightRest(kv[4], push); return frag; }
  highlightRest(line, push);
  return frag;
}

function highlightRest(text, push) {
  const re = /("(?:[^"\\]|\\.)*"|'[^']*')|(#.*$)|\b(true|false)\b|([+-]?\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?)/g;
  let last = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > last) push(null, text.slice(last, m.index));
    push(m[1] ? "t-str" : m[2] ? "t-comment" : m[3] ? "t-bool" : "t-num", m[0]);
    last = m.index + m[0].length;
  }
  if (last < text.length) push(null, text.slice(last));
}

function blockLineRange(lines, b) {
  if (!b) return null;
  const want = isSingle(b.section) ? [b.section] : [b.section, b.name];
  const start = lines.findIndex(l => {
    const m = l.match(/^\s*\[([^\]]+)\]/);
    if (!m || l.trim().startsWith("[[")) return false;
    const path = m[1].match(/"[^"]*"|'[^']*'|[^.\s]+/g)?.map(p => p.replace(/^["']|["']$/g, ""));
    return path && path.length === want.length && path.every((p, i) => p === want[i]);
  });
  if (start < 0) return null;
  let end = start + 1;
  while (end < lines.length && !/^\s*\[/.test(lines[end])) end++;
  while (end > start + 1 && (!lines[end - 1].trim() || lines[end - 1].trim().startsWith("#"))) end--;
  return [start, end];
}

function renderPreview() {
  if (!ui.previewOpen) return;
  const text = (preview.text ?? doc.text ?? "").replace(/\n$/, "");
  const lines = text.split("\n");
  const { added, removedAbove } = isDirty() ? diffAdded((doc.text || "").replace(/\n$/, "").split("\n"), lines) : { added: new Set(), removedAbove: new Set() };
  const focusBlock = ui.selected.size === 1 ? byId([...ui.selected][0]) : null;
  const range = blockLineRange(lines, focusBlock);
  els.code.replaceChildren(...lines.map((line, i) => {
    let cls = "ln";
    if (added.has(i)) cls += " added";
    if (removedAbove.has(i)) cls += " removed-above";
    if (range && i >= range[0] && i < range[1]) cls += " focus";
    return h("span", { class: cls }, highlight(line));
  }));
  $("toml-meta").textContent = isDirty() ? `${added.size} line${added.size === 1 ? "" : "s"} changed` : "on disk";
  if (range && focusBlock && focusBlock.id !== renderPreview._lastFocus) {
    const target = els.code.children[range[0]];
    const top = target.offsetTop - els.toml.clientHeight / 3;
    els.toml.scrollTo({ top: Math.max(0, top), behavior: "smooth" });
  }
  renderPreview._lastFocus = focusBlock?.id;
}

function togglePreview(open = !ui.previewOpen) {
  ui.previewOpen = open;
  els.toml.hidden = !open;
  renderPreview._lastFocus = null;
  renderChrome();
  renderPreview();
}

