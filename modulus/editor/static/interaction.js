/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

"use strict";

// Menus, banner, pointer and keyboard interaction, the top bar, and boot.

// ---------- menus ----------

function openMenu({ clientX, clientY, world, mode = "add", connectFrom = null }) {
  const menu = $("menu");
  const search = $("menu-search");
  ui.menu = { mode, world, connectFrom, active: 0, items: [] };
  search.value = "";
  search.placeholder = mode === "command" ? "Open a file, jump to a node, or run a command…"
    : KIND === "flow" ? "Place an agent…" : connectFrom ? "Connect to a new…" : "Add…";
  menu.hidden = false;
  const w = 300, hgt = 400;
  menu.style.left = Math.min(window.innerWidth - w - 12, Math.max(12, clientX)) + "px";
  menu.style.top = Math.min(window.innerHeight - hgt - 12, Math.max(56, clientY)) + "px";
  renderMenu();
  search.focus();
}

function closeMenu() {
  $("menu").hidden = true;
  ui.menu = null;
}

// Could a new block of `section` be wired to the port a drag started from?
function fitsConnection(section, from) {
  if (!from) return true;
  if (from.dir === "out") {
    if (from.port !== "@self") return section === "step";
    return fieldsOf(section).some(f => isRefField(f) && targetsOf(f).includes(from.node.section));
  }
  if (from.port === "@in") return section === "step";
  const f = fieldOf(from.node.section, from.port);
  return !!f && targetsOf(f).includes(section) && SECTIONS.some(sec => fieldsOf(sec).some(g => isRefField(g) && targetsOf(g).includes(section)));
}

function menuItems(q) {
  const m = ui.menu;
  const match = (...texts) => texts.some(t => t && t.toLowerCase().includes(q.toLowerCase()));
  const items = [];
  const at = m.world || (() => {
    const r = els.canvas.getBoundingClientRect();
    return toWorld(r.left + r.width / 2 - NODE_W / 2, r.top + r.height / 2 - 60);
  })();
  const add = (section, opts) => addBlock(section, at, m.connectFrom, opts);

  if (KIND === "flow" && fitsConnection("step", m.connectFrom)) {
    for (const a of libraryList("agent")) {
      if (match(a.name, a.description, a.model)) {
        items.push({ group: "Agents", section: "step", label: a.name, desc: a.description || a.model || "", run: () => add("step", { values: { agent: a.name }, name: a.name }) });
      }
    }
    if (match("new agent")) items.push({ group: "Agents", label: "New agent…", desc: "Create one in agents/", run: async () => {
      const name = await createFile("agent", { open: false });
      if (name) add("step", { values: { agent: name }, name });
    } });
    for (const f of libraryList("flow")) {
      if (f.name !== doc.name && match(f.name, f.description)) {
        items.push({ group: "Flows", section: "step", label: f.name, desc: f.description || "", run: () => add("step", { values: { type: FLOW_STEP, flow: f.name }, name: f.name }) });
      }
    }
    for (const t of nodeTypes()) {
      if (match(t.name, t.label, t.description)) {
        items.push({ group: "Nodes", section: "step", label: t.label || t.name, desc: t.description, run: () => add("step", { values: { type: t.name }, name: t.name }) });
      }
    }
  } else if (KIND === "deployment") {
    if (fitsConnection("flow", m.connectFrom)) {
      for (const f of libraryList("flow")) {
        if (match(f.name, f.description)) {
          items.push({ group: "Flows", section: "flow", label: f.name, desc: f.description || (f.agents || []).join(" · "), run: () => add("flow", { values: { flow: f.name }, name: f.name }) });
        }
      }
      if (match("new flow")) items.push({ group: "Flows", label: "New flow…", desc: "Create one in flows/", run: async () => {
        const name = await createFile("flow", { open: false });
        if (name) add("flow", { values: { flow: name }, name });
      } });
    }
    for (const sec of ["api", "web", "terminal", "text", "console", "file"]) {
      if (fitsConnection(sec, m.connectFrom) && match(sec, SCHEMA[sec].desc)) {
        items.push({ group: "Inputs & outputs", section: sec, label: sec, desc: SCHEMA[sec].desc, run: () => add(sec) });
      }
    }
  } else if (KIND !== "flow") {
    for (const sec of SECTIONS) {
      if (isHidden(sec) || (isSingle(sec) && byName(sec, sec)) || !fitsConnection(sec, m.connectFrom)) continue;
      if (match(sec, SCHEMA[sec].desc)) items.push({ group: "New block", section: sec, label: sec, desc: SCHEMA[sec].desc, run: () => add(sec) });
    }
  }

  if (m.mode === "command") {
    for (const b of visibleBlocks()) {
      if (q && match(b.name, keyOf(b))) {
        items.push({ group: "Go to", section: b.section, label: b.name, desc: b.section, run: () => { select(b.id); focusNode(b.id); } });
      }
    }
    for (const kind of ["deployment", "flow", "agent"]) {
      for (const item of libraryList(kind)) {
        if (q && match(item.name, kind)) items.push({ group: "Open", label: item.name, desc: kind, run: () => openDoc(kind, item.name) });
      }
    }
    const commands = [
      ["Save", isMac ? "⌘S" : "Ctrl S", () => save()],
      ["Apply to the running deployment", isMac ? "⌘↵" : "Ctrl ↵", applyRunning],
      ["New agent…", "", () => createFile("agent")],
      ["New flow…", "", () => createFile("flow")],
      ["New deployment…", "", () => createFile("deployment")],
      ["Edit variables (modulus.toml)", "", () => openDoc("project", "")],
      ["Copy selection", isMac ? "⌘C" : "Ctrl C", () => copySelection()],
      ["Cut selection", isMac ? "⌘X" : "Ctrl X", () => copySelection({ cut: true })],
      ["Paste", isMac ? "⌘V" : "Ctrl V", pasteClipboard],
      ["Select all", isMac ? "⌘A" : "Ctrl A", () => { ui.selected = new Set(visibleBlocks().map(b => b.id)); renderNodes(); renderEdges(); renderInspector(); }],
      ["Toggle TOML preview", "T", () => togglePreview()],
      ["Fit to screen", "F", () => fitView()],
      ["Tidy up layout", "", tidy],
      ["Undo", isMac ? "⌘Z" : "Ctrl Z", undo],
      ["Redo", isMac ? "⇧⌘Z" : "Ctrl Y", redo],
    ];
    for (const [label, kbd, run] of commands) if (match(label)) items.push({ group: "Commands", label, kbd, run });
  }
  return items;
}

function renderMenu() {
  const m = ui.menu;
  const list = $("menu-list");
  m.items = menuItems($("menu-search").value.trim());
  m.active = Math.min(m.active, Math.max(0, m.items.length - 1));
  list.replaceChildren();
  let group = null;
  m.items.forEach((item, i) => {
    if (item.group !== group) { group = item.group; list.append(h("div", { class: "menu-group" }, group)); }
    list.append(h("button", {
      class: "menu-item" + (i === m.active ? " active" : ""), type: "button",
      style: item.section ? { "--tc": typeColor(item.section) } : null,
      onmousemove: () => { if (m.active !== i) { m.active = i; renderMenu(); } },
      onclick: () => { closeMenu(); item.run(); },
    },
      h("span", { class: "sw" }),
      h("span", { class: "name" }, item.label),
      h("span", { class: "desc" }, item.desc || ""),
      item.kbd ? h("kbd", {}, item.kbd) : null,
    ));
  });
  if (!m.items.length) list.append(h("div", { class: "menu-empty" }, "Nothing matches."));
  list.querySelector(".active")?.scrollIntoView({ block: "nearest" });
}

$("menu-search").addEventListener("input", () => { ui.menu.active = 0; renderMenu(); });
$("menu-search").addEventListener("keydown", e => {
  const m = ui.menu;
  if (!m) return;
  if (e.key === "ArrowDown") { m.active = (m.active + 1) % Math.max(1, m.items.length); renderMenu(); e.preventDefault(); }
  else if (e.key === "ArrowUp") { m.active = (m.active - 1 + m.items.length) % Math.max(1, m.items.length); renderMenu(); e.preventDefault(); }
  else if (e.key === "Enter") { const item = m.items[m.active]; closeMenu(); item?.run(); e.preventDefault(); }
  else if (e.key === "Escape") { closeMenu(); e.preventDefault(); }
});

// ---------- banner & toast ----------

function showBanner(text, actions) {
  const banner = $("banner");
  ui.banner = text;
  banner.replaceChildren(h("span", {}, text), ...actions.map(([label, fn], i) =>
    h("button", { class: "btn " + (i === 0 ? "primary" : "ghost"), type: "button", onclick: fn }, label)));
  banner.hidden = false;
}
function hideBanner() { $("banner").hidden = true; ui.banner = null; }

let toastTimer = null;
function toast(text, ms = 1800) {
  const el = $("toast");
  el.textContent = text;
  el.hidden = false;
  el.style.animation = "none";
  void el.offsetWidth;
  el.style.animation = "";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, ms);
}

// ---------- pointer interaction ----------

let gesture = null;

function compatibleTargets(from) {
  // Ports a connection that started at `from` ({node, dir, port}) may end on
  const list = [];
  for (const b of visibleBlocks()) {
    const el = nodeEls.get(b.id);
    if (!el || b === from.node) continue;
    const dir = from.dir === "out" ? "in" : "out";
    el.querySelectorAll(`.port.${dir}`).forEach(p => {
      const ok = from.dir === "out" ? canLink(from.node, from.port, b, p.dataset.port) : canLink(b, p.dataset.port, from.node, from.port);
      if (ok) list.push({ el: p, node: b, dir, port: p.dataset.port });
    });
  }
  return list;
}

function startConnect(e, node, dir, port) {
  const from = { node, dir, port };
  const targets = compatibleTargets(from);
  targets.forEach(t => t.el.classList.add("target"));
  els.canvas.classList.add("connecting");
  const temp = s("path", { class: "edge-temp" });
  els.edges.append(temp);
  gesture = { type: "connect", from, targets, temp, hot: null };
  moveConnect(e);
}

function moveConnect(e) {
  const g = gesture;
  const p = toWorld(e.clientX, e.clientY);
  let best = null, bestD = 28 / view.k;
  for (const t of g.targets) {
    const pos = portPos(t.node, t.dir, t.port);
    if (!pos) continue;
    const d = Math.hypot(pos.x - p.x, pos.y - p.y);
    if (d < bestD) { best = t; bestD = d; }
  }
  if (g.hot !== best) {
    g.hot?.el.classList.remove("hot");
    best?.el.classList.add("hot");
    g.hot = best;
  }
  const anchor = portPos(g.from.node, g.from.dir, g.from.port);
  const end = best ? portPos(best.node, best.dir, best.port) : p;
  g.temp.setAttribute("d", g.from.dir === "out" ? curve(anchor, end) : curve(end, anchor));
}

function endConnect(e, g) {
  g.targets.forEach(t => t.el.classList.remove("target", "hot"));
  els.canvas.classList.remove("connecting");
  g.temp.remove();
  if (g.hot) {
    if (g.from.dir === "out") link(g.from.node, g.from.port, g.hot.node, g.hot.port);
    else link(g.hot.node, g.hot.port, g.from.node, g.from.port);
  } else if (e.target.closest && !e.target.closest(".node")) {
    // Dropped on empty canvas: offer to create something to connect to
    const p = toWorld(e.clientX, e.clientY);
    openMenu({
      clientX: e.clientX, clientY: e.clientY, connectFrom: g.from,
      world: g.from.dir === "out" ? { x: p.x, y: p.y - 20 } : { x: p.x - NODE_W, y: p.y - 20 },
    });
  }
  renderEdges();
}

// Double-clicking a step opens its agent; a deployment's flow node opens its flow
function openFromNode(b) {
  const f = fieldsOf(b.section).find(f => f.kind === "lib");
  if (f && b.values[f.key] && libraryItem(f.lib, b.values[f.key])) openDoc(f.lib, b.values[f.key], { from: true });
}

els.canvas.addEventListener("pointerdown", e => {
  if (e.button === 2) return;
  if (ui.menu) closeMenu();
  $("issues").hidden = true;
  const port = e.target.closest(".port");
  const nodeEl = e.target.closest(".node");
  const edgeEl = e.target.closest(".edge-group");
  els.canvas.focus({ preventScroll: true });

  if (port && nodeEl) {
    e.stopPropagation();
    const node = byId(Number(nodeEl.dataset.id));
    if (port.dataset.dir === "out") return startConnect(e, node, "out", port.dataset.port);
    // Grabbing a wired input picks the (last) wire up again, like unplugging a cable
    const wired = edges().filter(x => x.to === node && x.toPort === port.dataset.port);
    if (wired.length) {
      const last = wired[wired.length - 1];
      pushUndo();
      disconnect(last);
      changed({ inspector: ui.selected.has(node.id) || ui.selected.has(last.from.id) });
      return startConnect(e, last.from, "out", last.fromPort);
    }
    return startConnect(e, node, "in", port.dataset.port);
  }

  if (nodeEl) {
    const id = Number(nodeEl.dataset.id);
    if (e.shiftKey || e.metaKey || e.ctrlKey) { select(id, true); return; }
    if (!ui.selected.has(id)) select(id);
    const moving = blocks.filter(b => ui.selected.has(b.id));
    gesture = {
      type: "drag", startX: e.clientX, startY: e.clientY, moved: false, id,
      origins: moving.map(b => ({ b, x: b.x, y: b.y })),
    };
    return;
  }

  if (edgeEl) {
    ui.edge = edgeEl.dataset.edge;
    ui.selected.clear();
    renderNodes(); renderEdges(); renderInspector();
    return;
  }

  if (spaceDown || e.button === 1) {
    e.preventDefault();
    gesture = { type: "pan", startX: e.clientX, startY: e.clientY, vx: view.x, vy: view.y, moved: false };
    els.canvas.classList.add("panning");
  } else {
    // Drag on empty canvas to select a box of nodes; Shift adds to the selection
    gesture = { type: "marquee", startX: e.clientX, startY: e.clientY, base: e.shiftKey ? new Set(ui.selected) : new Set(), moved: false };
  }
});

window.addEventListener("pointermove", e => {
  if (!gesture) return;
  const g = gesture;
  if (g.type === "connect") return moveConnect(e);
  const dx = e.clientX - g.startX, dy = e.clientY - g.startY;
  if (!g.moved && Math.hypot(dx, dy) < 3) return;

  if (g.type === "drag") {
    if (!g.moved) {
      pushUndo();
      g.moved = true;
      g.origins.forEach(o => nodeEls.get(o.b.id)?.classList.add("dragging"));
    }
    for (const o of g.origins) {
      o.b.x = Math.round((o.x + dx / view.k) / 4) * 4;
      o.b.y = Math.round((o.y + dy / view.k) / 4) * 4;
      nodeEls.get(o.b.id).style.transform = `translate(${o.b.x}px, ${o.b.y}px)`;
    }
    renderEdges();
  } else if (g.type === "pan") {
    g.moved = true;
    view.x = g.vx + dx;
    view.y = g.vy + dy;
    applyView();
  } else if (g.type === "marquee") {
    g.moved = true;
    const r = els.canvas.getBoundingClientRect();
    const box = $("marquee");
    const x1 = Math.min(e.clientX, g.startX), y1 = Math.min(e.clientY, g.startY);
    const x2 = Math.max(e.clientX, g.startX), y2 = Math.max(e.clientY, g.startY);
    Object.assign(box.style, { left: x1 - r.left + "px", top: y1 - r.top + "px", width: x2 - x1 + "px", height: y2 - y1 + "px" });
    box.hidden = false;
    const a = toWorld(x1, y1), b2 = toWorld(x2, y2);
    ui.selected = new Set(g.base);
    for (const b of visibleBlocks()) {
      if (b.x < b2.x && b.x + NODE_W > a.x && b.y < b2.y && b.y + nodeHeight(b) > a.y) ui.selected.add(b.id);
    }
    ui.edge = null;
    renderNodes(); renderEdges();
  }
});

window.addEventListener("pointerup", e => {
  if (!gesture) return;
  const g = gesture;
  gesture = null;
  els.canvas.classList.remove("panning");
  if (g.type === "connect") return endConnect(e, g);
  if (g.type === "drag") {
    g.origins.forEach(o => nodeEls.get(o.b.id)?.classList.remove("dragging"));
    if (g.moved) { scheduleLayoutSave(); }
    else if (ui.selected.size > 1) select(g.id);
  } else if (g.type === "pan" && !g.moved) {
    if (ui.selected.size || ui.edge) select(null);
  } else if (g.type === "marquee") {
    $("marquee").hidden = true;
    // A click on empty canvas (no box) clears the selection
    if (!g.moved && !e.shiftKey) select(null);
    else renderInspector();
  }
});

// Hold Space to pan by dragging
let spaceDown = false;
window.addEventListener("keydown", e => {
  if (e.code !== "Space" || e.repeat || e.target.closest?.("input, textarea, select, button, [contenteditable]") || promptEdit) return;
  e.preventDefault();
  spaceDown = true;
  els.canvas.classList.add("pan-ready");
});
window.addEventListener("keyup", e => {
  if (e.code !== "Space") return;
  spaceDown = false;
  els.canvas.classList.remove("pan-ready");
});
window.addEventListener("blur", () => { spaceDown = false; els.canvas.classList.remove("pan-ready"); });

els.canvas.addEventListener("dblclick", e => {
  const nodeEl = e.target.closest(".node");
  if (nodeEl && !e.target.closest(".port")) { openFromNode(byId(Number(nodeEl.dataset.id))); return; }
  if (e.target.closest(".node, .zoom, .banner")) return;
  const p = toWorld(e.clientX, e.clientY);
  openMenu({ clientX: e.clientX, clientY: e.clientY, world: { x: p.x - NODE_W / 2, y: p.y - 18 } });
});

els.canvas.addEventListener("wheel", e => {
  e.preventDefault();
  if (e.ctrlKey || e.metaKey) {
    zoomAt(view.k * Math.exp(-e.deltaY * 0.01), e.clientX, e.clientY);
  } else {
    view.x -= e.deltaX;
    view.y -= e.deltaY;
    applyView();
  }
}, { passive: false });

$("zoom").addEventListener("pointerdown", e => e.stopPropagation());
$("banner").addEventListener("pointerdown", e => e.stopPropagation());
$("zoom").addEventListener("click", e => {
  const btn = e.target.closest("button");
  if (!btn) return;
  const action = btn.dataset.zoom;
  if (action === "in") zoomAt(view.k * 1.2);
  if (action === "out") zoomAt(view.k / 1.2);
  if (action === "reset") zoomAt(1);
  if (action === "fit") fitView();
  if (action === "tidy") tidy();
});

// ---------- top bar ----------

$("save-btn").addEventListener("click", () => save());
$("toml-btn").addEventListener("click", () => togglePreview());
$("add-btn").addEventListener("click", e => {
  const r = e.currentTarget.getBoundingClientRect();
  openMenu({ clientX: r.right - 300, clientY: r.bottom + 6 });
});
$("issues-btn").addEventListener("click", e => {
  const pop = $("issues");
  if (!pop.hidden) { pop.hidden = true; return; }
  renderIssues();
  const r = e.currentTarget.getBoundingClientRect();
  pop.style.left = Math.max(12, r.right - 360) + "px";
  pop.style.top = r.bottom + 6 + "px";
  pop.hidden = false;
});
document.addEventListener("pointerdown", e => {
  if (!e.target.closest("#issues, #issues-btn")) $("issues").hidden = true;
  if (ui.menu && !e.target.closest("#menu, #add-btn")) closeMenu();
});

// ---------- keyboard ----------

window.addEventListener("keydown", e => {
  const mod = isMac ? e.metaKey : e.ctrlKey;
  const typing = e.target.closest?.("input, textarea, select, [contenteditable]");

  if (promptEdit) {
    if (mod && (e.key.toLowerCase() === "s" || e.key === "Enter")) { e.preventDefault(); savePromptEditor(); }
    else if (e.key === "Escape") { e.preventDefault(); closePromptEditor(); }
    return;
  }
  if (mod && e.key.toLowerCase() === "s") { e.preventDefault(); save(); return; }
  if (mod && e.key === "Enter") { e.preventDefault(); applyRunning(); return; }
  if (mod && e.key.toLowerCase() === "k") { e.preventDefault(); ui.menu ? closeMenu() : openMenu({ clientX: window.innerWidth / 2 - 150, clientY: 120, mode: "command" }); return; }
  if (typing) {
    if (e.key === "Escape") e.target.blur();
    return;
  }
  if (mod && e.key.toLowerCase() === "z") { e.preventDefault(); e.shiftKey ? redo() : undo(); return; }
  if (mod && e.key.toLowerCase() === "y") { e.preventDefault(); redo(); return; }
  if (mod && e.key.toLowerCase() === "d") { e.preventDefault(); duplicateSelected(); return; }
  if (mod && e.key.toLowerCase() === "c") { e.preventDefault(); copySelection(); return; }
  if (mod && e.key.toLowerCase() === "x") { e.preventDefault(); copySelection({ cut: true }); return; }
  if (mod && e.key.toLowerCase() === "v") { e.preventDefault(); pasteClipboard(); return; }
  if (mod && e.key.toLowerCase() === "a") { e.preventDefault(); ui.selected = new Set(visibleBlocks().map(b => b.id)); renderNodes(); renderEdges(); renderInspector(); return; }
  if (mod && (e.key === "=" || e.key === "+")) { e.preventDefault(); zoomAt(view.k * 1.2); return; }
  if (mod && e.key === "-") { e.preventDefault(); zoomAt(view.k / 1.2); return; }
  if (mod && e.key === "0") { e.preventDefault(); zoomAt(1); return; }
  if (mod || e.altKey) return;

  if (e.key === "Backspace" || e.key === "Delete") {
    if (ui.edge) {
      const edge = edges().find(x => x.id === ui.edge);
      if (edge) { pushUndo(); disconnect(edge); ui.edge = null; changed({ inspector: true }); }
    } else {
      removeBlocks(new Set(ui.selected));
    }
    e.preventDefault();
  } else if (e.key === "Escape") {
    select(null);
  } else if (e.key === "f" || e.key === "F") {
    fitView(true, ui.selected.size ? blocks.filter(b => ui.selected.has(b.id)) : undefined);
  } else if (e.key === "t" || e.key === "T") {
    togglePreview();
  } else if (e.key === "Enter" && ui.selected.size === 1) {
    openFromNode(byId([...ui.selected][0]));
  } else if (e.key === "a" || e.key === "A" || e.key === "/") {
    e.preventDefault();
    const r = els.canvas.getBoundingClientRect();
    openMenu({ clientX: r.left + r.width / 2 - 150, clientY: r.top + 80 });
  }
});

window.addEventListener("beforeunload", e => { if (anyDirty()) { e.preventDefault(); e.returnValue = ""; } });
window.addEventListener("resize", () => renderEdges());

// ---------- boot ----------

// library.js (loaded after this file) opens the first file
applyView();
