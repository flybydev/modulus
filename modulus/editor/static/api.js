/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

"use strict";

// Loading and saving the file being edited.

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

