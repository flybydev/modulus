"use strict";

// Every [section.name] block in modulus.toml is a node. Reference fields (llm.provider,
// agent.tools, task.flow, ...) are input ports, and every node has one output port that other
// blocks can reference it through. Values that the parser doesn't know about are kept as
// "parameters" and round-trip untouched.

const SCHEMA = {
  provider: {
    desc: "API access for models",
    fields: [
      { key: "type", kind: "enum", options: ["openai", "anthropic", "ollama"], required: true },
      { key: "api_key", kind: "string", placeholder: "@env:OPENAI_API_KEY", hint: "Use @env:NAME or @var:NAME to keep secrets out of the file" },
      { key: "base_url", kind: "string", placeholder: "http://localhost:11434", show: v => v.type === "ollama" },
    ],
    defaults: () => ({ type: "openai", api_key: "@env:OPENAI_API_KEY" }),
  },
  llm: {
    desc: "A model and its parameters",
    fields: [
      { key: "provider", kind: "ref", to: "provider", required: true },
      { key: "model", kind: "string", required: true, placeholder: "gpt-4o" },
      { key: "temperature", kind: "number", placeholder: "0.7" },
      { key: "max_tokens", kind: "number", placeholder: "1024" },
    ],
    defaults: () => ({ provider: "", model: "" }),
  },
  embedding: {
    desc: "An embedding model",
    fields: [
      { key: "provider", kind: "ref", to: "provider", required: true },
      { key: "model", kind: "string", required: true, placeholder: "text-embedding-3-small" },
    ],
    defaults: () => ({ provider: "", model: "" }),
  },
  memory: {
    desc: "Notes or conversation history",
    fields: [
      { key: "type", kind: "enum", options: ["local", "conversation"], required: true },
      { key: "embedding", kind: "ref", to: "embedding", required: isVectorMemory, show: isVectorMemory },
      { key: "top_k", kind: "number", placeholder: "4", show: isVectorMemory, hint: "How many notes to recall per request" },
      { key: "min_score", kind: "number", placeholder: "0.3", show: isVectorMemory, hint: "Skip notes less similar than this (0 to 1)" },
      { key: "sources", kind: "list", show: isVectorMemory, hint: "Files to load into memory at startup, e.g. [\"docs/*.md\"]" },
      { key: "read_only", kind: "bool", show: isVectorMemory },
      { key: "persist", kind: "bool", default: true, show: isVectorMemory },
      { key: "path", kind: "string", placeholder: ".modulus/memory/<name>", show: isVectorMemory },
      { key: "namespace", kind: "string", placeholder: "main", show: isVectorMemory },
      { key: "max_items", kind: "number", placeholder: "5000", show: isVectorMemory },
      { key: "max_turns", kind: "number", placeholder: "20", show: v => v.type === "conversation", hint: "Turns of history the agent sees" },
      { key: "ttl_minutes", kind: "number", placeholder: "60", show: v => v.type === "conversation", hint: "Forget sessions idle this long" },
    ],
    defaults: () => ({ type: "local", embedding: "" }),
  },
  tool: {
    desc: "A Python function or API",
    fields: [
      { key: "type", kind: "enum", options: ["function", "api", "vector_lookup", "memory_write"], required: true },
      { key: "function", kind: "string", placeholder: "functions/file.fn", show: v => v.type === "function", hint: "Path to the .py file without the extension, then the function name" },
      { key: "description", kind: "text", placeholder: "Overrides the docstring" },
      { key: "memory", kind: "ref", to: "memory", required: usesMemory, show: usesMemory },
    ],
    defaults: () => ({ type: "function", function: "functions/" }),
  },
  agent: {
    desc: "A prompt, an LLM and tools",
    fields: [
      { key: "llm", kind: "ref", to: "llm", required: true },
      { key: "tools", kind: "refs", to: "tool", required: true },
      { key: "memory", kind: "refs", to: "memory", scalar: true },
      { key: "remember", kind: "enum", options: ["exchanges", "none"], show: v => agentMemories(v).some(isVectorMemory), hint: "exchanges: save each request and answer to the agent's vector memories (the default)" },
      { key: "prompt", kind: "text", required: true, placeholder: "@file:prompts/agent.prompt", hint: "Inline text, or @file:path to load it from a file" },
      { key: "max_tool_iterations", kind: "number", placeholder: "5" },
    ],
    defaults: () => ({ prompt: "", llm: "", tools: [] }),
  },
  task: {
    desc: "A flow of agents with a schema",
    fields: [
      { key: "flow", kind: "refs", to: "agent", ordered: true, required: true },
      { key: "description", kind: "text", placeholder: "What this task does" },
      { key: "input_schema", kind: "dict", required: true },
      { key: "output_schema", kind: "dict", required: true },
      { key: "output_intermediate", kind: "bool" },
    ],
    defaults: () => ({ description: "", flow: [], input_schema: { message: "string" }, output_schema: { reply: "string" } }),
  },
  deployment: {
    desc: "Serves tasks over HTTP",
    fields: [
      { key: "expose", kind: "refs", to: "task", prefix: "task.", required: true },
      { key: "runtime", kind: "enum", options: ["fastapi"], required: true },
      { key: "port", kind: "number", required: true, placeholder: "8080" },
    ],
    defaults: () => ({ runtime: "fastapi", expose: [], port: { $toml: "8080" } }),
  },
  vars: {
    desc: "Values for @var: references",
    fields: [],
    defaults: () => ({}),
  },
};
const SECTIONS = Object.keys(SCHEMA);
// Tools sit beside LLMs rather than between them and the agents, so no wire runs behind a node.
// Memory gets its own column so its wires to tools (vector_lookup) and agents run left to right.
const COLUMNS = [["provider", "vars"], ["embedding"], ["memory"], ["llm", "tool"], ["agent"], ["task"], ["deployment"]];
const NODE_W = 256;
const COL_GAP = 104;
const ROW_GAP = 28;
const NAME_RE = /^[A-Za-z0-9_-]+$/;
const NUMBER_RE = /^[+-]?(\d[\d_]*)(\.\d[\d_]*)?([eE][+-]?\d+)?$/;
const isMac = /Mac|iPhone|iPad/.test(navigator.platform);

// ---------- state ----------

let doc = { file: "modulus.toml", directory: "", mtime: 0, text: "", blocks: [] };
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

function isVectorMemory(v) { return !!v && v.type !== "conversation"; }
function usesMemory(v) { return v.type === "vector_lookup" || v.type === "memory_write"; }
// The memory blocks an agent references (memory can be one name or a list)
function agentMemories(v) {
  const list = Array.isArray(v.memory) ? v.memory : typeof v.memory === "string" ? [v.memory] : [];
  return list.map(n => byName("memory", n)?.values).filter(Boolean);
}
// `required` can depend on the block's other values (memory.embedding only for vector memories)
function isRequired(f, values) { return typeof f.required === "function" ? f.required(values) : !!f.required; }

// ---------- values ----------

const isNum = v => v !== null && typeof v === "object" && !Array.isArray(v) && "$toml" in v;
const typeColor = section => `var(--c-${section})`;
const keyOf = b => `${b.section}.${b.name}`;
const clone = v => JSON.parse(JSON.stringify(v));

function fieldsOf(section) { return SCHEMA[section]?.fields || []; }
function fieldOf(section, key) { return fieldsOf(section).find(f => f.key === key); }
function byName(section, name) { return blocks.find(b => b.section === section && b.name === name); }
function byId(id) { return blocks.find(b => b.id === id); }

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

function edges() {
  const list = [];
  for (const b of blocks) {
    for (const f of fieldsOf(b.section)) {
      if (f.kind !== "ref" && f.kind !== "refs") continue;
      refNames(b, f).forEach((name, i) => {
        const src = byName(f.to, name);
        if (src) list.push({ id: `${src.id}>${b.id}.${f.key}.${i}`, from: src, to: b, field: f, name, index: i });
      });
    }
  }
  return list;
}

function problems() {
  const out = [];
  for (const b of blocks) {
    for (const f of fieldsOf(b.section)) {
      if ((f.kind === "ref" || f.kind === "refs")) {
        for (const name of refNames(b, f)) {
          if (!byName(f.to, name)) out.push({ id: b.id, text: `${keyOf(b)}: ${f.key} points to a ${f.to} named “${name}” that doesn't exist` });
        }
        if (isRequired(f, b.values) && f.kind === "ref" && !refNames(b, f).length) out.push({ id: b.id, text: `${keyOf(b)}: connect a ${f.to} to ${f.key}` });
      } else if (isRequired(f, b.values) && (!f.show || f.show(b.values)) && (b.values[f.key] === undefined || b.values[f.key] === "")) {
        out.push({ id: b.id, text: `${keyOf(b)}: ${f.key} is required` });
      }
    }
  }
  return out;
}

function uniqueName(section, base) {
  base = (base || section).replace(/[^A-Za-z0-9_-]/g, "_") || section;
  if (!byName(section, base)) return base;
  for (let i = 2; ; i++) if (!byName(section, `${base}_${i}`)) return `${base}_${i}`;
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
  if (chat.open && !isLive()) renderChat();
  renderNodes();
  renderEdges();
  if (inspector) renderInspector();
  renderChrome();
  schedulePreview();
  if (layout) scheduleLayoutSave();
}

// ---------- mutations ----------

function setValue(b, key, value, coalesceKey) {
  pushUndo(coalesceKey);
  if (value === undefined) delete b.values[key];
  else b.values[key] = value;
  changed();
}

function renameBlock(b, name) {
  const old = b.name;
  if (old === name) return;
  for (const other of blocks) {
    for (const f of fieldsOf(other.section)) {
      if (f.to !== b.section) continue;
      const pre = f.prefix || "";
      const v = other.values[f.key];
      if (f.kind === "ref" && v === pre + old) other.values[f.key] = pre + name;
      if (f.kind === "refs" && Array.isArray(v)) other.values[f.key] = v.map(x => x === pre + old || x === old ? pre + name : x);
      if (f.kind === "refs" && f.scalar && v === old) other.values[f.key] = name;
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

function connect(src, dst, field) {
  const value = (field.prefix || "") + src.name;
  if (field.kind === "refs") {
    if (refNames(dst, field).includes(src.name)) return;
    pushUndo();
    writeRefs(dst, field, [...refNames(dst, field).map(n => (field.prefix || "") + n), value]);
  } else {
    if (dst.values[field.key] === value) return;
    pushUndo();
    dst.values[field.key] = value;
  }
  changed({ inspector: ui.selected.has(dst.id) });
}

function disconnect(e) {
  const v = e.to.values[e.field.key];
  if (e.field.kind === "refs") writeRefs(e.to, e.field, (Array.isArray(v) ? v : [v]).filter((_, i) => i !== e.index));
  else delete e.to.values[e.field.key];
}

function removeBlocks(ids) {
  if (!ids.size) return;
  pushUndo();
  for (const e of edges()) if (ids.has(e.from.id) && !ids.has(e.to.id)) disconnect(e);
  blocks = blocks.filter(b => !ids.has(b.id));
  ui.selected.clear();
  ui.edge = null;
  changed({ inspector: true, layout: true });
}

function addBlock(section, at, connectFrom) {
  if (section === "vars" && byName("vars", "vars")) { select(byName("vars", "vars").id); return; }
  pushUndo();
  at = freeSpot(at);
  const values = SCHEMA[section].defaults();
  // Pre-fill single references when there's exactly one sensible choice
  for (const f of fieldsOf(section)) {
    if (f.kind !== "ref" || !isRequired(f, values)) continue;
    const options = blocks.filter(b => b.section === f.to);
    if (options.length === 1) values[f.key] = options[0].name;
  }
  const b = {
    id: nextId++, section, orig: null, values,
    name: section === "vars" ? "vars" : uniqueName(section),
    x: Math.round(at.x), y: Math.round(at.y),
  };
  blocks.push(b);
  if (connectFrom) {
    const { node, field, dir } = connectFrom;
    if (dir === "out") {
      const f = fieldsOf(section).find(f => f.to === node.section);
      if (f) {
        const v = (f.prefix || "") + node.name;
        b.values[f.key] = f.kind === "refs" && !f.scalar ? [v] : v;
      }
    } else {
      if (field.kind === "refs") writeRefs(node, field, [...refNames(node, field).map(n => (field.prefix || "") + n), (field.prefix || "") + b.name]);
      else node.values[field.key] = (field.prefix || "") + b.name;
    }
  }
  ui.selected = new Set([b.id]);
  ui.edge = null;
  changed({ inspector: true, layout: true });
  if (section !== "vars") {
    const input = els.inspector.querySelector(".insp-name");
    input?.focus();
    input?.select();
  }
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

function duplicateSelected() {
  const picked = blocks.filter(b => ui.selected.has(b.id) && b.section !== "vars");
  if (!picked.length) return;
  pushUndo();
  const fresh = new Set();
  for (const b of picked) {
    const copy = { ...clone(b), id: nextId++, orig: null, name: uniqueName(b.section, b.name), x: b.x + 32, y: b.y + 32 };
    blocks.push(copy);
    fresh.add(copy.id);
  }
  ui.selected = fresh;
  changed({ inspector: true, layout: true });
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
  blocks: blocks.map(b => ({ section: b.section, name: b.name, values: b.values })),
  renames: blocks.filter(b => b.orig && b.orig !== b.name).map(b => ({ section: b.section, from: b.orig, to: b.name })),
});
const signature = () => JSON.stringify(payload());
const isDirty = () => !fileError && signature() !== savedSig;

function applyState(state, { fit = false } = {}) {
  doc = state;
  fileError = state.error || null;
  diskIssues = state.issues || [];
  preview = { text: state.text, issues: diskIssues };

  // Keep ids (and with them selection) stable across reloads
  const previous = new Map(blocks.map(b => [keyOf(b), b]));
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
  const { ok, data } = await api("/api/state");
  if (ok) applyState(data, opts);
}

async function save(force = false) {
  if (!isDirty() && !force) return true;
  const { ok, status, data } = await api("/api/save", { method: "POST", body: { ...payload(), mtime: doc.mtime, force } });
  if (status === 409) {
    showBanner("modulus.toml changed on disk since you opened it.", [
      ["Overwrite", () => save(true)],
      ["Discard mine", () => load()],
    ]);
    return false;
  }
  if (!ok) { toast("Couldn't save modulus.toml"); return false; }
  hideBanner();
  applyState(data);
  scheduleLayoutSave();
  toast(data.issues?.length ? `Saved with ${data.issues.length} issue${data.issues.length > 1 ? "s" : ""}` : "Saved");
  renderRun();
  renderChat();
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
  previewTimer = setTimeout(async () => {
    const seq = ++previewSeq;
    const { ok, data } = await api("/api/preview", { method: "POST", body: payload() });
    if (!ok || seq !== previewSeq) return;
    preview = data;
    renderPreview();
    renderChrome();
  }, 120);
}

let layoutTimer = null;
function scheduleLayoutSave() {
  clearTimeout(layoutTimer);
  layoutTimer = setTimeout(() => {
    const layout = {};
    for (const b of blocks) if (b.x != null) layout[keyOf(b)] = [Math.round(b.x), Math.round(b.y)];
    api("/api/layout", { method: "PUT", body: layout });
  }, 400);
}

// Pick up edits made to modulus.toml outside the editor
async function poll() {
  try {
    const { ok, data } = await api("/api/mtime");
    if (ok && data.mtime !== doc.mtime && !ui.banner) {
      if (isDirty()) {
        showBanner("modulus.toml changed on disk.", [
          ["Reload", () => { hideBanner(); load(); }],
          ["Keep mine", () => { doc.mtime = data.mtime; hideBanner(); }],
        ]);
      } else {
        const wasBroken = !!fileError;
        await load();
        if (!wasBroken && !fileError) toast("Reloaded from disk");
      }
    }
  } catch (_) { /* server stopped; keep the page as it is */ }
  setTimeout(poll, 1200);
}

// ---------- layout ----------

function columnOf(section) { return COLUMNS.findIndex(c => c.includes(section)); }

function layoutBlocks(list) {
  const used = [...new Set(list.map(b => columnOf(b.section)))].sort((a, b) => a - b);
  const placed = new Map();
  const all = edges();
  let maxH = 0;
  const cols = used.map(c => {
    const members = list.filter(b => columnOf(b.section) === c);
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
  const missing = blocks.filter(b => b.x == null);
  if (!missing.length) return;
  if (missing.length === blocks.length) { layoutBlocks(blocks); return; }
  // Put new blocks under the others in their column
  for (const b of missing) {
    const peers = blocks.filter(o => o.x != null && columnOf(o.section) === columnOf(b.section));
    const anyX = blocks.filter(o => o.x != null).map(o => o.x);
    b.x = peers.length ? peers[0].x : Math.min(...anyX) + columnOf(b.section) * (NODE_W + COL_GAP);
    b.y = peers.length ? Math.max(...peers.map(o => o.y + nodeHeight(o))) + ROW_GAP : 0;
  }
}

function tidy() {
  if (!blocks.length) return;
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
  const list = only || blocks;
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
    const v = b.values[f.key];
    const isRef = f.kind === "ref" || f.kind === "refs";
    if (isRef) {
      // Unset references still get a row so there's a port to wire them up through
      if (v === undefined && f.show && !f.show(b.values)) continue;
      rows.push({ key: f.key, field: f, ref: true });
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
    parts.push(byName(f.to, n) ? n : h("span", { class: "missing" }, n));
  });
  const missing = names.some(n => !byName(f.to, n));
  return h("span", { class: "row-val" + (missing ? " missing" : ""), title: names.join(f.ordered ? " → " : ", ") }, parts);
}

function buildNode(b) {
  const el = h("div", { class: "node", "data-id": b.id, style: { "--tc": typeColor(b.section) } });
  const head = h("div", { class: "node-head" },
    h("span", { class: "node-kind" }, b.section),
    h("span", { class: "node-name", title: b.name }, b.section === "vars" ? "" : b.name),
  );
  if (SECTIONS.some(sec => fieldsOf(sec).some(f => f.to === b.section))) {
    head.append(h("span", { class: "port out", "data-dir": "out", style: { "--pc": typeColor(b.section) } }));
  }
  const body = h("div", { class: "node-body" });
  for (const row of nodeRows(b)) {
    const r = h("div", { class: "row" + (row.ref ? " ref" : "") }, h("span", { class: "row-key" }, row.key));
    if (row.ref) {
      r.append(refValueEl(b, row.field));
      r.prepend(h("span", { class: "port in", "data-dir": "in", "data-field": row.key, style: { "--pc": typeColor(row.field.to) } }));
    } else {
      const text = display(row.value);
      r.append(h("span", { class: "row-val", title: text }, text));
    }
    body.append(r);
  }
  el.append(head, body);
  return el;
}

function renderNodes() {
  const live = new Set();
  const linked = new Set();
  for (const e of edges()) { linked.add(`${e.from.id}:out`); linked.add(`${e.to.id}:${e.field.key}`); }

  for (const b of blocks) {
    live.add(b.id);
    const sig = JSON.stringify([b.section, b.name, b.values, blocks.length, linked.size, problemsSig()]);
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
      p.classList.toggle("linked", linked.has(`${b.id}:${p.dataset.dir === "out" ? "out" : p.dataset.field}`));
    });
    if (b.x != null) el.style.transform = `translate(${b.x}px, ${b.y}px)`;
  }
  for (const [id, el] of nodeEls) if (!live.has(id)) { el.remove(); nodeEls.delete(id); }
  measurePorts();
  $("empty").hidden = blocks.length > 0 || !!fileError;
}

// Node bodies show names of referenced blocks, so they need a refresh when any name changes
function problemsSig() { return blocks.map(keyOf).join("|"); }

function measurePorts() {
  portCache.clear();
  for (const b of blocks) {
    const el = nodeEls.get(b.id);
    if (!el) continue;
    const entry = { in: {} };
    el.querySelectorAll(".port").forEach(p => {
      let x = p.offsetLeft + p.offsetWidth / 2;
      let y = p.offsetTop + p.offsetHeight / 2;
      for (let n = p.offsetParent; n && n !== el; n = n.offsetParent) { x += n.offsetLeft; y += n.offsetTop; }
      if (p.dataset.dir === "out") entry.out = { x, y };
      else entry.in[p.dataset.field] = { x, y };
    });
    portCache.set(b.id, entry);
  }
}

function portPos(b, dir, field) {
  const entry = portCache.get(b.id);
  const local = entry && (dir === "out" ? entry.out : entry.in[field]);
  if (!local) return null;
  return { x: b.x + local.x, y: b.y + local.y };
}

// ---------- rendering: edges ----------

function curve(a, b) {
  const dx = Math.max(48, Math.abs(b.x - a.x) * 0.5);
  return `M${a.x},${a.y} C${a.x + dx},${a.y} ${b.x - dx},${b.y} ${b.x},${b.y}`;
}

function renderEdges() {
  const svg = els.edges;
  const temp = svg.querySelector(".edge-temp");
  svg.replaceChildren();
  const focus = ui.selected.size ? ui.selected : null;
  for (const e of edges()) {
    const a = portPos(e.from, "out");
    const b = portPos(e.to, "in", e.field.key);
    if (!a || !b) continue;
    const d = curve(a, b);
    const g = s("g", { class: "edge-group", "data-edge": e.id });
    if (ui.edge === e.id) g.classList.add("selected");
    if (focus) g.classList.add(focus.has(e.from.id) || focus.has(e.to.id) ? "lit" : "dim");
    const path = s("path", { class: "edge", d });
    path.style.setProperty("--ec", typeColor(e.from.section));
    g.append(path, s("path", { class: "edge-hit", d }));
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
  $("crumb-dir").textContent = doc.directory;
  $("crumb-file").textContent = doc.file;
  $("edited").hidden = !dirty;
  const btn = $("save-btn");
  btn.disabled = !dirty;
  btn.replaceChildren(dirty ? "Save" : "Saved");
  if (dirty) btn.append(h("kbd", {}, isMac ? "⌘S" : "Ctrl S"));
  document.title = (dirty ? "● " : "") + `${doc.directory}/${doc.file}`;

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
    pop.append(h("button", { class: "issue", type: "button", onclick: () => { select(p.id); focusNode(p.id); } }, p.text));
  }
  // `modulus verify` messages that the graph doesn't already explain
  if (!local.length) for (const text of server) pop.append(h("div", { class: "issue" }, text));
  if (!pop.children.length) pop.append(h("div", { class: "issue ok" }, "modulus verify passes for this config."));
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
  const want = b.section === "vars" ? ["vars"] : [b.section, b.name];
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
  const b = ui.selected.size === 1 ? byId([...ui.selected][0]) : null;
  panel.hidden = !b;
  if (!b) { panel.replaceChildren(); return; }
  const scroll = panel.scrollTop;
  panel.replaceChildren();
  panel.style.setProperty("--tc", typeColor(b.section));

  const nameInput = h("input", {
    class: "insp-name", value: b.section === "vars" ? "vars" : b.name, spellcheck: false,
    readOnly: b.section === "vars", "aria-label": "Block name",
  });
  const note = h("div", { class: "insp-note", hidden: true });
  nameInput.addEventListener("input", () => {
    const name = nameInput.value.trim();
    const clash = name !== b.name && byName(b.section, name);
    const bad = !name || /[.\s\[\]"']/.test(name) || clash || (b.section === "tool" && !NAME_RE.test(name));
    nameInput.classList.toggle("invalid", !!bad);
    note.hidden = !bad;
    note.textContent = !name ? "A name is required." : clash ? `Another ${b.section} is already called “${name}”.` : "Use letters, digits, - and _ only.";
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

  const schemaFields = fieldsOf(b.section).filter(f => !f.show || f.show(b.values) || b.values[f.key] !== undefined);
  if (schemaFields.length) {
    const sec = h("div", { class: "insp-section" });
    for (const f of schemaFields) sec.append(fieldEditor(b, f));
    panel.append(sec);
  }

  if (b.section === "memory") panel.append(memoryContents(b));

  const known = new Set(fieldsOf(b.section).map(f => f.key));
  const extra = Object.keys(b.values).filter(k => !known.has(k));
  const params = h("div", { class: "insp-section params" }, h("div", { class: "insp-title" }, b.section === "vars" ? "Values" : "Parameters"));
  for (const k of extra) params.append(fieldEditor(b, { key: k, kind: guessKind(b.values[k]), extra: true }));
  params.append(addParamRow(b));
  panel.append(params);

  if (b.section !== "vars") {
    panel.append(h("div", { class: "insp-foot" },
      h("button", { class: "btn", type: "button", onclick: duplicateSelected }, "Duplicate"),
      h("button", { class: "btn danger", type: "button", onclick: () => removeBlocks(new Set([b.id])) }, "Delete"),
    ));
  } else {
    panel.append(h("div", { class: "insp-foot" },
      h("button", { class: "btn danger", type: "button", onclick: () => removeBlocks(new Set([b.id])) }, "Remove [vars]"),
    ));
  }
  panel.scrollTop = scroll;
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
      wrap.append(h("div", { class: "segmented" }, options.map(o => h("button", {
        type: "button", class: o === v ? "on" : "",
        onclick: () => {
          pushUndo();
          b.values[f.key] = o;
          // Drop references and empty fields the new choice hides (memory.embedding when switching
          // to conversation, tool.memory when switching to function): they'd only fail verify
          for (const g of fieldsOf(b.section)) {
            if (g.show && !g.show(b.values) && (g.kind === "ref" || b.values[g.key] === "")) delete b.values[g.key];
          }
          changed({ inspector: true });
        },
      }, o))));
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
    case "refs": wrap.append(labelFor(b, f), refsEditor(b, f)); break;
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
  const box = h("div", { class: "chips", style: { "--tc": typeColor(f.to) } });
  const write = list => {
    pushUndo();
    writeRefs(b, f, list.map(n => (f.prefix || "") + n));
    changed({ inspector: true });
  };
  let dragFrom = null;

  names.forEach((n, i) => {
    const row = h("div", { class: "chip-row" + (byName(f.to, n) ? "" : " missing"), draggable: f.ordered && names.length > 1 ? "true" : null },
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

  const remaining = blocks.filter(o => o.section === f.to && !names.includes(o.name));
  if (remaining.length) {
    const sel = h("select", { class: "select" },
      h("option", { value: "" }, `Add ${f.to}…`),
      remaining.map(o => h("option", { value: o.name }, o.name)),
    );
    sel.addEventListener("change", () => sel.value && write([...names, sel.value]));
    box.append(sel);
  } else if (!names.length) {
    box.append(h("div", { class: "hint" }, `No ${f.to} blocks yet.`));
  }
  if (f.ordered && names.length > 1) box.append(h("div", { class: "hint" }, "Runs top to bottom. Drag to reorder."));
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
  let sections = SECTIONS.filter(sec => sec !== "vars" || !byName("vars", "vars"));
  if (connectFrom) {
    sections = connectFrom.dir === "out"
      ? sections.filter(sec => fieldsOf(sec).some(f => f.to === connectFrom.node.section))
      : [connectFrom.field.to];
  }
  ui.menu = { mode, world, connectFrom, sections, active: 0, items: [] };
  search.value = "";
  search.placeholder = mode === "command" ? "Add a block, jump to one, or run a command…" : connectFrom ? "Connect to a new…" : "Add a block…";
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

function menuItems(q) {
  const m = ui.menu;
  const match = text => text.toLowerCase().includes(q.toLowerCase());
  const items = [];
  const at = m.world || (() => {
    const r = els.canvas.getBoundingClientRect();
    return toWorld(r.left + r.width / 2 - NODE_W / 2, r.top + r.height / 2 - 60);
  })();
  for (const sec of m.sections) {
    if (match(sec) || match(SCHEMA[sec].desc)) {
      items.push({ group: "New block", section: sec, label: sec, desc: SCHEMA[sec].desc, run: () => addBlock(sec, at, m.connectFrom) });
    }
  }
  if (m.mode === "command") {
    for (const b of blocks) {
      if (q && (match(b.name) || match(keyOf(b)))) {
        items.push({ group: "Go to", section: b.section, label: b.name, desc: b.section, run: () => { select(b.id); focusNode(b.id); } });
      }
    }
    const commands = [
      ["Save", isMac ? "⌘S" : "Ctrl S", () => save()],
      [isLive() ? "Stop deployment" : "Run deployment", isMac ? "⌘↵" : "Ctrl ↵", () => runAction()],
      ["Pull models (modulus apply)", "", () => runAction("apply")],
      ["Toggle chat", "C", () => toggleChat()],
      ["Toggle console", "`", () => toggleConsole()],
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
  // Ports a connection that started at `from` may end on
  const list = [];
  for (const b of blocks) {
    const el = nodeEls.get(b.id);
    if (!el || b === from.node) continue;
    if (from.dir === "out") {
      el.querySelectorAll(".port.in").forEach(p => {
        const f = fieldOf(b.section, p.dataset.field);
        if (f && f.to === from.node.section) list.push({ el: p, node: b, field: f, dir: "in" });
      });
    } else {
      const p = el.querySelector(".port.out");
      if (p && b.section === from.field.to) list.push({ el: p, node: b, dir: "out" });
    }
  }
  return list;
}

function startConnect(e, node, dir, field) {
  const from = { node, dir, field };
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
    const pos = portPos(t.node, t.dir, t.field?.key);
    if (!pos) continue;
    const d = Math.hypot(pos.x - p.x, pos.y - p.y);
    if (d < bestD) { best = t; bestD = d; }
  }
  if (g.hot !== best) {
    g.hot?.el.classList.remove("hot");
    best?.el.classList.add("hot");
    g.hot = best;
  }
  const anchor = portPos(g.from.node, g.from.dir, g.from.field?.key);
  const end = best ? portPos(best.node, best.dir, best.field?.key) : p;
  g.temp.setAttribute("d", g.from.dir === "out" ? curve(anchor, end) : curve(end, anchor));
}

function endConnect(e, g) {
  g.targets.forEach(t => t.el.classList.remove("target", "hot"));
  els.canvas.classList.remove("connecting");
  g.temp.remove();
  if (g.hot) {
    if (g.from.dir === "out") connect(g.from.node, g.hot.node, g.hot.field);
    else connect(g.hot.node, g.from.node, g.from.field);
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
    if (port.dataset.dir === "out") return startConnect(e, node, "out");
    const field = fieldOf(node.section, port.dataset.field);
    // Grabbing a wired input picks the (last) wire up again, like unplugging a cable
    const wired = edges().filter(x => x.to === node && x.field === field);
    if (wired.length) {
      const last = wired[wired.length - 1];
      pushUndo();
      disconnect(last);
      changed({ inspector: ui.selected.has(node.id) });
      return startConnect(e, last.from, "out");
    }
    return startConnect(e, node, "in", field);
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

  if (e.shiftKey) {
    gesture = { type: "marquee", startX: e.clientX, startY: e.clientY, base: new Set(ui.selected) };
  } else {
    gesture = { type: "pan", startX: e.clientX, startY: e.clientY, vx: view.x, vy: view.y, moved: false };
    els.canvas.classList.add("panning");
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
    for (const b of blocks) {
      if (b.x < b2.x && b.x + NODE_W > a.x && b.y < b2.y && b.y + nodeHeight(b) > a.y) ui.selected.add(b.id);
    }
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
    renderInspector();
  }
});

els.canvas.addEventListener("dblclick", e => {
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
  const typing = e.target.closest("input, textarea, select, [contenteditable]");

  if (mod && e.key.toLowerCase() === "s") { e.preventDefault(); save(); return; }
  if (mod && e.key === "Enter") { e.preventDefault(); runAction(); return; }
  if (mod && e.key.toLowerCase() === "k") { e.preventDefault(); ui.menu ? closeMenu() : openMenu({ clientX: window.innerWidth / 2 - 150, clientY: 120, mode: "command" }); return; }
  if (typing) {
    if (e.key === "Escape") e.target.blur();
    return;
  }
  if (mod && e.key.toLowerCase() === "z") { e.preventDefault(); e.shiftKey ? redo() : undo(); return; }
  if (mod && e.key.toLowerCase() === "y") { e.preventDefault(); redo(); return; }
  if (mod && e.key.toLowerCase() === "d") { e.preventDefault(); duplicateSelected(); return; }
  if (mod && e.key.toLowerCase() === "a") { e.preventDefault(); ui.selected = new Set(blocks.map(b => b.id)); renderNodes(); renderEdges(); renderInspector(); return; }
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
  } else if (e.key === "c" || e.key === "C") {
    e.preventDefault();
    toggleChat();
  } else if (e.key === "`") {
    toggleConsole();
  } else if (e.key === "a" || e.key === "A" || e.key === "/") {
    e.preventDefault();
    const r = els.canvas.getBoundingClientRect();
    openMenu({ clientX: r.left + r.width / 2 - 150, clientY: r.top + 80 });
  }
});

window.addEventListener("beforeunload", e => { if (isDirty()) { e.preventDefault(); e.returnValue = ""; } });
window.addEventListener("resize", () => renderEdges());

// ---------- run ----------

const run = { state: "idle", code: null, port: null, endpoints: [], configMtime: 0, logTotal: 0, busy: false };
const consoleUi = { open: false, dismissed: false };

async function pollRun() {
  try {
    const { ok, data } = await api(`/api/run?since=${run.logTotal}`);
    if (ok) {
      const before = run.state;
      if (data.log_reset) $("console-log").replaceChildren();
      appendLogs(data.logs);
      Object.assign(run, {
        state: data.state, code: data.code, phase: data.phase, port: data.port, endpoints: data.endpoints,
        configMtime: data.config_mtime, logTotal: data.log_total,
      });
      if (isStarting(before) && run.state === "running") toast(`Deployment running on localhost:${run.port}`);
      if (isStarting(before) && run.state === "idle" && run.phase === "apply") toast("Models are ready");
      if ((isStarting(before) || before === "running") && run.state === "exited" && !run.busy) {
        toast(run.phase === "apply" ? "modulus apply failed, so the deployment didn't start"
          : `modulus run exited${run.code ? ` with code ${run.code}` : ""}`, 4000);
        toggleConsole(true);
      }
      if (before !== run.state) { renderChat(); loadMemory(); }
      renderRun();
    }
  } catch (_) { /* editor server stopped */ }
  setTimeout(pollRun, isStarting(run.state) ? 400 : 1000);
}

function appendLogs(lines) {
  if (!lines.length) return;
  const log = $("console-log");
  const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 24;
  for (const line of lines) {
    let cls = "";
    if (line.startsWith("$ ")) cls = "l-cmd";
    else if (/^\[modulus\]|^INFO:/.test(line)) cls = "l-meta";
    else if (/Traceback|Error|ERROR|Exception/.test(line)) cls = "l-err";
    log.append(h("span", { class: cls }, line + "\n"));
  }
  while (log.childNodes.length > 5000) log.firstChild.remove();
  if (atBottom) log.scrollTop = log.scrollHeight;
}

// "pulling": `modulus apply` is downloading models before the deployment starts
const isStarting = state => state === "starting" || state === "pulling";
const isLive = () => run.state === "running" || isStarting(run.state);
const needsRestart = () => isLive() && doc.mtime > run.configMtime + 0.001;

function renderRun() {
  const btn = $("run-btn");
  btn.classList.toggle("starting", isStarting(run.state));
  btn.classList.toggle("running", run.state === "running");
  btn.disabled = run.busy;
  $("run-label").textContent = { starting: "Starting", pulling: "Pulling models", running: "Stop" }[run.state] || "Run";
  btn.title = isLive() ? `Stop the deployment on localhost:${run.port}`
    : "Pull any missing models (modulus apply), then start the deployment with modulus run (⌘↵)";
  $("restart-btn").hidden = !needsRestart();
  $("console-btn").classList.toggle("on", consoleUi.open);
  const st = $("console-state");
  st.className = "console-state " + run.state;
  st.textContent = {
    idle: "not running",
    starting: "starting…",
    pulling: "pulling models…",
    running: `running on localhost:${run.port}`,
    stopped: "stopped",
    exited: `exited${run.code != null ? ` (code ${run.code})` : ""}`,
  }[run.state];
}

async function runAction(action) {
  if (run.busy) return;
  action = action || (isLive() ? "stop" : "start");
  if (action !== "stop" && isDirty()) {
    // modulus run reads the file on disk, so run what's on screen
    if (!(await save())) return;
  }
  run.busy = true;
  renderRun();
  const { ok, data } = await api("/api/run", { method: "POST", body: { action } });
  run.busy = false;
  if (!ok) {
    toast(data.error || "Couldn't start modulus run", 4000);
  } else {
    if (action === "start" || action === "restart" || action === "apply") {
      run.logTotal = 0;
      $("console-log").replaceChildren();
      if (!consoleUi.dismissed) toggleConsole(true);
    }
    Object.assign(run, { state: data.state, port: data.port, endpoints: data.endpoints, configMtime: data.config_mtime });
  }
  renderRun();
  renderChat();
}

function toggleConsole(open = !consoleUi.open) {
  if (!open && consoleUi.open) consoleUi.dismissed = true;
  consoleUi.open = open;
  $("console").hidden = !open;
  els.canvas.classList.toggle("console-open", open);
  if (open) { const log = $("console-log"); log.scrollTop = log.scrollHeight; }
  renderRun();
}

$("run-btn").addEventListener("click", () => runAction());
$("restart-btn").addEventListener("click", () => runAction("restart"));
$("console-btn").addEventListener("click", () => toggleConsole());
$("console-close").addEventListener("click", () => toggleConsole(false));
$("console-clear").addEventListener("click", () => $("console-log").replaceChildren());

// ---------- memory inspector ----------

// What's in the selected memory node, read from the running deployment
const memView = { name: null, query: "", data: null, error: null, loading: false, seq: 0, open: new Set() };

function selectedMemory() {
  const b = ui.selected.size === 1 ? byId([...ui.selected][0]) : null;
  return b && b.section === "memory" ? b : null;
}

async function memoryRequest(method, path, body) {
  const { data } = await api("/api/memory", { method: "POST", body: { method, path, body } });
  return data;
}

async function loadMemory() {
  const b = selectedMemory();
  if (!b || !isLive()) { renderMemoryContents(); return; }
  if (memView.name !== b.name) Object.assign(memView, { name: b.name, query: "", data: null, error: null });
  const seq = ++memView.seq;
  memView.loading = true;
  renderMemoryContents();
  const q = memView.query.trim();
  const data = await memoryRequest("GET", `/_modulus/memory/${encodeURIComponent(b.name)}${q ? `?q=${encodeURIComponent(q)}` : ""}`);
  if (seq !== memView.seq) return;  // a newer request is on its way
  memView.loading = false;
  memView.data = data.error ? null : data.result;
  memView.error = data.error || null;
  renderMemoryContents();
}

function memoryContents(b) {
  const sec = h("div", { class: "insp-section mem", id: "mem-contents" });
  if (memView.name !== b.name) {
    Object.assign(memView, { name: null, query: "", data: null, error: null });
    queueMicrotask(loadMemory);
  }
  fillMemoryContents(sec, b);
  return sec;
}

function renderMemoryContents() {
  const sec = $("mem-contents");
  const b = selectedMemory();
  if (sec && b) fillMemoryContents(sec, b);
}

function ago(seconds) {
  const d = Date.now() / 1000 - seconds;
  if (d < 60) return "just now";
  if (d < 3600) return `${Math.floor(d / 60)}m ago`;
  if (d < 86400) return `${Math.floor(d / 3600)}h ago`;
  return `${Math.floor(d / 86400)}d ago`;
}

function fillMemoryContents(sec, b) {
  const head = h("div", { class: "insp-title mem-title" }, h("span", {}, "Contents"));
  const body = h("div", { class: "mem-body" });

  if (!isLive()) {
    body.append(h("div", { class: "hint" }, "Run the deployment to see and edit what's in this memory."));
  } else if (memView.error) {
    body.append(h("div", { class: "hint bad" }, memView.error.includes("No memory named")
      ? "The running deployment doesn't have this memory yet. Save and restart to load it." : memView.error));
  } else if (!memView.data) {
    body.append(h("div", { class: "hint" }, "Loading…"));
  } else if (memView.data.sessions) {
    fillConversation(body, b, memView.data);
  } else {
    fillVector(body, b, memView.data);
  }

  if (isLive()) {
    head.append(h("button", {
      class: "icon-btn" + (memView.loading ? " spin" : ""), type: "button", title: "Refresh", onclick: loadMemory,
    }, icon("M13 8a5 5 0 1 1-1.5-3.55M13 3v3h-3")));
  }
  sec.replaceChildren(head, body);
}

function fillVector(body, b, data) {
  const info = data.memory;
  body.append(h("div", { class: "mem-stats" },
    h("span", {}, h("b", {}, String(info.count)), info.count === 1 ? " item" : " items"),
    h("span", { title: "Embedding model" }, info.embedding),
    info.read_only ? h("span", {}, "read-only") : null,
    info.path ? null : h("span", { title: "persist = false" }, "not saved to disk"),
  ));

  const search = h("input", { class: "input", placeholder: "Search by meaning…", value: memView.query, spellcheck: false });
  let timer = null;
  search.addEventListener("input", () => {
    memView.query = search.value;
    clearTimeout(timer);
    timer = setTimeout(loadMemory, 350);
  });
  search.addEventListener("keydown", e => { if (e.key === "Escape" && search.value) { e.stopPropagation(); search.value = ""; memView.query = ""; loadMemory(); } });
  body.append(search);
  if (document.activeElement?.dataset?.memSearch) requestAnimationFrame(() => { search.focus(); search.setSelectionRange(search.value.length, search.value.length); });
  search.dataset.memSearch = "1";

  const searching = data.query != null;
  const list = h("div", { class: "mem-list" });
  for (const item of data.items) {
    const meta = item.metadata || {};
    const kind = meta.kind === "source" ? `${meta.source}` : meta.kind || "item";
    const recalled = searching && item.score >= data.min_score;
    const row = h("div", { class: "mem-item" + (memView.open.has(item.id) ? " open" : "") },
      h("div", { class: "mem-text", onclick: () => { memView.open.has(item.id) ? memView.open.delete(item.id) : memView.open.add(item.id); row.classList.toggle("open"); } }, item.text),
      h("div", { class: "mem-meta" },
        searching ? h("span", { class: "score" + (recalled ? " hit" : ""), title: recalled ? "Would be recalled" : `Below min_score (${data.min_score})` }, item.score.toFixed(2)) : null,
        h("span", { class: "kind" }, kind),
        h("span", {}, ago(item.created)),
        h("button", {
          class: "icon-btn", type: "button", title: "Delete",
          onclick: async () => {
            const r = await memoryRequest("DELETE", `/_modulus/memory/${encodeURIComponent(b.name)}/${item.id}`);
            r.error ? toast(r.error, 3000) : loadMemory();
          },
        }, icon(ICON_X)),
      ),
    );
    list.append(row);
  }
  if (!data.items.length) list.append(h("div", { class: "hint" }, searching ? "Nothing matches." : "Empty. Agents save their exchanges here, or add a note below."));
  body.append(list);
  if (!searching && data.total > data.items.length) body.append(h("div", { class: "hint" }, `Newest ${data.items.length} of ${data.total}. Search to find older ones.`));

  if (!info.read_only) {
    const note = h("textarea", { class: "textarea", rows: 2, placeholder: "Add a note, e.g. “The spare props are in the blue case.”" });
    const add = async () => {
      const text = note.value.trim();
      if (!text) return;
      const r = await memoryRequest("POST", `/_modulus/memory/${encodeURIComponent(b.name)}`, { text });
      if (r.error) { toast(r.error, 3000); return; }
      note.value = "";
      loadMemory();
    };
    note.addEventListener("keydown", e => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); add(); } });
    body.append(h("div", { class: "mem-add" }, note, h("button", { class: "btn", type: "button", onclick: add }, "Add note")));
  }
}

function fillConversation(body, b, data) {
  const mine = new Set(Object.values(chat.sessions));
  body.append(h("div", { class: "mem-stats" },
    h("span", {}, h("b", {}, String(data.sessions.length)), data.sessions.length === 1 ? " session" : " sessions"),
    h("span", {}, `last ${data.memory.max_turns} turns`),
    h("span", {}, `forgotten after ${data.memory.ttl_minutes} min idle`),
  ));
  const list = h("div", { class: "mem-list" });
  for (const sess of data.sessions) {
    const id = sess.session_id;
    const turns = h("div", { class: "mem-turns" });
    for (const [agent, agentTurns] of Object.entries(sess.agents)) {
      for (const t of agentTurns) {
        turns.append(h("div", { class: "turn" },
          h("div", { class: "u" }, t.user),
          t.tools.length ? h("div", { class: "t" }, t.tools.map(x => x.name).join(", ")) : null,
          h("div", { class: "r" }, h("b", {}, agent + ": "), t.reply)));
      }
    }
    const row = h("div", { class: "mem-item session" + (memView.open.has(id) ? " open" : "") },
      h("div", { class: "mem-meta" },
        h("button", { class: "sess-id", type: "button", onclick: () => { memView.open.has(id) ? memView.open.delete(id) : memView.open.add(id); row.classList.toggle("open"); } }, id),
        mine.has(id) ? h("span", { class: "score hit" }, "this chat") : null,
        h("span", {}, `${sess.turns} turn${sess.turns === 1 ? "" : "s"}`),
        h("span", {}, ago(sess.last_used)),
        h("button", {
          class: "icon-btn", type: "button", title: "Forget this session",
          onclick: async () => {
            const r = await memoryRequest("DELETE", `/_modulus/memory/${encodeURIComponent(b.name)}/${encodeURIComponent(id)}`);
            r.error ? toast(r.error, 3000) : loadMemory();
          },
        }, icon(ICON_X)),
      ),
      turns,
    );
    list.append(row);
  }
  if (!data.sessions.length) list.append(h("div", { class: "hint" }, "No live sessions. Requests that include a session_id show up here."));
  body.append(list);
}

// ---------- chat ----------

const chat = { open: false, task: null, threads: {}, inputs: {}, sessions: {} };

// What the chat can talk to: the running deployment's tasks, or the ones the config would serve
function chatEndpoints() {
  if (isLive() && run.endpoints.length) return { port: run.port, list: run.endpoints };
  const dep = byName("deployment", "default");
  if (!dep) return { port: null, list: [] };
  const list = refNames(dep, fieldOf("deployment", "expose")).map(name => byName("task", name)).filter(Boolean).map(t => ({
    task: t.name,
    path: `/${t.name}`,
    flow: Array.isArray(t.values.flow) ? t.values.flow : [],
    input_schema: t.values.input_schema && typeof t.values.input_schema === "object" ? t.values.input_schema : {},
  }));
  return { port: isNum(dep.values.port) ? dep.values.port.$toml : null, list };
}

function currentEndpoint() {
  const { list } = chatEndpoints();
  if (!list.some(e => e.task === chat.task)) chat.task = list[0]?.task || null;
  return list.find(e => e.task === chat.task) || null;
}

// Which kinds of memory the agents in an endpoint's flow use
function flowMemory(ep) {
  const memories = (ep?.flow || []).flatMap(n => { const a = byName("agent", n); return a ? agentMemories(a.values) : []; });
  return { conversation: memories.some(m => m.type === "conversation"), vector: memories.some(isVectorMemory) };
}

// Endpoints with conversation memory get a session id per chat thread, so follow-ups work
function sessionFor(task) {
  return chat.sessions[task] ||= "editor-" + Math.random().toString(36).slice(2, 10);
}

// The schema key the message box fills: the first string field, else the first field
function primaryKey(schema) {
  const keys = Object.keys(schema || {});
  return keys.find(k => schema[k] === "string") || keys[0] || "message";
}

function coerce(value, type) {
  if (type === "number" || type === "integer" || type === "float") return value === "" ? null : Number(value);
  if (type === "boolean" || type === "bool") return /^(true|1|yes)$/i.test(value);
  if (type === "array" || type === "object" || type === "list" || type === "dict") {
    try { return JSON.parse(value); } catch (_) { return value; }
  }
  return value;
}

function toggleChat(open = !chat.open) {
  chat.open = open;
  $("chat").hidden = !open;
  $("chat-btn").classList.toggle("on", open);
  if (open) { renderChat(); $("composer-input").focus(); }
}

function renderChat() {
  if (!chat.open) return;
  const { port, list } = chatEndpoints();
  const ep = currentEndpoint();

  const sel = $("chat-endpoint");
  sel.replaceChildren(...(list.length
    ? list.map(e => h("option", { value: e.task, selected: e.task === chat.task }, e.path))
    : [h("option", { value: "" }, "No endpoints")]));
  sel.disabled = !list.length;

  const sub = $("chat-sub");
  sub.replaceChildren();
  const mem = flowMemory(ep);
  if (ep) {
    sub.append(h("span", { class: "method" }, "POST"), `localhost:${port ?? "?"}${ep.path}`);
    if (ep.flow.length) sub.append(h("span", { class: "flow", title: ep.flow.join(" → ") }, ep.flow.join(" → ")));
    if (mem.conversation) sub.append(h("span", { class: "session", title: "Sent as session_id: the agents see this conversation's earlier turns" }, sessionFor(ep.task)));
  } else {
    sub.append("Expose a task from deployment.default to chat with it");
  }

  // Extra schema fields get their own inputs; the message box fills the primary one
  const fields = $("composer-fields");
  const schema = ep?.input_schema || {};
  const main = primaryKey(schema);
  const values = chat.inputs[chat.task] ||= {};
  fields.replaceChildren();
  for (const [key, type] of Object.entries(schema)) {
    if (key === main) continue;
    const input = h("input", { class: "input", value: values[key] ?? "", placeholder: String(type), spellcheck: false });
    input.addEventListener("input", () => { values[key] = input.value; });
    fields.append(h("label", {}, key), input);
  }
  $("chat-clear").title = mem.conversation ? "New conversation (new session_id)" : "Clear conversation";
  const box = $("composer-input");
  box.placeholder = ep ? `Message ${ep.path}  (${main})` : "Nothing to send to yet";
  box.disabled = !ep;
  updateSend();
  renderThread();
}

function updateSend() {
  const thread = chat.threads[chat.task] || [];
  const pending = thread.some(m => m.pending);
  $("send-btn").disabled = !chat.task || pending || !$("composer-input").value.trim();
}

function renderThread() {
  const log = $("chat-log");
  const thread = chat.threads[chat.task] || [];
  log.replaceChildren();

  if (!thread.length) {
    const empty = h("div", { class: "chat-empty" });
    if (!chat.task) {
      empty.append("Add a task to deployment.default's expose list to talk to it here.");
    } else if (!isLive()) {
      empty.append(
        h("div", {}, "Start the deployment to send requests to ", h("b", {}, `/${chat.task}`), "."),
        h("button", { class: "btn", type: "button", onclick: () => runAction("start") }, "Run deployment"),
      );
    } else {
      const mem = flowMemory(currentEndpoint());
      empty.append(mem.conversation
        ? `Each message is a POST to /${chat.task} with session_id ${sessionFor(chat.task)}, so the agents see the earlier turns of this conversation. The trash button starts a new one.`
        : `Each message is a separate POST to /${chat.task}. Tasks don't remember earlier messages.`);
      if (mem.vector) empty.append(h("div", { class: "dim" }, "Agents in this flow recall related notes from their vector memory and save each exchange."));
    }
    log.append(empty);
    return;
  }

  for (const m of thread) log.append(m.role === "user" ? userMessage(m) : botMessage(m));
  log.scrollTop = log.scrollHeight;
}

function userMessage(m) {
  const el = h("div", { class: "msg-user" }, m.text);
  const extra = Object.entries(m.body).filter(([k]) => k !== m.main && k !== "session_id");
  if (extra.length) el.append(h("div", { class: "fields" }, extra.map(([k, v]) => h("span", {}, `${k}: ${JSON.stringify(v)}`))));
  return el;
}

// Tasks with output_intermediate return "AGENT: / MODEL: / MEMORY: / TOOL CALL:" sections
function parseSteps(text) {
  if (!/^AGENT: /.test(text)) return null;
  const steps = [];
  for (const line of text.split("\n")) {
    const tool = line.match(/^TOOL CALL: ([^(]+)\((.*)\) -> \[(OK|ERROR)\] ?(.*)$/);
    const mem = line.match(/^MEMORY: (\S+) (->|<-) (\[ERROR\] )?(.*)$/);
    if (line.startsWith("AGENT: ")) steps.push({ agent: line.slice(7), model: "", events: [], lines: [] });
    else if (!steps.length) return null;
    else if (line.startsWith("MODEL: ") && !steps.at(-1).model) steps.at(-1).model = line.slice(7);
    else if (tool) steps.at(-1).events.push({ tool: true, name: tool[1], args: tool[2], ok: tool[3] === "OK", result: tool[4] });
    else if (mem) steps.at(-1).events.push({ memory: true, name: mem[1], save: mem[2] === "<-", ok: !mem[3], detail: mem[4] });
    else steps.at(-1).lines.push(line);
  }
  return steps;
}

function botMessage(m) {
  const el = h("div", { class: "msg-bot" });
  if (m.pending) {
    const secs = h("span", { class: "secs" }, "0s");
    el.append(h("div", { class: "thinking" },
      h("span", { class: "dots" }, h("i"), h("i"), h("i")),
      m.flow.length ? `Running ${m.flow.join(" → ")}` : "Waiting for a response",
      secs));
    // The element isn't in the page yet when this runs, so start ticking on the next timer;
    // stop once a re-render replaces it
    const tick = () => {
      secs.textContent = Math.floor((Date.now() - m.started) / 1000) + "s";
      if (secs.isConnected) setTimeout(tick, 500);
    };
    secs.textContent = Math.floor((Date.now() - m.started) / 1000) + "s";
    setTimeout(tick, 500);
    return el;
  }

  const r = m.response;
  if (r.error) {
    el.append(h("div", { class: "msg-error" }, r.error));
  } else if (r.status >= 400) {
    el.append(h("div", { class: "msg-error" },
      `HTTP ${r.status}: ${typeof r.result === "string" ? r.result : JSON.stringify(r.result)}\n`,
      h("button", { class: "link", type: "button", onclick: () => toggleConsole(true) }, "See the console"), " for the traceback."));
  } else if (typeof r.result === "string") {
    const steps = parseSteps(r.result);
    if (steps) {
      for (const st of steps) {
        const step = h("div", { class: "step" }, h("div", { class: "step-head" },
          h("span", { class: "agent" }, st.agent), h("span", { class: "model" }, st.model)));
        for (const t of st.events) {
          if (t.memory) {
            step.append(h("div", { class: "mem-event" + (t.ok ? "" : " error") + (t.save ? " save" : "") },
              h("span", { class: "sig" }, h("b", {}, t.name), t.save ? " ← " : " → "),
              h("span", { class: "res", title: t.detail }, t.detail)));
            continue;
          }
          step.append(h("div", { class: "tool-call" + (t.ok ? "" : " error") },
            h("span", { class: "sig" }, h("b", {}, t.name), `(${t.args})`),
            h("span", { class: "res", title: t.result }, t.result)));
        }
        const text = st.lines.join("\n").trim();
        if (text) step.append(h("div", { class: "msg-text" }, text));
        el.append(step);
      }
    } else {
      el.append(h("div", { class: "msg-text" }, r.result));
    }
  } else {
    el.append(h("pre", { class: "msg-json" }, JSON.stringify(r.result, null, 2)));
  }

  const curl = h("pre", { class: "curl", hidden: true }, r.curl || "");
  const meta = h("div", { class: "msg-meta" });
  if (r.elapsed != null) meta.append(h("span", {}, `${r.elapsed.toFixed(1)}s`));
  if (r.status) meta.append(h("span", {}, String(r.status)));
  if (r.curl) {
    meta.append(
      h("button", { type: "button", onclick: () => { curl.hidden = !curl.hidden; } }, "curl"),
      h("button", { type: "button", onclick: () => { navigator.clipboard?.writeText(r.curl.replace(/ \\\n\s+/g, " ")); toast("Copied curl command"); } }, "copy"),
    );
  }
  el.append(meta, curl);
  return el;
}

async function sendMessage() {
  const ep = currentEndpoint();
  const box = $("composer-input");
  const text = box.value.trim();
  if (!ep || !text) return;
  if (!isLive()) { toast("Start the deployment first"); return; }

  const schema = ep.input_schema || {};
  const main = primaryKey(schema);
  const values = chat.inputs[ep.task] || {};
  const body = { [main]: coerce(text, schema[main]) };
  for (const [key, type] of Object.entries(schema)) if (key !== main && values[key] !== undefined && values[key] !== "") body[key] = coerce(values[key], type);
  if (flowMemory(ep).conversation) body.session_id = sessionFor(ep.task);

  const thread = chat.threads[ep.task] ||= [];
  const pending = { role: "bot", pending: true, started: Date.now(), flow: ep.flow };
  thread.push({ role: "user", text, body, main }, pending);
  box.value = "";
  fitComposer();
  renderThread();
  updateSend();

  const { data } = await api("/api/chat", { method: "POST", body: { task: ep.task, body } });
  delete pending.pending;
  pending.response = data;
  if (chat.task === ep.task) { renderThread(); updateSend(); }
  loadMemory();
}

function fitComposer() {
  const box = $("composer-input");
  box.style.height = "auto";
  box.style.height = Math.min(160, box.scrollHeight) + "px";
}

$("chat-btn").addEventListener("click", () => toggleChat());
$("chat-close").addEventListener("click", () => toggleChat(false));
$("chat-clear").addEventListener("click", () => {
  delete chat.threads[chat.task];
  delete chat.sessions[chat.task];
  renderChat();
});
$("chat-endpoint").addEventListener("change", e => { chat.task = e.target.value; renderChat(); $("composer-input").focus(); });
$("composer").addEventListener("submit", e => { e.preventDefault(); sendMessage(); });
$("composer-input").addEventListener("input", () => { fitComposer(); updateSend(); });
$("composer-input").addEventListener("keydown", e => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendMessage(); }
});
for (const id of ["chat", "console"]) {
  $(id).addEventListener("pointerdown", e => e.stopPropagation());
  $(id).addEventListener("dblclick", e => e.stopPropagation());
  $(id).addEventListener("wheel", e => e.stopPropagation());
}

// ---------- boot ----------

applyView();
load({ fit: true }).then(() => setTimeout(poll, 1200));
pollRun();
