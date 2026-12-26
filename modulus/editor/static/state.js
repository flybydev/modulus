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

// A flow file's nodes are [node.<name>] blocks (only flow files have them).
const STEP = "node";
const isStepSection = section => KIND === "flow" && section === STEP;
const isStep = b => !!b && isStepSection(b.section);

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
const typeColor = section => `var(--c-${isStepSection(section) ? "step" : section})`;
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
// Blocks drawn on the canvas ([flow] settings live in the inspector instead)
const visibleBlocks = () => blocks.filter(b => !isHidden(b.section));
// Deployment node names are shared by every node section, since inputs refer to nodes by name alone
const nameScope = section => [section];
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
  if (c.tool != null) parts.push(`called ${c.tool}`);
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

