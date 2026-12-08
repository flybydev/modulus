/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

"use strict";

// The editor's graph model: ports, edges, history, mutations and copy and paste.

// ---------- graph ----------

// Ports: every node has an "@self" output when something in its file can reference it, and an
// input per reference field. Flow steps also have an "@in" input, a "next" output, and a
// "route:<i>" output per route. An edge joins an output port to an input port.

function hasSelfPort(b) {
  return SECTIONS.some(sec => fieldsOf(sec).some(f => isRefField(f) && targetsOf(f).includes(b.section)));
}

function edges() {
  const list = [];
  for (const b of blocks) {
    if (isHidden(b.section)) continue;
    for (const f of fieldsOf(b.section)) {
      if (!isRefField(f)) continue;
      refNames(b, f).forEach((name, i) => {
        const src = refTarget(f, name);
        if (src && !isHidden(src.section)) list.push({
          id: `${src.id}>${b.id}.${f.key}.${i}`, from: src, fromPort: "@self", to: b, toPort: f.key,
          field: f, index: i, kind: "ref",
        });
      });
    }
    if (b.section === "step") {
      nextEntries(b).forEach((entry, i) => {
        const dst = edgeTo(entry) && byName("step", edgeTo(entry));
        if (dst) list.push({ id: `${b.id}.next.${i}>${dst.id}`, from: b, fromPort: "next", to: dst, toPort: "@in", index: i, kind: "next",
                             label: edgeLabel(entry), cond: !!edgeLabel(entry) });
      });
      const onError = b.values.on_error;
      const errorDst = typeof onError === "string" && onError !== EXIT && byName("step", onError);
      if (errorDst) list.push({ id: `${b.id}.error>${errorDst.id}`, from: b, fromPort: "error", to: errorDst, toPort: "@in", kind: "error", label: "error" });
      stepRoutes(b).forEach((r, i) => {
        const dst = r.to !== EXIT && byName("step", r.to);
        if (dst) list.push({ id: `${b.id}.route.${i}>${dst.id}`, from: b, fromPort: `route:${i}`, to: dst, toPort: "@in", index: i, kind: "route", label: r.label });
      });
    }
  }
  markLoops(list);
  return list;
}

// Steps the flow's input goes to: [flow] start, or every step nothing leads to
function flowStarts() {
  const settings = byName("flow", "flow");
  const start = settings ? refNames(settings, fieldOf("flow", "start")) : [];
  if (start.length) return start;
  const targets = new Set([...blocks.filter(b => b.section === "step").flatMap(b => [...stepNext(b), ...stepRoutes(b).map(r => r.to), b.values.on_error]),
                           settings?.values.on_max_rounds]);
  return blocks.filter(b => b.section === "step" && !targets.has(b.name)).map(b => b.name);
}

// Flag the edges that close a loop (they lead back to a node that's still upstream), as the runtime
// does. In a deployment, wires into api, web and terminal nodes carry responses back, so they count as loops.
function markLoops(list) {
  if (KIND !== "flow" && KIND !== "deployment") return;
  const out = new Map();
  for (const e of list) {
    if (KIND === "deployment" && ["api", "web", "chat", "terminal"].includes(e.to.section)) { e.loop = true; continue; }
    if (!out.has(e.from.id)) out.set(e.from.id, []);
    out.get(e.from.id).push(e);
  }
  const state = new Map();   // id -> 1 on the current path, 2 done
  const visit = b => {
    state.set(b.id, 1);
    for (const e of out.get(b.id) || []) {
      const s = state.get(e.to.id);
      if (s === 1) e.loop = true;
      else if (!s) visit(e.to);
    }
    state.set(b.id, 2);
  };
  const roots = KIND === "flow" ? flowStarts().map(n => byName("step", n)).filter(Boolean) : blocks.filter(b => SOURCES.includes(b.section) && b.section !== "flow");
  for (const b of [...roots, ...visibleBlocks()]) if (!state.has(b.id)) visit(b);
}

function problems() {
  const out = [];
  for (const b of blocks) {
    for (const f of fieldsOf(b.section)) {
      if (f.nodeType && !f.show(b.values)) continue;
      const shown = !f.show || f.show(b.values);
      if (f.kind === "ref" || f.kind === "refs") {
        for (const name of refNames(b, f)) {
          if (!refTarget(f, name)) out.push({ id: b.id, text: `${keyOf(b)}: ${f.label || f.key} points to “${name}”, which doesn't exist` });
        }
        if (isRequired(f, b.values) && shown && !refNames(b, f).length) out.push({ id: b.id, text: `${keyOf(b)}: connect ${f.kind === "ref" ? `a ${f.to}` : "something"} to ${f.label || f.key}` });
      } else if (f.kind === "lib") {
        if (!shown) continue;
        const name = b.values[f.key];
        if (!name) out.push({ id: b.id, text: `${keyOf(b)}: choose ${f.lib === "agent" ? "an agent" : "a flow"}` });
        else if (!libraryHas(f.lib, name)) out.push({ id: b.id, text: `${keyOf(b)}: there's no ${f.lib} called “${name}”` });
      } else if (isRequired(f, b.values) && shown && (b.values[f.key] === undefined || b.values[f.key] === "")) {
        out.push({ id: b.id, text: `${keyOf(b)}: ${f.key} is required` });
      }
    }
    if (b.section === "step") {
      for (const name of stepNext(b)) if (!byName("step", name)) out.push({ id: b.id, text: `${keyOf(b)}: next points to a step “${name}” that doesn't exist` });
      for (const r of stepRoutes(b)) {
        if (r.to !== EXIT && !byName("step", r.to)) out.push({ id: b.id, text: `${keyOf(b)}: route “${r.label}” leads nowhere` });
      }
      if (stepRoutes(b).length === 1) out.push({ id: b.id, text: `${keyOf(b)}: add a second route to choose between, or use next` });
      const onError = b.values.on_error;
      if (typeof onError === "string" && onError !== EXIT && !byName("step", onError)) out.push({ id: b.id, text: `${keyOf(b)}: on_error points to a step “${onError}” that doesn't exist` });
      if (!isAgentStep(b) && stepTypeOf(b.values) !== FLOW_STEP && !nodeType(stepTypeOf(b.values))) out.push({ id: b.id, text: `${keyOf(b)}: there's no node type “${stepTypeOf(b.values)}”` });
    }
  }
  if (KIND === "flow" && blocks.some(b => b.section === "step") && !flowStarts().length) {
    out.push({ id: null, text: "Every step has another leading into it: mark one as the start" });
  }
  return out;
}

function uniqueName(section, base) {
  base = (base || section).replace(/[^A-Za-z0-9_-]/g, "_") || section;
  if (!nameTaken(section, base)) return base;
  for (let i = 2; ; i++) if (!nameTaken(section, `${base}_${i}`)) return `${base}_${i}`;
}

// ---------- history ----------

function snapshot() { return { blocks: clone(blocks), nextId }; }

function pushUndo(coalesceKey) {
  if (coalesceKey && coalesceKey === typingKey) return;
  typingKey = coalesceKey || null;
  undoStack.push(snapshot());
  if (undoStack.length > 200) undoStack.shift();
  redoStack.length = 0;
}

function restore(snap) {
  blocks = snap.blocks;
  nextId = snap.nextId;
  for (const id of [...ui.selected]) if (!byId(id)) ui.selected.delete(id);
  ui.edge = null;
  typingKey = null;
  changed({ inspector: true, layout: true });
}

function undo() { if (undoStack.length) { redoStack.push(snapshot()); restore(undoStack.pop()); } }
function redo() { if (redoStack.length) { undoStack.push(snapshot()); restore(redoStack.pop()); } }

// Call after any change to blocks. Re-renders what depends on them and refreshes the TOML preview.
function changed({ inspector = false, layout = false } = {}) {
  renderNodes();
  renderEdges();
  if (inspector) renderInspector();
  renderChrome();
  renderLibrary();
  schedulePreview();
  if (layout) scheduleLayoutSave();
}

// ---------- mutations ----------

// Single-table sections ([flow], [deployment]) may not be in the file yet: the inspector edits a
// stand-in block that joins the file on its first change
function settingsBlock(section) {
  return byName(section, section) || { id: -1, section, name: section, orig: null, values: {}, x: null, y: null, standIn: true };
}

function adopt(b) {
  if (!b.standIn) return;
  delete b.standIn;
  b.id = nextId++;
  blocks.push(b);
}

function setValue(b, key, value, coalesceKey) {
  pushUndo(coalesceKey);
  adopt(b);
  if (value === undefined) delete b.values[key];
  else b.values[key] = value;
  changed();
}

function renameBlock(b, name) {
  const old = b.name;
  if (old === name) return;
  for (const other of blocks) {
    for (const f of fieldsOf(other.section)) {
      if (!(f.kind === "ref" || f.kind === "refs") || !targetsOf(f).includes(b.section)) continue;
      const pre = f.prefix || "";
      const v = other.values[f.key];
      if (f.kind === "ref" && v === pre + old) other.values[f.key] = pre + name;
      if (f.kind === "refs" && Array.isArray(v)) other.values[f.key] = v.map(x => x === pre + old || x === old ? pre + name : x);
      if (f.kind === "refs" && f.scalar && v === old) other.values[f.key] = name;
    }
    if (b.section === "step" && other.section === "step") {
      if (stepNext(other).includes(old)) other.values.next = nextEntries(other).map(x => edgeTo(x) !== old ? x : typeof x === "string" ? name : { ...x, to: name });
      if (other.values.on_error === old) other.values.on_error = name;
      if (stepRoutes(other).some(r => r.to === old)) other.values.routes = stepRoutes(other).map(r => r.to === old ? { ...r, to: name } : r);
    }
  }
  b.name = name;
}

// Write a refs field; `scalar` fields stay a plain string while they hold one name
function writeRefs(b, field, list) {
  if (field.scalar && list.length <= 1) {
    if (list.length) b.values[field.key] = list[0]; else delete b.values[field.key];
  } else {
    b.values[field.key] = list;
  }
}

// Can output port `fromPort` of `from` be wired to input port `toPort` of `to`?
function canLink(from, fromPort, to, toPort) {
  if (from === to) return false;
  if (toPort === "@in") return to.section === "step" && from.section === "step" && fromPort !== "@self";
  const f = fieldOf(to.section, toPort);
  return fromPort === "@self" && !!f && isRefField(f) && targetsOf(f).includes(from.section);
}

// Wire an output to an input. Returns false if nothing changed.
function link(from, fromPort, to, toPort) {
  if (toPort === "@in") {
    if (fromPort === "next") {
      if (stepNext(from).includes(to.name)) return false;
      pushUndo();
      from.values.next = [...nextEntries(from), to.name];
    } else if (fromPort === "error") {
      if (from.values.on_error === to.name) return false;
      pushUndo();
      from.values.on_error = to.name;
    } else {
      const i = Number(fromPort.split(":")[1]);
      const routes = stepRoutes(from);
      if (!routes[i] || routes[i].to === to.name) return false;
      pushUndo();
      from.values.routes = routes.map((r, j) => j === i ? { ...r, to: to.name } : r);
    }
    changed({ inspector: ui.selected.has(from.id) });
    return true;
  }
  const field = fieldOf(to.section, toPort);
  const value = (field.prefix || "") + from.name;
  if (field.kind === "refs") {
    if (refNames(to, field).includes(from.name)) return false;
    pushUndo();
    writeRefs(to, field, [...refNames(to, field).map(n => (field.prefix || "") + n), value]);
  } else {
    if (to.values[field.key] === value) return false;
    pushUndo();
    to.values[field.key] = value;
  }
  changed({ inspector: ui.selected.has(to.id) });
  return true;
}

// Remove an edge (callers push the undo step)
function disconnect(e) {
  if (e.kind === "next") {
    e.from.values.next = nextEntries(e.from).filter((_, i) => i !== e.index);
  } else if (e.kind === "error") {
    delete e.from.values.on_error;
  } else if (e.kind === "route") {
    // A route always leads somewhere: unwired, it ends the flow
    e.from.values.routes = stepRoutes(e.from).map((r, i) => i === e.index ? { ...r, to: EXIT } : r);
  } else {
    const v = e.to.values[e.field.key];
    if (e.field.kind === "refs") writeRefs(e.to, e.field, (Array.isArray(v) ? v : [v]).filter((_, i) => i !== e.index));
    else delete e.to.values[e.field.key];
  }
}

function removeBlocks(ids) {
  ids = new Set([...ids].filter(id => id > 0));
  if (!ids.size) return;
  pushUndo();
  // Disconnect in reverse so the indexes of a node's remaining wires stay right
  for (const e of edges().reverse()) if (ids.has(e.from.id) !== ids.has(e.to.id)) {
    if (e.kind === "ref" ? !ids.has(e.to.id) : !ids.has(e.from.id)) disconnect(e);
  }
  const gone = new Set(blocks.filter(b => ids.has(b.id)).map(b => b.name));
  const settings = byName("flow", "flow");
  const start = settings && fieldOf("flow", "start");
  if (start) writeRefs(settings, start, refNames(settings, start).filter(n => !gone.has(n)));
  blocks = blocks.filter(b => !ids.has(b.id));
  ui.selected.clear();
  ui.edge = null;
  changed({ inspector: true, layout: true });
}

// Add a block. `connectFrom` ({node, dir, port}) is the port a wire was dragged from; `values`
// and `name` override the defaults (e.g. a step for a library agent).
function addBlock(section, at, connectFrom, { values: preset, name } = {}) {
  if (isSingle(section) && byName(section, section)) { select(byName(section, section).id); return; }
  pushUndo();
  at = freeSpot(at);
  let values = { ...SCHEMA[section].defaults(), ...(preset || {}) };
  // A node step names its type first, and has no agent
  if (section === "step" && stepTypeOf(values) !== AGENT_STEP) { delete values.agent; values = { type: values.type, ...values }; }
  // Pre-fill single references when there's exactly one sensible choice
  for (const f of fieldsOf(section)) {
    if (f.kind !== "ref" || !isRequired(f, values) || values[f.key]) continue;
    const options = blocks.filter(b => b.section === f.to);
    if (options.length === 1) values[f.key] = options[0].name;
  }
  const b = {
    id: nextId++, section, orig: null, values,
    name: isSingle(section) ? section : uniqueName(section, name),
    x: Math.round(at.x), y: Math.round(at.y),
  };
  blocks.push(b);
  if (connectFrom) {
    const { node, dir, port } = connectFrom;
    // link() records its own undo step; this addition already has one
    const quiet = fn => { const before = undoStack.length; fn(); undoStack.length = before; };
    if (dir === "out") {
      if (port === "@self") {
        const f = fieldsOf(section).find(f => isRefField(f) && targetsOf(f).includes(node.section));
        if (f) quiet(() => link(node, "@self", b, f.key));
      } else if (section === "step") {
        quiet(() => link(node, port, b, "@in"));
      }
    } else if (port === "@in") {
      if (section === "step") quiet(() => link(b, "next", node, "@in"));
    } else {
      quiet(() => link(b, "@self", node, port));
    }
  }
  ui.selected = new Set([b.id]);
  ui.edge = null;
  changed({ inspector: true, layout: true });
  if (!isSingle(section)) {
    const input = els.inspector.querySelector(".insp-name");
    input?.focus();
    input?.select();
  }
  return b;
}

// Nearest spot to `at` where a new node doesn't overlap an existing one
function freeSpot(at, height = 150) {
  const overlaps = (x, y) => blocks.some(b => b.x != null &&
    x < b.x + NODE_W + 24 && x + NODE_W + 24 > b.x && y < b.y + nodeHeight(b) + 24 && y + height + 24 > b.y);
  const candidates = [];
  for (let dy = -8; dy <= 8; dy++) for (let dx = -4; dx <= 4; dx++) candidates.push({ x: at.x + dx * (NODE_W + 40), y: at.y + dy * 60 });
  candidates.sort((a, b) => Math.hypot(a.x - at.x, a.y - at.y) - Math.hypot(b.x - at.x, b.y - at.y));
  return candidates.find(c => !overlaps(c.x, c.y)) || at;
}

// ---------- copy & paste ----------

// Copied nodes, with their positions relative to each other. Kept in localStorage too, so they
// can be pasted into another file (of the same kind) or another editor tab.
const CLIPBOARD_KEY = "modulus-editor:clipboard";
let clipboard = null;

function readClipboard() {
  try { return JSON.parse(localStorage.getItem(CLIPBOARD_KEY)) || clipboard; } catch (_) { return clipboard; }
}

// The selected nodes as a clipboard payload. Single-table sections ([agent], [flow]) stay behind:
// a file has exactly one of each.
function selectionPayload() {
  const picked = visibleBlocks().filter(b => ui.selected.has(b.id) && !isSingle(b.section));
  if (!picked.length) return null;
  const x0 = Math.min(...picked.map(b => b.x)), y0 = Math.min(...picked.map(b => b.y));
  return {
    kind: KIND, from: doc.file,
    blocks: picked.map(b => ({ section: b.section, name: b.name, values: clone(b.values), dx: b.x - x0, dy: b.y - y0 })),
  };
}

function copySelection({ cut = false } = {}) {
  const payload = selectionPayload();
  if (!payload) { toast(ui.selected.size ? "That can't be copied (a file has only one)" : "Select nodes to copy"); return; }
  clipboard = payload;
  try { localStorage.setItem(CLIPBOARD_KEY, JSON.stringify(payload)); } catch (_) { /* this tab only */ }
  const n = payload.blocks.length;
  if (cut) removeBlocks(new Set(visibleBlocks().filter(b => ui.selected.has(b.id) && !isSingle(b.section)).map(b => b.id)));
  toast(`${cut ? "Cut" : "Copied"} ${n} node${n > 1 ? "s" : ""}`);
}

// Where pasted nodes go: under the pointer if it's over the canvas, else the middle of the view
let pointerWorld = null;
els.canvas.addEventListener("pointermove", e => { pointerWorld = toWorld(e.clientX, e.clientY); });
els.canvas.addEventListener("pointerleave", () => { pointerWorld = null; });

function pasteClipboard() {
  const payload = readClipboard();
  if (!payload?.blocks?.length) { toast("Nothing to paste"); return; }
  if (payload.kind !== KIND) {
    toast(`Those nodes are from ${payload.kind === "agent" ? "an agent" : `a ${payload.kind}`}; paste them into one`, 3000);
    return;
  }
  const r = els.canvas.getBoundingClientRect();
  const at = pointerWorld || toWorld(r.left + r.width / 2 - NODE_W / 2, r.top + r.height / 3);
  insertBlocks(payload.blocks, at);
}

function duplicateSelected() {
  const payload = selectionPayload();
  if (!payload) return;
  const x0 = Math.min(...visibleBlocks().filter(b => ui.selected.has(b.id)).map(b => b.x));
  const y0 = Math.min(...visibleBlocks().filter(b => ui.selected.has(b.id)).map(b => b.y));
  insertBlocks(payload.blocks, { x: x0 + 32, y: y0 + 32 });
}

// Add copies of `items` ({section, name, values, dx, dy}) at `at`, as one undo step. Copies get
// free names; references between them follow the renames, references to nodes outside the copy
// are kept if this file has a node by that name and dropped otherwise.
function insertBlocks(items, at) {
  pushUndo();
  const renamed = new Map();   // "section.oldName" -> new name
  const added = [];
  for (const item of items) {
    const name = uniqueName(item.section, item.name);
    renamed.set(`${item.section}.${item.name}`, name);
    const b = { id: nextId++, section: item.section, name, orig: null, values: clone(item.values),
                x: Math.round(at.x + item.dx), y: Math.round(at.y + item.dy) };
    blocks.push(b);   // in place now, so later copies don't take its name
    added.push(b);
  }
  // A name a pasted reference points to: a renamed copy, an existing node, or nothing
  const resolve = (sections, name) => {
    for (const sec of sections) if (renamed.has(`${sec}.${name}`)) return renamed.get(`${sec}.${name}`);
    return sections.some(sec => blocks.some(o => o.section === sec && o.name === name && !added.includes(o))) ? name : null;
  };
  for (const b of added) {
    for (const f of fieldsOf(b.section)) {
      if (f.kind !== "ref" && f.kind !== "refs") continue;
      const pre = f.prefix || "";
      const names = refNames(b, f).map(n => resolve(targetsOf(f), n)).filter(Boolean);
      if (f.kind === "ref") { if (names.length) b.values[f.key] = pre + names[0]; else if (b.values[f.key] !== undefined) delete b.values[f.key]; }
      else if (b.values[f.key] !== undefined) writeRefs(b, f, names.map(n => pre + n));
    }
    if (b.section === "step") {
      if (b.values.next !== undefined) {
        b.values.next = nextEntries(b).map(x => {
          const to = edgeTo(x) && resolve(["step"], edgeTo(x));
          return !to ? null : typeof x === "string" ? to : { ...x, to };
        }).filter(Boolean);
      }
      if (typeof b.values.on_error === "string" && b.values.on_error !== EXIT) {
        const to = resolve(["step"], b.values.on_error);
        if (to) b.values.on_error = to; else delete b.values.on_error;
      }
      if (b.values.routes !== undefined) b.values.routes = stepRoutes(b).map(r => r.to === EXIT ? r : { ...r, to: resolve(["step"], r.to) || EXIT });
    }
  }
  ui.selected = new Set(added.map(b => b.id));
  ui.edge = null;
  changed({ inspector: true, layout: true });
  toast(`Pasted ${added.length} node${added.length > 1 ? "s" : ""}`);
}

