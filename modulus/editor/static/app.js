/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

"use strict";

// The file being edited is a node graph: see kinds.js for what each kind of file holds. These
// globals describe the current file's kind; useKind() switches them. Values that the parser
// doesn't know about are kept as "parameters" and round-trip untouched.

let KIND = "agent";
let SCHEMA = KIND_DEFS.agent.schema;
let SECTIONS = Object.keys(SCHEMA);
let COLUMNS = KIND_DEFS.agent.columns;

function useKind(kind) {
  KIND = kind;
  SCHEMA = KIND_DEFS[kind].schema;
  SECTIONS = Object.keys(SCHEMA);
  COLUMNS = KIND_DEFS[kind].columns || [];
}

const NODE_W = 256;
const COL_GAP = 104;
const ROW_GAP = 28;
const NAME_RE = /^[A-Za-z0-9_-]+$/;
const NUMBER_RE = /^[+-]?(\d[\d_]*)(\.\d[\d_]*)?([eE][+-]?\d+)?$/;
const isMac = /Mac|iPhone|iPad/.test(navigator.platform);

// ---------- state ----------

let doc = { kind: "project", name: "", file: "modulus.toml", mtime: 0, text: "", blocks: [] };
let blocks = [];               // {id, section, name, orig, values, x, y}
let nextId = 1;
let savedSig = "";
let diskIssues = [];
let preview = { text: "", issues: [] };
let fileError = null;

const view = { x: 0, y: 0, k: 1 };
const ui = { selected: new Set(), edge: null, previewOpen: false, banner: null, menu: null };
const undoStack = [];
const redoStack = [];
let typingKey = null;          // coalesces keystrokes in one field into one undo step

const $ = id => document.getElementById(id);
const els = {
  canvas: $("canvas"), world: $("world"), nodes: $("nodes"), edges: $("edges"),
  inspector: $("inspector"), toml: $("toml"), code: $("toml-code"),
};
const nodeEls = new Map();     // id -> element
const portCache = new Map();   // id -> {out: {x, y}, in: {field: {x, y}}}

// ---------- tiny DOM helper ----------

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style" && typeof v === "object") for (const [p, x] of Object.entries(v)) el.style.setProperty(p.replace(/[A-Z]/g, c => "-" + c.toLowerCase()), x);
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k in el && typeof v !== "string") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c == null || c === false) continue;
    el.append(c instanceof Node ? c : String(c));
  }
  return el;
}
const svgNS = "http://www.w3.org/2000/svg";
function s(tag, attrs) {
  const el = document.createElementNS(svgNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, v);
  return el;
}
const icon = d => { const el = s("svg", { viewBox: "0 0 16 16" }); el.append(s("path", { d })); return el; };
const ICON_X = "M4.5 4.5l7 7M11.5 4.5l-7 7";

// ---------- schema helpers ----------

// `required` can depend on the block's other values (memory.embedding only for vector memories)
function isRequired(f, values) { return typeof f.required === "function" ? f.required(values) : !!f.required; }
// The sections a ref field can point to
const targetsOf = f => Array.isArray(f.to) ? f.to : [f.to];
const isRefField = f => (f.kind === "ref" || f.kind === "refs") && !f.noPort;
const isSingle = section => !!SCHEMA[section]?.single;
const isHidden = section => !!SCHEMA[section]?.hidden;

// ---------- values ----------

const isNum = v => v !== null && typeof v === "object" && !Array.isArray(v) && "$toml" in v;
const typeColor = section => `var(--c-${KIND === "deployment" && section === "flow" ? "dflow" : section})`;
const keyOf = b => `${b.section}.${b.name}`;
const clone = v => JSON.parse(JSON.stringify(v));

function fieldsOf(section) { return SCHEMA[section]?.fields || []; }
function fieldOf(section, key) { return fieldsOf(section).find(f => f.key === key); }
function byName(section, name) { return blocks.find(b => b.section === section && b.name === name); }
function byId(id) { return blocks.find(b => b.id === id); }
// The block a ref field's name points to, in any of the sections it allows
function refTarget(f, name) {
  for (const sec of targetsOf(f)) { const b = byName(sec, name); if (b) return b; }
  return null;
}
// Blocks drawn on the canvas ([flow] and [deployment] settings live in the inspector instead)
const visibleBlocks = () => blocks.filter(b => !isHidden(b.section));
// Deployment node names are shared by every node section, since inputs refer to nodes by name alone
const nameScope = section => KIND === "deployment" ? SECTIONS.filter(sec => !isSingle(sec)) : [section];
const nameTaken = (section, name) => nameScope(section).some(sec => byName(sec, name));

// A step's `next` entries as in the file: step names, or { to, if = {...} } / { to, else = true }
const nextEntries = b => Array.isArray(b.values.next) ? b.values.next : b.values.next != null ? [b.values.next] : [];
const edgeTo = entry => typeof entry === "string" ? entry : entry && typeof entry === "object" && typeof entry.to === "string" ? entry.to : null;
const stepNext = b => nextEntries(b).map(edgeTo).filter(Boolean);
const isAgentStep = b => stepTypeOf(b.values) === AGENT_STEP;
const stepRoutes = b => (Array.isArray(b.values.routes) ? b.values.routes : []).filter(r => r && typeof r === "object");

// A short description of an edge's condition, for its label
function conditionText(c) {
  if (!c || typeof c !== "object") return "";
  const num = v => isNum(v) ? v.$toml : typeof v === "string" ? `"${v}"` : JSON.stringify(toEditable(v));
  const parts = [];
  if (c.contains != null) parts.push(`“${c.contains}”`);
  if (c.regex != null) parts.push(`/${c.regex}/`);
  if (c.json != null) {
    const op = c.op || (c.value !== undefined ? "==" : "exists");
    parts.push(op === "exists" ? `${c.json} exists` : `${c.json} ${op} ${num(c.value)}`);
  }
  if (c.function != null) parts.push(`${String(c.function).split(".").pop()}()`);
  const text = parts.join(" & ") || "?";
  return c.not === true ? `not ${text}` : text;
}
const edgeLabel = entry => typeof entry !== "object" || !entry ? "" : entry.else === true ? "else" : entry.if ? conditionText(entry.if) : "";

function refNames(b, field) {
  const v = b.values[field.key];
  const list = Array.isArray(v) ? (field.kind === "refs" ? v : []) : (typeof v === "string" && v ? [v] : []);
  return list.filter(x => typeof x === "string").map(x => field.prefix && x.startsWith(field.prefix) ? x.slice(field.prefix.length) : x);
}

function display(v) {
  if (v === undefined) return "";
  if (typeof v === "boolean") return String(v);
  if (isNum(v)) return v.$toml;
  if (typeof v === "string") return v.split("\n")[0] + (v.includes("\n") ? " …" : "");
  if (Array.isArray(v)) return v.length ? v.map(display).join(", ") : "[]";
  const entries = Object.entries(v);
  return entries.length ? "{ " + entries.map(([k, x]) => `${k}: ${display(x)}`).join(", ") + " }" : "{}";
}

// JSON editing of lists/dicts in "parameters": numbers become plain JSON numbers and back
function toEditable(v) {
  if (isNum(v)) { const n = Number(v.$toml.replace(/_/g, "")); return Number.isFinite(n) ? n : v.$toml; }
  if (Array.isArray(v)) return v.map(toEditable);
  if (v && typeof v === "object") return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, toEditable(x)]));
  return v;
}
function fromEditable(v) {
  if (typeof v === "number") return { $toml: String(v) };
  if (Array.isArray(v)) return v.map(fromEditable);
  if (v && typeof v === "object") return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, fromEditable(x)]));
  return v;
}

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

// ---------- loading & saving ----------

async function api(path, options = {}) {
  const res = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json" },
    body: options.body && JSON.stringify(options.body),
  });
  const data = await res.json().catch(() => ({}));
  return { ok: res.ok, status: res.status, data };
}

const payload = () => ({
  kind: doc.kind, name: doc.name,
  blocks: blocks.map(b => ({ section: b.section, name: b.name, values: b.values })),
  renames: blocks.filter(b => b.orig && b.orig !== b.name).map(b => ({ section: b.section, from: b.orig, to: b.name })),
});
const signature = () => JSON.stringify(payload());
const isDirty = () => !fileError && signature() !== savedSig;

function applyState(state, { fit = false } = {}) {
  const sameDoc = doc.kind === state.kind && doc.name === state.name;
  useKind(state.kind);
  doc = state;
  fileError = state.error || null;
  diskIssues = state.issues || [];
  preview = { text: state.text, issues: diskIssues };

  // Keep ids (and with them selection) stable across reloads of the same file
  const previous = sameDoc ? new Map(blocks.map(b => [keyOf(b), b])) : new Map();
  const layout = state.layout || {};
  blocks = (state.blocks || []).map(raw => {
    const key = `${raw.section}.${raw.name}`;
    const old = previous.get(key);
    const pos = old && old.x != null ? [old.x, old.y] : layout[key];
    return {
      id: old ? old.id : nextId++, section: raw.section, name: raw.name, orig: raw.name,
      values: raw.values, x: pos ? pos[0] : null, y: pos ? pos[1] : null,
    };
  });
  const ids = new Set(blocks.map(b => b.id));
  for (const id of [...ui.selected]) if (!ids.has(id)) ui.selected.delete(id);
  savedSig = signature();

  renderNodes();
  placeUnpositioned();
  renderNodes();
  renderEdges();
  renderInspector();
  renderChrome();
  renderPreview();
  if (fit) fitView(false);
}

async function load(opts) {
  const { ok, data } = await api(`/api/doc?kind=${doc.kind}&name=${encodeURIComponent(doc.name)}`);
  if (ok) applyState(data, opts);
}

async function save(force = false) {
  if (!isDirty() && !force) return true;
  const { ok, status, data } = await api("/api/save", { method: "POST", body: { ...payload(), mtime: doc.mtime, force } });
  if (status === 409) {
    showBanner(`${doc.file} changed on disk since you opened it.`, [
      ["Overwrite", () => save(true)],
      ["Discard mine", () => { hideBanner(); load(); }],
    ]);
    return false;
  }
  if (!ok) { toast(`Couldn't save ${doc.file}`); return false; }
  hideBanner();
  applyState(data);
  scheduleLayoutSave();
  toast(data.issues?.length ? `Saved with ${data.issues.length} issue${data.issues.length > 1 ? "s" : ""}` : "Saved");
  refreshLibrary();
  return true;
}

let previewTimer = null;
let previewSeq = 0;
function schedulePreview() {
  clearTimeout(previewTimer);
  if (!isDirty()) {
    preview = { text: doc.text, issues: diskIssues };
    renderPreview();
    renderChrome();
    return;
  }
  const at = `${doc.kind}/${doc.name}`;
  previewTimer = setTimeout(async () => {
    const seq = ++previewSeq;
    const { ok, data } = await api("/api/preview", { method: "POST", body: payload() });
    if (!ok || seq !== previewSeq || at !== `${doc.kind}/${doc.name}`) return;
    preview = data;
    renderPreview();
    renderChrome();
  }, 120);
}

let layoutTimer = null;
function scheduleLayoutSave() {
  clearTimeout(layoutTimer);
  const { kind, name } = doc;
  const layout = {};
  for (const b of blocks) if (b.x != null) layout[keyOf(b)] = [Math.round(b.x), Math.round(b.y)];
  layoutTimer = setTimeout(() => api("/api/layout", { method: "PUT", body: { kind, name, layout } }), 400);
}

// ---------- layout ----------

function columnOf(section) { return COLUMNS.findIndex(c => c.includes(section)); }

// Agent files place each section in its own column. Flows and deployments are laid out by where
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
      const missing = !exit && !byName("step", r.to);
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
      : typeof onError === "string" ? h("span", { class: "row-val" + (byName("step", onError) ? "" : " missing") }, retries + "→ " + onError)
      : h("span", { class: "row-val dim" }, retries + "fail"),
    outPort("error", "var(--c-error)")));
}

function buildNode(b) {
  const nodeStep = b.section === "step" && !isAgentStep(b);
  const el = h("div", { class: "node" + (b.section === "step" ? " step" : "") + (nodeStep ? " node-step" : ""), "data-id": b.id,
                        style: { "--tc": nodeStep ? "var(--c-node)" : typeColor(b.section) } });
  const head = h("div", { class: "node-head" },
    h("span", { class: "node-kind", title: nodeStep ? nodeType(stepTypeOf(b.values))?.description || "" : null },
      nodeStep ? stepTypeOf(b.values) : b.section),
    h("span", { class: "node-name", title: b.name }, isSingle(b.section) ? (b.section === "agent" ? doc.name : "") : b.name),
  );
  if (b.section === "step") {
    head.prepend(h("span", { class: "port in", "data-dir": "in", "data-port": "@in", style: { "--pc": typeColor("step") } }));
    if (flowStarts().includes(b.name)) head.append(h("span", { class: "pill start", title: "Gets the flow's input" }, "▶ start"));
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
  if (b.section === "step") stepRows(b, body);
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
  empty.querySelector(".empty-hint").textContent = KIND === "flow" ? "Double-click anywhere, or press A, to place an agent."
    : KIND === "deployment" ? "Double-click anywhere, or press A, to add a flow, an API endpoint or a chat page."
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

// ---------- inspector ----------

function select(id, additive = false) {
  if (additive) ui.selected.has(id) ? ui.selected.delete(id) : ui.selected.add(id);
  else ui.selected = new Set(id == null ? [] : [id]);
  ui.edge = null;
  typingKey = null;
  renderNodes();
  renderEdges();
  renderInspector();
  renderPreview();
}

function focusNode(id) {
  const b = byId(id);
  if (!b) return;
  const r = els.canvas.getBoundingClientRect();
  const k = view.k < 0.6 ? 0.9 : view.k;
  animateView({ k, x: r.width / 2 - (b.x + NODE_W / 2) * k, y: r.height / 2 - (b.y + nodeHeight(b) / 2) * k });
}

function renderInspector() {
  const panel = els.inspector;
  let b = ui.selected.size === 1 ? byId([...ui.selected][0]) : null;
  // With nothing selected, a flow or deployment shows its settings
  panel.classList.remove("edge-insp");
  if (!b && ui.edge && KIND === "flow") {
    const e = edges().find(x => x.id === ui.edge);
    if (e) { renderEdgeInspector(panel, e); return; }
  }
  const settings = !b && !ui.selected.size && !ui.edge && !fileError && SECTIONS.find(sec => isHidden(sec));
  if (settings) b = settingsBlock(settings);
  panel.hidden = !b;
  if (!b) { panel.replaceChildren(); return; }
  const scroll = panel.scrollTop;
  panel.replaceChildren();
  panel.style.setProperty("--tc", typeColor(b.section));

  if (isHidden(b.section)) {
    panel.append(h("div", { class: "insp-head" },
      h("div", { class: "insp-kind" }, h("span", {}, KIND_DEFS[KIND].label), h("em", {}, doc.file)),
      h("div", { class: "insp-title-big" }, SCHEMA[b.section].title || b.section),
      h("div", { class: "hint" }, KIND === "flow"
        ? "Place agents from the library, or nodes (HTTP, functions, templates) with A, then drag from a step's next or route port to the step it hands its answer to. Click a wire to give it a condition. Steps with routes choose one path; a route can loop back to an earlier step or end the flow. Drag from on error to handle a step's failures."
        : "Add flows and connect them to inputs and outputs. An API, web or terminal node sends each request to the node its output is wired to, and responds with what comes back into its response port. Run it with modulus run."),
    ));
  } else {
    const nameInput = h("input", {
      class: "insp-name", value: isSingle(b.section) ? (b.section === "agent" ? doc.name : b.section) : b.name, spellcheck: false,
      readOnly: isSingle(b.section), "aria-label": "Block name",
      title: b.section === "agent" ? "Rename the agent from the library" : null,
    });
    const note = h("div", { class: "insp-note", hidden: true });
    nameInput.addEventListener("input", () => {
      const name = nameInput.value.trim();
      const clash = name !== b.name && nameTaken(b.section, name);
      const bad = !name || /[.\s\[\]"']/.test(name) || clash || ((b.section === "tool" || KIND !== "agent") && !NAME_RE.test(name));
      nameInput.classList.toggle("invalid", !!bad);
      note.hidden = !bad;
      note.textContent = !name ? "A name is required." : clash ? `Another node is already called “${name}”.` : "Use letters, digits, - and _ only.";
      if (bad) return;
      pushUndo(`name:${b.id}`);
      renameBlock(b, name);
      changed();
    });
    nameInput.addEventListener("blur", () => { if (nameInput.classList.contains("invalid")) { nameInput.value = b.name; nameInput.classList.remove("invalid"); note.hidden = true; } });
    nameInput.addEventListener("keydown", e => { if (e.key === "Enter") nameInput.blur(); });

    panel.append(h("div", { class: "insp-head" },
      h("div", { class: "insp-kind" }, h("span", {}, b.section), h("em", {}, SCHEMA[b.section].desc)),
      nameInput, note,
    ));
  }

  if (b.section === "step") panel.append(startSwitch(b));

  // Fields of another node type share keys with this one's (a step's type decides which apply)
  const schemaFields = fieldsOf(b.section).filter(f => f.nodeType ? f.show(b.values) : !f.show || f.show(b.values) || b.values[f.key] !== undefined);
  const main = schemaFields.filter(f => !f.group);
  if (main.length) {
    const sec = h("div", { class: "insp-section" });
    for (const f of main) { const el = fieldEditor(b, f); if (el) sec.append(el); }
    panel.append(sec);
  }
  const errors = schemaFields.filter(f => f.group === "errors");
  if (errors.length) {
    const sec = h("div", { class: "insp-section" }, h("div", { class: "insp-title" }, "When it fails"));
    for (const f of errors) { const el = fieldEditor(b, f); if (el) sec.append(el); }
    panel.append(sec);
  }

  const known = new Set(fieldsOf(b.section).map(f => f.key));
  const extra = Object.keys(b.values).filter(k => !known.has(k));
  const params = h("div", { class: "insp-section params" }, h("div", { class: "insp-title" }, b.section === "vars" ? "Values" : "Parameters"));
  for (const k of extra) params.append(fieldEditor(b, { key: k, kind: guessKind(b.values[k]), extra: true }));
  params.append(addParamRow(b));
  panel.append(params);

  if (!isSingle(b.section)) {
    panel.append(h("div", { class: "insp-foot" },
      h("button", { class: "btn", type: "button", onclick: duplicateSelected }, "Duplicate"),
      h("button", { class: "btn danger", type: "button", onclick: () => removeBlocks(new Set([b.id])) }, "Delete"),
    ));
  } else if (b.section === "vars" && !b.standIn) {
    panel.append(h("div", { class: "insp-foot" },
      h("button", { class: "btn danger", type: "button", onclick: () => removeBlocks(new Set([b.id])) }, "Remove [vars]"),
    ));
  }
  panel.scrollTop = scroll;
}

// "Start here": whether the flow's input goes to this step
function startSwitch(b) {
  const settings = settingsBlock("flow");
  const field = fieldOf("flow", "start");
  const explicit = refNames(settings, field);
  const on = explicit.includes(b.name);
  const implicit = !explicit.length && flowStarts().includes(b.name);
  const wrap = h("div", { class: "insp-section" });
  const row = h("div", { class: "field inline" });
  const label = h("div", { class: "field-label" }, h("span", {}, "start here"));
  label.style.flex = "1";
  row.append(label, h("button", {
    class: "switch" + (on || implicit ? " on" : ""), type: "button", role: "switch", "aria-checked": String(on || implicit), "aria-label": "start here",
    onclick: () => {
      pushUndo();
      adopt(settings);
      // Turning on an implicit start pins it, so the other implicit starts stay as they were
      const base = explicit.length ? explicit : flowStarts();
      writeRefs(settings, field, on || implicit ? base.filter(n => n !== b.name) : [...base, b.name]);
      changed({ inspector: true });
    },
  }));
  wrap.append(row, h("div", { class: "hint" }, implicit
    ? "Gets the flow's input, because no step leads to it."
    : on ? "Gets the flow's input." : "Turn on to send the flow's input here (needed when every step is part of a loop)."));
  return wrap;
}

function guessKind(v) {
  if (typeof v === "boolean") return "bool";
  if (isNum(v)) return "number";
  if (typeof v === "string") return v.includes("\n") || v.length > 60 ? "text" : "string";
  return "json";
}

function labelFor(b, f) {
  const set = b.values[f.key] !== undefined;
  const label = h("div", { class: "field-label" }, h("span", {}, f.key));
  if (isRequired(f, b.values) && !f.extra) label.append(h("span", { class: "req" }, "required"));
  else if (set) {
    label.append(h("button", {
      class: "unset", type: "button", title: f.extra ? "Remove parameter" : "Remove from file",
      onclick: () => { setValue(b, f.key, undefined); renderInspector(); },
    }, "remove"));
  }
  return label;
}

function fieldEditor(b, f) {
  const v = b.values[f.key];
  const required = isRequired(f, b.values);
  const wrap = h("div", { class: "field" });
  const coalesce = `${b.id}:${f.key}`;

  switch (f.kind) {
    case "string":
    case "number": {
      wrap.append(labelFor(b, f));
      const input = h("input", {
        class: "input", spellcheck: false, placeholder: f.placeholder || "",
        value: v === undefined ? "" : isNum(v) ? v.$toml : typeof v === "string" ? v : display(v),
        inputMode: f.kind === "number" ? "decimal" : null,
      });
      input.addEventListener("input", () => {
        const raw = input.value;
        if (f.kind === "number") {
          const t = raw.trim();
          const ok = !t || NUMBER_RE.test(t);
          input.classList.toggle("invalid", !ok);
          if (!ok) return;
          setValue(b, f.key, t ? { $toml: t } : (required ? { $toml: "0" } : undefined), coalesce);
        } else {
          setValue(b, f.key, raw === "" && !required && !f.extra ? undefined : raw, coalesce);
        }
      });
      wrap.append(input);
      if (f.function_path) {
        // Under the field, the file it names, with a link that opens it; kept current as the path is typed
        let link = functionLink(v);
        if (link) wrap.append(link);
        input.addEventListener("input", () => {
          const next = functionLink(input.value);
          if (link && next) link.replaceWith(next);
          else if (link) link.remove();
          else if (next) input.after(next);
          link = next;
        });
      }
      if (f.hint) wrap.append(h("div", { class: "hint" }, f.hint));
      break;
    }
    case "text": {
      wrap.append(labelFor(b, f));
      const ta = h("textarea", { class: "textarea", spellcheck: false, placeholder: f.placeholder || "", rows: 3 });
      ta.value = typeof v === "string" ? v : "";
      const fit = () => { ta.style.height = "auto"; ta.style.height = Math.min(320, ta.scrollHeight + 2) + "px"; };
      ta.addEventListener("input", () => { setValue(b, f.key, ta.value === "" && !required && !f.extra ? undefined : ta.value, coalesce); fit(); });
      requestAnimationFrame(fit);
      wrap.append(ta);
      if (f.hint) wrap.append(h("div", { class: "hint" }, f.hint));
      break;
    }
    case "bool": {
      wrap.classList.add("inline");
      // Unset switches show the parser's default (memory.persist is on unless turned off)
      const on = v === undefined ? !!f.default : v === true;
      const sw = h("button", {
        class: "switch" + (on ? " on" : ""), type: "button", role: "switch", "aria-checked": String(on), "aria-label": f.key,
        onclick: () => { setValue(b, f.key, !on); renderInspector(); },
      });
      const label = labelFor(b, f);
      label.style.flex = "1";
      label.style.marginRight = "10px";
      wrap.append(label, sw);
      break;
    }
    case "enum": {
      wrap.append(labelFor(b, f));
      const options = f.options.includes(v) || v === undefined ? f.options : [...f.options, v];
      const choose = o => {
        pushUndo();
        b.values[f.key] = o;
        // Drop references and empty fields the new choice hides (memory.embedding when switching
        // to conversation, tool.memory when switching to function): they'd only fail verify
        for (const g of fieldsOf(b.section)) {
          if (g.show && !g.show(b.values) && (g.kind === "ref" || b.values[g.key] === "")) delete b.values[g.key];
        }
        changed({ inspector: true });
      };
      if (f.dropdown) {
        const sel = h("select", { class: "select" },
          v === undefined ? h("option", { value: "", disabled: true, selected: true }, `Choose a ${f.key}…`) : null,
          options.map(o => h("option", { value: o, selected: o === v }, o)));
        sel.addEventListener("change", () => choose(sel.value));
        wrap.append(sel);
      } else {
        wrap.append(h("div", { class: "segmented" }, options.map(o => h("button", {
          type: "button", class: o === v ? "on" : "", onclick: () => choose(o),
        }, o))));
      }
      if (f.hint) wrap.append(h("div", { class: "hint" }, f.hint));
      break;
    }
    case "ref": {
      wrap.append(labelFor(b, f));
      const name = refNames(b, f)[0] || "";
      const choices = blocks.filter(o => o.section === f.to);
      const missing = name && !byName(f.to, name);
      const sel = h("select", { class: "select" + (missing ? " missing" : "") },
        h("option", { value: "" }, required ? `Choose a ${f.to}…` : "None"),
        choices.map(o => h("option", { value: o.name, selected: o.name === name }, o.name)),
        missing ? h("option", { value: name, selected: true }, `${name} (missing)`) : null,
      );
      sel.addEventListener("change", () => {
        setValue(b, f.key, sel.value ? (f.prefix || "") + sel.value : (required ? "" : undefined));
        renderInspector();
      });
      wrap.append(sel);
      if (!choices.length) wrap.append(h("div", { class: "hint" }, `No ${f.to} blocks yet. Drag from this node's ${f.key} port to create one.`));
      break;
    }
    case "refs": wrap.append(labelFor(b, f), refsEditor(b, f)); if (f.hint) wrap.append(h("div", { class: "hint" }, f.hint)); break;
    case "lib": wrap.append(labelFor(b, f), libEditor(b, f)); break;
    case "steptype": wrap.append(h("div", { class: "field-label" }, h("span", {}, "runs")), stepTypeEditor(b)); break;
    case "onerror": wrap.append(h("div", { class: "field-label" }, h("span", {}, "then")), onErrorEditor(b)); break;
    case "prompt": wrap.append(labelFor(b, f), promptField(b, f)); break;
    case "next": {
      if (stepRoutes(b).length) return null;
      wrap.append(labelFor(b, f), nextEditor(b));
      wrap.append(h("div", { class: "hint" }, "Every step listed gets this step's answer, unless its edge has a condition that doesn't hold. Click a step (or its wire) to set a condition. Leave empty to make this the flow's output."));
      wrap.append(h("button", { class: "add-link", type: "button", onclick: () => addRoute(b) }, "+ Choose between paths instead (routes)"));
      break;
    }
    case "routes": {
      if (!stepRoutes(b).length) return null;
      wrap.append(labelFor(b, f), routesEditor(b));
      break;
    }
    case "dict": wrap.append(labelFor(b, f), dictEditor(b, f)); break;
    default: {
      wrap.append(labelFor(b, f));
      const ta = h("textarea", { class: "textarea", spellcheck: false, rows: 2 });
      ta.value = v === undefined ? "" : JSON.stringify(toEditable(v));
      if (f.kind === "list") ta.placeholder = '["docs/*.md"]';
      const note = f.hint ? `${f.hint}. JSON` : "JSON";
      const hint = h("div", { class: "hint" }, note);
      ta.addEventListener("input", () => {
        try {
          const value = ta.value.trim() === "" && !f.extra ? undefined : fromEditable(JSON.parse(ta.value));
          if (f.kind === "list" && value !== undefined && !Array.isArray(value)) throw new Error("not a list");
          setValue(b, f.key, value, coalesce);
          hint.className = "hint"; hint.textContent = note;
        } catch (_) { hint.className = "hint bad"; hint.textContent = f.kind === "list" ? "Not a valid JSON list yet" : "Not valid JSON yet"; }
      });
      wrap.append(ta, hint);
    }
  }
  return wrap;
}

function refsEditor(b, f) {
  const names = refNames(b, f);
  const box = h("div", { class: "chips", style: { "--tc": typeColor(targetsOf(f)[0]) } });
  const write = list => {
    pushUndo();
    adopt(b);
    writeRefs(b, f, list.map(n => (f.prefix || "") + n));
    changed({ inspector: true });
  };
  let dragFrom = null;

  names.forEach((n, i) => {
    const row = h("div", { class: "chip-row" + (refTarget(f, n) ? "" : " missing"), draggable: f.ordered && names.length > 1 ? "true" : null },
      f.ordered ? h("span", { class: "idx" }, i + 1) : h("span", { class: "dot" }),
      h("span", { class: "label", title: n }, n),
      h("button", { class: "icon-btn", type: "button", title: "Remove", onclick: () => write(names.filter((_, j) => j !== i)) }, icon(ICON_X)),
    );
    if (f.ordered) {
      row.addEventListener("dragstart", e => { dragFrom = i; e.dataTransfer.effectAllowed = "move"; });
      row.addEventListener("dragover", e => {
        e.preventDefault();
        const after = e.offsetY > row.offsetHeight / 2;
        row.classList.toggle("drop-before", !after);
        row.classList.toggle("drop-after", after);
      });
      row.addEventListener("dragleave", () => row.classList.remove("drop-before", "drop-after"));
      row.addEventListener("drop", e => {
        e.preventDefault();
        if (dragFrom == null) return;
        let to = i + (e.offsetY > row.offsetHeight / 2 ? 1 : 0);
        const list = [...names];
        const [moved] = list.splice(dragFrom, 1);
        if (dragFrom < to) to--;
        list.splice(to, 0, moved);
        write(list);
      });
    }
    box.append(row);
  });

  const remaining = blocks.filter(o => targetsOf(f).includes(o.section) && o !== b && !names.includes(o.name));
  const what = targetsOf(f).length > 1 ? "node" : f.to;
  if (remaining.length) {
    const sel = h("select", { class: "select" },
      h("option", { value: "" }, `Add ${what}…`),
      remaining.map(o => h("option", { value: o.name }, o.name)),
    );
    sel.addEventListener("change", () => sel.value && write([...names, sel.value]));
    box.append(sel);
  } else if (!names.length) {
    box.append(h("div", { class: "hint" }, `No ${what}s to choose from yet.`));
  }
  if (f.ordered && names.length > 1) box.append(h("div", { class: "hint" }, "Runs top to bottom. Drag to reorder."));
  return box;
}

// A step's `next` list. Entries keep their conditions; clicking one opens its edge.
function nextEditor(b) {
  const entries = nextEntries(b);
  const box = h("div", { class: "chips", style: { "--tc": typeColor("step") } });
  const write = list => { pushUndo(); b.values.next = list; changed({ inspector: true }); };
  entries.forEach((entry, i) => {
    const to = edgeTo(entry);
    const label = edgeLabel(entry);
    const dst = to && byName("step", to);
    box.append(h("div", { class: "chip-row" + (dst ? "" : " missing") },
      h("span", { class: "dot" }),
      h("button", { class: "label link", type: "button", title: "Edit this edge's condition",
                    onclick: () => { if (dst) selectEdge(`${b.id}.next.${i}>${dst.id}`); } },
        to || "?", label ? h("span", { class: "detail" }, ` if ${label}`.replace(" if else", " otherwise")) : null),
      h("button", { class: "icon-btn", type: "button", title: "Remove", onclick: () => write(entries.filter((_, j) => j !== i)) }, icon(ICON_X)),
    ));
  });
  const remaining = blocks.filter(o => o.section === "step" && o !== b && !stepNext(b).includes(o.name));
  if (remaining.length) {
    const sel = h("select", { class: "select" }, h("option", { value: "" }, "Add step…"), remaining.map(o => h("option", { value: o.name }, o.name)));
    sel.addEventListener("change", () => sel.value && write([...entries, sel.value]));
    box.append(sel);
  }
  return box;
}

function selectEdge(id) {
  ui.selected.clear();
  ui.edge = id;
  typingKey = null;
  renderNodes(); renderEdges(); renderInspector();
}

// ---------- edge inspector ----------

const CONDITION_OPS = ["==", "!=", ">", ">=", "<", "<=", "contains", "in", "exists"];

// A typed value from a text box: numbers and true/false as such, [..] as a JSON list, else text
function parseValue(text) {
  const t = text.trim();
  if (NUMBER_RE.test(t)) return { $toml: t };
  if (t === "true" || t === "false") return t === "true";
  if (t.startsWith("[")) { try { return fromEditable(JSON.parse(t)); } catch (_) { /* text */ } }
  return text;
}
const valueText = v => v === undefined ? "" : isNum(v) ? v.$toml : typeof v === "string" ? v : JSON.stringify(toEditable(v));

function renderEdgeInspector(panel, e) {
  panel.hidden = false;
  panel.replaceChildren();
  panel.classList.add("edge-insp");
  panel.style.setProperty("--tc", e.kind === "error" ? "var(--c-error)" : typeColor("step"));
  const what = e.kind === "error" ? "error edge" : e.kind === "route" ? "route" : "edge";
  panel.append(h("div", { class: "insp-head" },
    h("div", { class: "insp-kind" }, h("span", {}, what), h("em", {}, doc.file)),
    h("div", { class: "insp-title-big" }, `${e.from.name} → ${e.to.name}`)));
  const sec = h("div", { class: "insp-section" });
  panel.append(sec);
  const remove = h("div", { class: "insp-foot" }, h("button", { class: "btn danger", type: "button", onclick: () => {
    pushUndo(); disconnect(e); ui.edge = null; changed({ inspector: true });
  } }, "Remove"));

  if (e.kind === "error") {
    sec.append(h("div", { class: "hint" }, `When ${e.from.name} fails (after its retries), ${e.to.name} gets the error instead of the flow failing. It's sent as “Error from ${e.from.name}”.`));
    panel.append(remove);
    return;
  }
  if (e.kind === "route") {
    sec.append(h("div", { class: "hint" }, `Route “${e.label}” of ${e.from.name}. Routes are edited with the step.`),
      h("button", { class: "btn", type: "button", onclick: () => select(e.from.id) }, `Edit ${e.from.name}'s routes`));
    return;
  }

  const entries = nextEntries(e.from);
  const entry = entries[e.index];
  const cond = typeof entry === "object" && entry && entry.if && typeof entry.if === "object" ? entry.if : null;
  const mode = typeof entry === "object" && entry?.else === true ? "else" : cond ? "if" : "always";
  const write = (next, coalesce) => {
    pushUndo(coalesce);
    const list = [...nextEntries(e.from)];
    list[e.index] = next;
    e.from.values.next = list;
    changed();
  };
  // Read the condition as it is now: several fields edit it without re-rendering the panel
  const currentCond = () => {
    const x = nextEntries(e.from)[e.index];
    return x && typeof x === "object" && x.if && typeof x.if === "object" ? x.if : {};
  };
  const writeCond = (key, value, coalesce) => {
    const c = { ...currentCond() };
    if (value === undefined || value === "") delete c[key]; else c[key] = value;
    if (key === "json" && value === undefined) { delete c.op; delete c.value; }
    write({ to: e.to.name, if: c }, coalesce);
  };

  const modeField = h("div", { class: "field" }, h("div", { class: "field-label" }, h("span", {}, "taken")),
    h("div", { class: "segmented" }, [["always", "always"], ["if", "if…"], ["else", "otherwise"]].map(([m, label]) => h("button", {
      type: "button", class: m === mode ? "on" : "",
      onclick: () => {
        if (m === mode) return;
        write(m === "always" ? e.to.name : m === "else" ? { to: e.to.name, else: true } : { to: e.to.name, if: {} });
        renderInspector();
      },
    }, label))));
  sec.append(modeField);

  if (mode === "always") sec.append(h("div", { class: "hint" }, `${e.to.name} always gets ${e.from.name}'s answer.`));
  if (mode === "else") sec.append(h("div", { class: "hint" }, `Taken when none of ${e.from.name}'s “if” edges are.`));
  if (mode === "if") {
    const text = (key, placeholder, hint) => {
      const input = h("input", { class: "input", spellcheck: false, placeholder, value: cond?.[key] ?? "" });
      input.addEventListener("input", () => writeCond(key, input.value === "" ? undefined : input.value, `${e.id}:${key}`));
      return h("div", { class: "field" }, h("div", { class: "field-label" }, h("span", {}, key)), input, hint ? h("div", { class: "hint" }, hint) : null);
    };
    sec.append(h("div", { class: "hint" }, "Taken when the answer passes every test you fill in."));
    sec.append(text("contains", "APPROVED", "The answer contains this (any case)"));
    sec.append(text("regex", "^yes\\b", "The answer matches this regular expression"));

    const json = h("input", { class: "input", spellcheck: false, placeholder: "risk", value: cond?.json ?? "" });
    const op = h("select", { class: "select" }, CONDITION_OPS.map(o => h("option", { value: o, selected: o === (cond?.op || (cond?.value !== undefined ? "==" : "exists")) }, o)));
    const value = h("input", { class: "input", spellcheck: false, placeholder: "0.8", value: valueText(cond?.value) });
    json.addEventListener("input", () => writeCond("json", json.value || undefined, `${e.id}:json`));
    op.addEventListener("change", () => {
      const c = { ...currentCond(), json: json.value, op: op.value };
      if (op.value === "exists") delete c.value;
      write({ to: e.to.name, if: c });
      renderInspector();
    });
    value.addEventListener("input", () => writeCond("value", value.value === "" ? undefined : parseValue(value.value), `${e.id}:value`));
    sec.append(h("div", { class: "field" }, h("div", { class: "field-label" }, h("span", {}, "json field")),
      h("div", { class: "cond-grid" }, json, op, value),
      h("div", { class: "hint" }, "Reads the answer as JSON (also inside ```json fences): a dotted path like verdict or items.0.score")));
    sec.append(text("function", "functions/checks.urgent", "A Python function given the answer; taken when it returns something truthy"));

    const negate = cond?.not === true;
    sec.append(h("div", { class: "field inline" },
      Object.assign(h("div", { class: "field-label" }, h("span", {}, "not")), { style: "flex:1" }),
      h("button", { class: "switch" + (negate ? " on" : ""), type: "button", role: "switch", "aria-checked": String(negate), "aria-label": "not",
                    onclick: () => { writeCond("not", negate ? undefined : true); renderInspector(); } })));
    const empty = !cond || !["contains", "regex", "json", "function"].some(k => cond[k] !== undefined && cond[k] !== "");
    if (empty) sec.append(h("div", { class: "hint bad" }, "Fill in at least one test."));
  }
  panel.append(remove);
}

// ---------- prompt editor ----------

// An agent's prompt is inline text, or "@file:<path>" to load it from a file in the project.
// The editor edits either: a file is saved straight to disk, inline text with the agent's file.

const promptFile = v => typeof v === "string" && v.startsWith("@file:") ? v.slice(6).trim() : null;
const promptFiles = new Map();   // path -> {text, exists, mtime}, for previews
let promptEdit = null;           // {b, file, mtime, original}

async function readPromptFile(path) {
  const { ok, data } = await api(`/api/file?path=${encodeURIComponent(path)}`);
  if (!ok) return null;
  promptFiles.set(path, data);
  return data;
}

// Prompts live in files: an agent's prompt is "@file:<path>", normally prompts/<agent>.prompt.
// The inspector shows a preview, and the editor writes the file; for an agent without one yet,
// saving creates prompts/<agent>.prompt and points the agent at it.
const promptTarget = b => promptFile(b.values.prompt) || `prompts/${doc.name}.prompt`;

function promptField(b, f) {
  const v = b.values[f.key];
  const file = promptFile(v);
  const inline = !file && typeof v === "string" && v ? v : null;
  if (file && !promptFiles.has(file)) {
    readPromptFile(file).then(data => { if (data && ui.selected.has(b.id)) renderInspector(); });
  }
  const loaded = file ? promptFiles.get(file) : null;
  const text = file ? loaded?.text : inline;
  // No prompt yet (or its file is missing or empty): say so, with a button that opens the editor
  if (!text && !(file && !loaded)) {
    const why = !file ? "No prompt yet." : !loaded.exists ? "Its file doesn't exist yet." : "Its file is empty.";
    return h("div", {},
      h("div", { class: "prompt-none" },
        h("span", {}, why),
        h("button", { class: "btn", type: "button", onclick: () => openPromptEditor(b) }, "Write prompt")),
      h("div", { class: "prompt-source" }, h("span", {}, `Saved to ${promptTarget(b)}`)),
    );
  }
  const preview = h("button", { class: "prompt-preview" + (text ? "" : " empty"), type: "button", onclick: () => openPromptEditor(b) },
    text ? text.split("\n").slice(0, 8).join("\n") : "Loading…");
  return h("div", {},
    preview,
    h("div", { class: "prompt-source" },
      h("span", {}, file || (inline ? `inline; saving moves it to ${promptTarget(b)}` : promptTarget(b))),
      h("button", { class: "add-link", type: "button", onclick: () => openPromptEditor(b) }, file || inline ? "Edit" : "Write")),
  );
}

// The prompt editor. It edits the agent's prompt file; saving writes the file and, when the
// agent didn't use that file yet, points the agent at it and saves the agent.
async function openPromptEditor(b) {
  if (!b || b.section !== "agent") return;
  const file = promptTarget(b);
  const data = await readPromptFile(file);
  if (!data) { toast(`Can't open ${file} here`, 3000); return; }
  const linked = promptFile(b.values.prompt) === file;
  const inline = !promptFile(b.values.prompt) && typeof b.values.prompt === "string" ? b.values.prompt : "";
  openFileEditor({
    title: `Prompt · ${doc.name}`, file, data, what: "the prompt", text: linked || !inline ? data.text : inline,
    onSaved: async () => {
      if (linked) { toast(`Saved ${file}`); return; }
      // Point the agent at its prompt file, and save the agent so the reference is on disk too
      setValue(b, "prompt", `@file:${file}`);
      if (await save()) toast(`Saved ${file} and ${doc.file}`);
    },
  });
}

// A function field ("functions/web.search") names a .py file and a function in it, the way
// load_function reads it: dots before the last one are folders too
function functionSource(v) {
  if (typeof v !== "string") return null;
  const at = v.lastIndexOf(".");
  if (at <= 0 || at === v.length - 1) return null;
  return { file: v.slice(0, at).replace(/\./g, "/") + ".py", fn: v.slice(at + 1) };
}

// The link under a function field, to its file
function functionLink(v) {
  const src = functionSource(v);
  if (!src) return null;
  return h("div", { class: "prompt-source" },
    h("span", { title: src.file }, src.file),
    h("button", { class: "add-link", type: "button", onclick: () => openFunctionEditor(v) }, "Open file"));
}

async function openFunctionEditor(v) {
  const src = functionSource(v);
  if (!src) return;
  const data = await readPromptFile(src.file);
  if (!data) { toast(`Can't open ${src.file} here`, 3000); return; }
  // A new file starts with the function, so there's something to fill in
  const text = data.exists ? data.text : `def ${src.fn}(input: str) -> str:\n    return input\n`;
  const def = text.split("\n").findIndex(line => new RegExp(`^\\s*(async\\s+)?def\\s+${src.fn}\\b`).test(line));
  openFileEditor({
    title: `Function · ${src.fn}`, file: src.file, data, text, what: src.file, code: true, line: Math.max(def, 0),
    onSaved: async () => {
      toast(`Saved ${src.file}`);
      // modulus verify checks the function is there; show what it says now
      const { ok, data: state } = await api(`/api/doc?kind=${doc.kind}&name=${encodeURIComponent(doc.name)}`);
      if (ok && !state.error) { diskIssues = state.issues || []; schedulePreview(); }
      refreshLibrary();
    },
  });
}

// The file editor: a dialog that edits one text file in the project and writes it on save.
// `code` turns off spellcheck and wrapping, and makes Tab and Enter indent; `line` is where to start.
function openFileEditor({ title, file, data, text, what, code = false, line = 0, onSaved }) {
  promptEdit = { file, mtime: data.mtime, original: text, what, onSaved };
  $("prompt-title").textContent = title;
  $("prompt-source").textContent = data.exists ? file : `${file} (created when you save)`;
  $("prompt-note").hidden = true;
  const ta = $("prompt-text");
  ta.classList.toggle("code", code);
  ta.spellcheck = !code;
  ta.setAttribute("aria-label", code ? "Code" : "Prompt");
  ta.value = text;
  updatePromptMeta();
  $("prompt-editor").hidden = false;
  ta.focus();
  const at = text.split("\n").slice(0, line).reduce((n, l) => n + l.length + 1, 0);
  ta.setSelectionRange(at, at);
  ta.scrollTop = line ? Math.max(0, line - 3) * parseFloat(getComputedStyle(ta).lineHeight) : 0;
}

// Tab and Enter in a code file: indent with four spaces, and keep (or after a ":", deepen) the indent
function codeKeydown(e) {
  const ta = e.target;
  if (!ta.classList.contains("code") || e.isComposing || e.metaKey || e.ctrlKey || e.altKey) return;
  const { selectionStart: start, value } = ta;
  const lineStart = value.lastIndexOf("\n", start - 1) + 1;
  if (e.key === "Tab" && !e.shiftKey) {
    e.preventDefault();
    insertText(ta, " ".repeat(4 - ((start - lineStart) % 4)));
  } else if (e.key === "Tab" && e.shiftKey) {
    e.preventDefault();
    const spaces = value.slice(lineStart).match(/^ {1,4}/)?.[0].length || 0;
    if (!spaces) return;
    ta.setSelectionRange(lineStart, lineStart + spaces);
    insertText(ta, "");
    const at = Math.max(lineStart, start - spaces);
    ta.setSelectionRange(at, at);
  } else if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    const before = value.slice(lineStart, start);
    const indent = before.match(/^\s*/)[0] + (/:\s*$/.test(before) ? "    " : "");
    insertText(ta, "\n" + indent);
  }
}

// Typed into the textarea the browser's way, so ⌘Z undoes it
function insertText(ta, text) {
  if (!document.execCommand("insertText", false, text)) ta.setRangeText(text, ta.selectionStart, ta.selectionEnd, "end");
  ta.dispatchEvent(new Event("input"));
}

function updatePromptMeta() {
  const text = $("prompt-text").value;
  const lines = text ? text.split("\n").length : 0;
  const changed = promptEdit && text !== promptEdit.original;
  $("prompt-meta").textContent = `${lines} line${lines === 1 ? "" : "s"} · ${text.length} characters${changed ? " · edited" : ""}`;
}

function closePromptEditor(force = false) {
  if (!promptEdit) return;
  if (!force && $("prompt-text").value !== promptEdit.original && !confirm(`Discard your changes to ${promptEdit.what}?`)) return;
  promptEdit = null;
  $("prompt-editor").hidden = true;
  els.canvas.focus({ preventScroll: true });
}

async function savePromptEditor(overwrite = false) {
  if (!promptEdit) return;
  const { file, mtime, onSaved } = promptEdit;
  const text = $("prompt-text").value;
  const { ok, status, data } = await api("/api/file", { method: "POST", body: { path: file, text, mtime, force: overwrite } });
  if (status === 409) {
    const note = $("prompt-note");
    note.replaceChildren(`${file} changed on disk since you opened it. `,
      h("button", { class: "link", type: "button", onclick: () => savePromptEditor(true) }, "Overwrite it"));
    note.hidden = false;
    return;
  }
  if (!ok) { toast(data.error || `Couldn't save ${file}`, 3000); return; }
  promptFiles.set(file, data);
  closePromptEditor(true);
  await onSaved();
  renderInspector();
}

// A step's agent or a flow node's flow: a name from the library, and a way to open it
// What a step runs: an agent, or a node type. Switching drops the settings of the old type.
function stepTypeEditor(b) {
  const current = stepTypeOf(b.values);
  const known = current === AGENT_STEP || current === FLOW_STEP || nodeType(current);
  const sel = h("select", { class: "select" + (known ? "" : " missing") },
    h("option", { value: AGENT_STEP, selected: current === AGENT_STEP }, "An agent"),
    h("option", { value: FLOW_STEP, selected: current === FLOW_STEP }, "Another flow"),
    h("optgroup", { label: "Nodes" }, nodeTypes().map(t => h("option", { value: t.name, selected: t.name === current },
      `${t.label || t.name}${t.builtin ? "" : ` (${t.source})`}`))),
    known ? null : h("option", { value: current, selected: true }, `${current} (missing)`),
  );
  sel.addEventListener("change", () => {
    pushUndo();
    const type = sel.value;
    for (const f of fieldsOf("step")) if (f.nodeType && f.nodeType !== type && b.values[f.key] !== undefined && !(nodeType(type)?.fields || []).some(g => g.key === f.key)) delete b.values[f.key];
    if (type !== FLOW_STEP) { delete b.values.flow; delete b.values.input; }
    if (type === AGENT_STEP) { delete b.values.type; b.values.agent = b.values.agent || ""; }
    else { b.values.type = type; delete b.values.agent; }
    if (type === FLOW_STEP) b.values.flow = b.values.flow || "";
    changed({ inspector: true });
  });
  const t = nodeType(current);
  const hint = current === FLOW_STEP ? "Runs another flow of the project; its answer is this step's answer" : t?.description;
  return h("div", {}, sel, hint ? h("div", { class: "hint" }, hint) : null);
}

// Where a step's error goes once its retries are used up
function onErrorEditor(b) {
  const value = b.values.on_error;
  const others = blocks.filter(o => o.section === "step" && o !== b);
  const sel = h("select", { class: "select" + (typeof value === "string" && value !== EXIT && !byName("step", value) ? " missing" : "") },
    h("option", { value: "", selected: value === undefined }, "Fail the flow (the request gets the error)"),
    h("option", { value: EXIT, selected: value === EXIT }, "End the flow, answering with the error"),
    h("optgroup", { label: "Send the error to a step" }, others.map(o => h("option", { value: o.name, selected: o.name === value }, o.name))),
  );
  sel.addEventListener("change", () => { setValue(b, "on_error", sel.value || undefined); renderInspector(); });
  return h("div", {}, sel, h("div", { class: "hint" }, "Or drag from the step's on error port to the step that should handle it."));
}

function libEditor(b, f) {
  const name = b.values[f.key] || "";
  const items = libraryList(f.lib);
  const missing = name && !items.some(i => i.name === name);
  const sel = h("select", { class: "select" + (missing ? " missing" : "") },
    h("option", { value: "" }, `Choose ${f.lib === "agent" ? "an agent" : "a flow"}…`),
    items.map(i => h("option", { value: i.name, selected: i.name === name }, i.name)),
    missing ? h("option", { value: name, selected: true }, `${name} (missing)`) : null,
    h("option", { value: "@new" }, `New ${f.lib}…`),
  );
  sel.addEventListener("change", async () => {
    let value = sel.value;
    if (value === "@new") {
      value = await createFile(f.lib, { open: false });
      if (!value) { renderInspector(); return; }
    }
    pushUndo();
    const old = b.values[f.key];
    b.values[f.key] = value;
    // A node named after what it runs follows it to the new choice
    if (old && (b.name === old || b.name.startsWith(old + "_")) && !nameTaken(b.section, value)) renameBlock(b, value);
    changed({ inspector: true });
  });
  const item = libraryItem(f.lib, name);
  return h("div", { class: "lib-field" },
    h("div", { class: "lib-pick" }, sel,
      h("button", { class: "btn", type: "button", disabled: !item, onclick: () => openDoc(f.lib, name, { from: true }) }, "Open")),
    item?.description ? h("div", { class: "hint" }, item.description) : null,
    f.lib === "agent" && item ? h("div", { class: "hint mono" }, [item.model, ...(item.tools || [])].filter(Boolean).join(" · ")) : null,
  );
}

function addRoute(b) {
  pushUndo();
  const next = stepNext(b);
  // Existing next steps become the first routes, so no wires are lost
  const routes = next.map(n => ({ label: n, to: n }));
  for (const label of ["done", "retry"]) {
    if (routes.length < 2 && !routes.some(r => r.label === label)) routes.push({ label, to: EXIT });
  }
  delete b.values.next;
  b.values.routes = routes;
  changed({ inspector: true });
}

function writeRoutes(b, routes, coalesce) {
  pushUndo(coalesce);
  if (routes.length) b.values.routes = routes;
  else { delete b.values.routes; b.values.next = []; }
  changed(coalesce ? {} : { inspector: true });
}

function routesEditor(b) {
  const box = h("div", { class: "routes" });
  const routes = stepRoutes(b);
  const steps = blocks.filter(o => o.section === "step" && o !== b);
  const clean = r => Object.fromEntries(Object.entries(r).filter(([k, v]) => k === "label" || k === "to" || (v !== "" && v != null)));
  const update = (i, key, value, coalesce) => writeRoutes(b, routes.map((r, j) => j === i ? clean({ ...r, [key]: value }) : r), coalesce);

  routes.forEach((r, i) => {
    const label = h("input", { class: "input route-name", value: r.label || "", spellcheck: false, placeholder: "label" });
    label.addEventListener("input", () => {
      const v = label.value.trim();
      const ok = NAME_RE.test(v) && !routes.some((o, j) => j !== i && o.label?.toLowerCase() === v.toLowerCase());
      label.classList.toggle("invalid", !ok);
      if (ok) update(i, "label", v, `${b.id}:route:${i}:label`);
    });
    const target = h("select", { class: "select" },
      h("option", { value: EXIT, selected: r.to === EXIT }, "⏎ End the flow"),
      steps.map(o => h("option", { value: o.name, selected: o.name === r.to }, `→ ${o.name}`)),
      r.to !== EXIT && !byName("step", r.to) ? h("option", { value: r.to, selected: true }, `${r.to} (missing)`) : null,
    );
    target.addEventListener("change", () => update(i, "to", target.value));
    const when = h("textarea", { class: "textarea", rows: 2, spellcheck: true, placeholder: "When should this path be taken? The agent reads this to decide." });
    when.value = r.when || "";
    when.addEventListener("input", () => update(i, "when", when.value, `${b.id}:route:${i}:when`));
    const contains = h("input", { class: "input", value: r.contains || "", spellcheck: false, placeholder: "contains (optional)" });
    contains.addEventListener("input", () => update(i, "contains", contains.value, `${b.id}:route:${i}:contains`));
    const regex = h("input", { class: "input", value: r.regex || "", spellcheck: false, placeholder: "regex (optional)" });
    regex.addEventListener("input", () => {
      let ok = true;
      try { new RegExp(regex.value); } catch (_) { ok = false; }
      regex.classList.toggle("invalid", !ok);
      if (ok) update(i, "regex", regex.value, `${b.id}:route:${i}:regex`);
    });
    box.append(h("div", { class: "route-card" },
      h("div", { class: "route-top" }, label, target,
        h("button", { class: "icon-btn", type: "button", title: "Remove route", onclick: () => writeRoutes(b, routes.filter((_, j) => j !== i)) }, icon(ICON_X))),
      when,
      h("div", { class: "route-match" }, contains, regex),
    ));
  });
  box.append(h("button", {
    class: "add-link", type: "button",
    onclick: () => {
      let label = "route", n = 2;
      while (routes.some(r => r.label === label)) label = `route_${n++}`;
      writeRoutes(b, [...routes, { label, to: EXIT }]);
    },
  }, "+ Add route"));
  box.append(h("div", { class: "hint" }, "One route is taken after each answer: the first whose contains/regex matches the answer, otherwise the one the agent picks from the descriptions, otherwise the first route without a contains/regex."));
  return box;
}

function dictEditor(b, f) {
  const value = b.values[f.key] && typeof b.values[f.key] === "object" && !isNum(b.values[f.key]) ? b.values[f.key] : {};
  const box = h("div", {});
  const grid = h("div", { class: "kv" });
  const entries = Object.entries(value);
  const write = list => setValue(b, f.key, Object.fromEntries(list), `${b.id}:${f.key}`);

  entries.forEach(([k, v], i) => {
    const kIn = h("input", { class: "input", value: k, spellcheck: false, placeholder: "name" });
    const vIn = h("input", { class: "input", value: typeof v === "string" ? v : display(v), spellcheck: false, placeholder: "string" });
    kIn.addEventListener("input", () => {
      const key = kIn.value.trim();
      const ok = key && !entries.some(([other], j) => j !== i && other === key);
      kIn.classList.toggle("invalid", !ok);
      if (ok) { entries[i] = [key, entries[i][1]]; write(entries); }
    });
    vIn.addEventListener("input", () => { entries[i] = [entries[i][0], vIn.value]; write(entries); });
    grid.append(kIn, vIn, h("button", {
      class: "icon-btn", type: "button", title: "Remove field",
      onclick: () => { write(entries.filter((_, j) => j !== i)); renderInspector(); },
    }, icon(ICON_X)));
  });
  box.append(grid);
  box.append(h("button", {
    class: "add-link", type: "button",
    onclick: () => {
      let key = "field", n = 2;
      while (key in value) key = `field_${n++}`;
      write([...entries, [key, "string"]]);
      renderInspector();
      const inputs = els.inspector.querySelectorAll(".kv .input");
      inputs[inputs.length - 2]?.select();
    },
  }, "+ Add field"));
  return box;
}

function addParamRow(b) {
  const key = h("input", { class: "input", placeholder: "key", spellcheck: false });
  const kind = h("select", { class: "select" }, ["text", "number", "bool", "list"].map(k => h("option", { value: k }, k)));
  const add = () => {
    const k = key.value.trim();
    if (!k || !/^[A-Za-z0-9_-]+$/.test(k) || k in b.values) { key.classList.add("invalid"); key.focus(); return; }
    const initial = { text: "", number: { $toml: "0" }, bool: false, list: [] }[kind.value];
    setValue(b, k, initial);
    renderInspector();
    const fields = els.inspector.querySelectorAll(".params .field");
    fields[fields.length - 1]?.querySelector("input, textarea, button")?.focus();
  };
  key.addEventListener("input", () => key.classList.remove("invalid"));
  key.addEventListener("keydown", e => { if (e.key === "Enter") add(); });
  return h("div", { class: "add-param" }, key, kind, h("button", { class: "btn", type: "button", onclick: add }, "Add"));
}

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
