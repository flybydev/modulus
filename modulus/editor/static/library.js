/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

"use strict";

// The project library (agents, flows, deployments) in the sidebar, and moving between files.
// Each file opened keeps its own edits, undo history and viewport while another one is shown,
// so drilling from a deployment into a flow and an agent and back loses nothing.

let library = { directory: "", focus: null, agents: [], flows: [], deployments: [], vars: [], project_issues: 0 };
const docCache = new Map();   // "kind/name" -> what the editor had for that file
let trail = [];               // files opened by drilling in: [{kind, name}]
let mtimes = {};

const docKey = (kind, name) => `${kind}/${name}`;
const LIB_KEYS = { agent: "agents", flow: "flows", deployment: "deployments" };

function libraryList(kind) { return library[LIB_KEYS[kind]] || []; }

// `modulus config <deployment>` works on one deployment: its own files (it, its flows, their
// agents) are listed, and the rest of the project is folded away. Files made in this editor count
// as the deployment's until something uses them, so a new agent doesn't vanish from the sidebar.
const createdHere = new Set();
let othersOpen = false;
function inFocus(kind, name) {
  const f = library.focus;
  if (!f || createdHere.has(docKey(kind, name))) return true;
  return kind === "deployment" ? name === f.deployment : (kind === "flow" ? f.flows : f.agents).includes(name);
}
function libraryItem(kind, name) { return libraryList(kind).find(i => i.name === name) || null; }
function libraryHas(kind, name) { return !!libraryItem(kind, name); }
// Nodes show what the library knows (an agent's model, a flow's agents), so they redraw when it changes
let librarySigCache = "";
function librarySig() { return librarySigCache; }

async function refreshLibrary() {
  const { ok, data } = await api("/api/project");
  if (!ok) return;
  library = data;
  librarySigCache = JSON.stringify([data.agents, data.flows]);
  renderLibrary();
  renderNodes();
  renderEdges();
  if (!ui.selected.size || ui.selected.size === 1) renderInspector();
  renderCrumbs();
}

// ---------- files ----------

// Whether `doc` is a file read from the server (not the placeholder the page starts with)
const docLoaded = () => "exists" in doc;

function stash() {
  if (!docLoaded()) return;
  docCache.set(docKey(doc.kind, doc.name), {
    doc, blocks, savedSig, diskIssues, preview, fileError, dirty: isDirty(),
    undo: [...undoStack], redo: [...redoStack], view: { ...view }, selected: new Set(ui.selected),
  });
}

function unstash(entry) {
  useKind(entry.doc.kind);
  ({ doc, blocks, savedSig, diskIssues, preview, fileError } = entry);
  undoStack.splice(0, undoStack.length, ...entry.undo);
  redoStack.splice(0, redoStack.length, ...entry.redo);
  ui.selected = entry.selected;
  ui.edge = null;
  typingKey = null;
  Object.assign(view, entry.view);
  applyView();
  renderNodes();
  renderEdges();
  renderInspector();
  renderChrome();
  renderPreview();
}

function anyDirty() {
  return isDirty() || [...docCache.entries()].some(([key, e]) => e.dirty && key !== docKey(doc.kind, doc.name));
}

// Open a file. `from: true` means it was reached from the current one (a step's agent, a
// deployment's flow), so the breadcrumb trail grows; otherwise the trail starts over.
async function openDoc(kind, name, { from = false } = {}) {
  name = kind === "project" ? "" : name;
  const key = docKey(kind, name);
  const current = docKey(doc.kind, doc.name);
  // Going back along the trail keeps the way forward, like breadcrumbs
  const at = trail.findIndex(t => docKey(t.kind, t.name) === key);
  if (at >= 0) { /* keep the trail */ }
  else if (from) {
    const here = trail.findIndex(t => docKey(t.kind, t.name) === current);
    trail = [...trail.slice(0, here + 1), { kind, name }];
  } else trail = [{ kind, name }];
  if (key === current && docLoaded()) { renderCrumbs(); renderLibrary(); return; }

  closeMenu();
  hideBanner();
  stash();
  const cached = docCache.get(key);
  if (cached) {
    unstash(cached);
    // Changed on disk while it was put away with unsaved edits
    if (cached.dirty && mtimes[cached.doc.file] && mtimes[cached.doc.file] !== cached.doc.mtime) {
      showBanner(`${cached.doc.file} changed on disk.`, [
        ["Reload", () => { hideBanner(); load(); }],
        ["Keep mine", () => { doc.mtime = mtimes[doc.file]; hideBanner(); }],
      ]);
    }
  } else {
    const { ok, data } = await api(`/api/doc?kind=${kind}&name=${encodeURIComponent(name)}`);
    if (!ok || (kind !== "project" && !data.exists)) { toast(`There's no ${kind} called “${name}”`); renderCrumbs(); return; }
    undoStack.length = 0;
    redoStack.length = 0;
    ui.selected = new Set();
    ui.edge = null;
    applyState(data, { fit: true });
  }
  history.replaceState(null, "", "#" + key);
  renderLibrary();
  renderCrumbs();
  els.canvas.focus({ preventScroll: true });
}

// Ask for a file name in a small dialog. Resolves to the name, or null if cancelled.
function askName({ title, value = "", action = "Create", check = () => null }) {
  return new Promise(resolve => {
    const dialog = $("dialog");
    const input = $("dialog-input");
    const note = $("dialog-note");
    $("dialog-title").textContent = title;
    $("dialog-ok").textContent = action;
    input.value = value;
    note.hidden = true;
    dialog.hidden = false;
    input.focus();
    input.select();
    const finish = result => {
      dialog.hidden = true;
      $("dialog-form").onsubmit = null;
      $("dialog-cancel").onclick = null;
      input.onkeydown = null;
      resolve(result);
    };
    $("dialog-form").onsubmit = e => {
      e.preventDefault();
      const name = input.value.trim();
      const problem = !NAME_RE.test(name) ? "Use letters, digits, - and _ only." : check(name);
      if (problem) { note.textContent = problem; note.hidden = false; input.focus(); return; }
      finish(name);
    };
    $("dialog-cancel").onclick = () => finish(null);
    input.onkeydown = e => { if (e.key === "Escape") { e.stopPropagation(); finish(null); } };
  });
}

const taken = kind => name => libraryHas(kind, name) ? `There's already ${kind === "agent" ? "an" : "a"} ${kind} called “${name}”.` : null;

async function createFile(kind, { open = true, copy = null } = {}) {
  let suggestion = copy ? `${copy}_copy` : { agent: "agent", flow: "flow", deployment: "default" }[kind];
  for (let i = 2; libraryHas(kind, suggestion); i++) suggestion = `${copy || kind}_${i}`;
  const name = await askName({
    title: copy ? `Duplicate ${kind} ${copy}` : `New ${kind}`, value: suggestion,
    action: copy ? "Duplicate" : "Create", check: taken(kind),
  });
  if (!name) return null;
  const { ok, data } = await api("/api/create", { method: "POST", body: { kind, name, copy } });
  if (!ok) { toast(data.error || `Couldn't create the ${kind}`, 3000); return null; }
  createdHere.add(docKey(kind, name));
  await refreshLibrary();
  if (open) await openDoc(kind, name);
  return name;
}

async function renameFile(kind, name) {
  const key = docKey(kind, name);
  if ((key === docKey(doc.kind, doc.name) && isDirty()) || docCache.get(key)?.dirty) {
    toast(`Save ${kind} ${name} before renaming it`, 3000);
    return;
  }
  const to = await askName({ title: `Rename ${kind} ${name}`, value: name, action: "Rename", check: n => n === name ? null : taken(kind)(n) });
  if (!to || to === name) return;
  const { ok, data } = await api("/api/rename", { method: "POST", body: { kind, from: name, to } });
  if (!ok) { toast(data.error || "Couldn't rename it", 3000); return; }
  // Files that referred to it were updated on disk: forget the unedited copies kept in memory
  for (const [k, e] of [...docCache]) if (!e.dirty || k === key) docCache.delete(k);
  trail = trail.map(t => t.kind === kind && t.name === name ? { kind, name: to } : t);
  const kept = { kind: doc.kind, name: doc.kind === kind && doc.name === name ? to : doc.name };
  await refreshLibrary();
  if (!isDirty()) {
    doc = { ...doc, ...kept };
    await load();
    history.replaceState(null, "", "#" + docKey(kept.kind, kept.name));
  }
  renderCrumbs();
  toast(kind === "agent" ? `Renamed; flows that use it now use ${to}` : kind === "flow" ? `Renamed; deployments and flows that run it now run ${to}` : "Renamed");
}

async function deleteFile(kind, name) {
  const uses = kind === "agent" ? library.flows.filter(f => (f.agents || []).includes(name)).map(f => `flow ${f.name}`)
    : kind === "flow" ? [...library.flows.filter(f => (f.flows || []).includes(name)).map(f => `flow ${f.name}`),
                         ...library.deployments.filter(d => (d.nodes || []).some(n => n.flow === name)).map(d => `deployment ${d.name}`)] : [];
  const warning = uses.length ? `\n\nIt's used by ${uses.join(", ")}.` : "";
  if (!confirm(`Delete ${kind} ${name}? This removes ${KIND_DEFS[kind].dir}/${name}.toml.${warning}`)) return;
  await api("/api/delete", { method: "POST", body: { kind, name } });
  docCache.delete(docKey(kind, name));
  trail = trail.filter(t => !(t.kind === kind && t.name === name));
  await refreshLibrary();
  if (doc.kind === kind && doc.name === name) {
    savedSig = signature();   // nothing left to save
    await openDoc(...firstDoc());
    docCache.delete(docKey(kind, name));
  }
}

function firstDoc() {
  if (library.focus && libraryHas("deployment", library.focus.deployment)) return ["deployment", library.focus.deployment];
  for (const kind of ["deployment", "flow", "agent"]) {
    const list = libraryList(kind);
    const pick = kind === "deployment" ? (list.find(d => d.name === "default") || list[0]) : list[0];
    if (pick) return [kind, pick.name];
  }
  return ["project", ""];
}

// ---------- sidebar ----------

const KIND_ICONS = {
  deployment: "M2.5 4.5h11v7h-11zM5 4.5V3h6v1.5M5.5 8h5",
  flow: "M3 4.5a1.5 1.5 0 1 0 0 .01M13 11.5a1.5 1.5 0 1 0 0 .01M4.5 4.5h4a2 2 0 0 1 2 2v3a2 2 0 0 0 2 2",
  agent: "M8 7.5a2.5 2.5 0 1 0 0-5 2.5 2.5 0 0 0 0 5zM3.5 13.5a4.5 4.5 0 0 1 9 0",
  project: "M3.5 3.5h9v9h-9zM6 6.5h4M6 9.5h4",
};

function renderLibrary() {
  const box = $("library-list");
  if (!box) return;
  box.replaceChildren();
  const currentKey = docKey(doc.kind, doc.name);
  if (library.focus) {
    box.append(h("div", { class: "lib-focus", title: "modulus config shows this deployment's files. Run it with --all to see everything" },
      h("span", {}, "Application"), h("b", {}, library.focus.deployment)));
  }
  const groups = [
    ["deployment", "Deployments", "What `modulus run` serves"],
    ["flow", "Flows", "Agents and how they pass work along"],
    ["agent", "Agents", "A model with a prompt, tools and memory"],
  ];
  for (const [kind, title, desc] of groups) {
    const section = h("div", { class: "lib-group" },
      h("div", { class: "lib-head", title: desc },
        h("span", {}, title),
        h("button", { class: "icon-btn", type: "button", title: `New ${kind}`, onclick: () => createFile(kind) }, icon("M8 3.5v9M3.5 8h9"))));
    const items = libraryList(kind).filter(i => inFocus(kind, i.name));
    for (const item of items) section.append(libraryRow(kind, item, currentKey));
    if (!items.length) section.append(h("button", { class: "lib-empty", type: "button", onclick: () => createFile(kind) }, `+ New ${kind}`));
    box.append(section);
  }
  const others = groups.flatMap(([kind]) => libraryList(kind).filter(i => !inFocus(kind, i.name)).map(item => [kind, item]));
  if (others.length) {
    const section = h("div", { class: "lib-group lib-others" },
      h("button", { class: "lib-head lib-toggle", type: "button", onclick: () => { othersOpen = !othersOpen; renderLibrary(); } },
        h("span", {}, `${othersOpen ? "▾" : "▸"} Everything else in ${library.directory}`), h("span", { class: "lib-count" }, others.length)));
    if (othersOpen) for (const [kind, item] of others) section.append(libraryRow(kind, item, currentKey));
    box.append(section);
  }
  const vars = h("button", {
    class: "lib-item project" + (currentKey === docKey("project", "") ? " current" : ""), type: "button",
    onclick: () => openDoc("project", ""),
  }, h("span", { class: "lib-icon" }, icon(KIND_ICONS.project)), h("span", { class: "lib-name" }, "Variables"),
    h("span", { class: "lib-sub" }, library.vars?.length ? `${library.vars.length} in modulus.toml` : "modulus.toml"));
  box.append(h("div", { class: "lib-group" }, vars));
}

function libraryRow(kind, item, currentKey) {
  const key = docKey(kind, item.name);
  const current = key === currentKey;
  const dirty = current ? isDirty() : docCache.get(key)?.dirty;
  const sub = kind === "agent" ? [item.model, item.tools?.length ? `${item.tools.length} tool${item.tools.length > 1 ? "s" : ""}` : null].filter(Boolean).join(" · ")
    : kind === "flow" ? (item.agents || []).join(" → ")
    : (item.nodes || []).filter(n => ["api", "web", "terminal"].includes(n.type)).map(n => n.type).join(" · ") + (item.port ? ` :${item.port}` : "");
  const menuBtn = h("button", { class: "icon-btn lib-more", type: "button", title: "More", onclick: e => { e.stopPropagation(); fileMenu(kind, item.name, e.currentTarget); } },
    icon("M4 8h.01M8 8h.01M12 8h.01"));
  return h("div", {
    class: "lib-item" + (current ? " current" : ""), role: "button", tabindex: "0", title: item.description || item.error || "",
    onclick: () => openDoc(kind, item.name),
    onkeydown: e => { if (e.key === "Enter") openDoc(kind, item.name); },
    ondblclick: e => { e.preventDefault(); renameFile(kind, item.name); },
  },
    h("span", { class: "lib-icon", style: { "--tc": `var(--c-${kind === "flow" ? "dflow" : kind})` } }, icon(KIND_ICONS[kind])),
    h("span", { class: "lib-name" }, item.name),
    dirty ? h("span", { class: "lib-dirty", title: "Unsaved changes" }) : null,
    item.error ? h("span", { class: "lib-issues bad", title: item.error }, "!") : item.issues ? h("span", { class: "lib-issues", title: `${item.issues} issue${item.issues > 1 ? "s" : ""}` }, item.issues) : null,
    menuBtn,
    sub ? h("span", { class: "lib-sub" }, sub) : null,
  );
}

function fileMenu(kind, name, anchor) {
  const pop = $("file-menu");
  const r = anchor.getBoundingClientRect();
  const item = (label, fn, cls = "") => h("button", { class: "menu-item " + cls, type: "button", onclick: () => { pop.hidden = true; fn(); } }, h("span", { class: "name" }, label));
  pop.replaceChildren(
    item("Open", () => openDoc(kind, name)),
    item("Rename…", () => renameFile(kind, name)),
    item("Duplicate…", () => createFile(kind, { copy: name })),
    item("Delete…", () => deleteFile(kind, name), "danger"),
  );
  pop.style.left = r.left + "px";
  pop.style.top = r.bottom + 4 + "px";
  pop.hidden = false;
}

document.addEventListener("pointerdown", e => {
  if (!e.target.closest("#file-menu, .lib-more")) $("file-menu").hidden = true;
});

$("prompt-text").addEventListener("input", updatePromptMeta);
$("prompt-text").addEventListener("keydown", codeKeydown);
$("prompt-cancel").addEventListener("click", () => closePromptEditor());
$("prompt-save").addEventListener("click", () => savePromptEditor());
$("prompt-editor").addEventListener("pointerdown", e => { if (e.target.id === "prompt-editor") closePromptEditor(); });

// ---------- breadcrumbs ----------

function renderCrumbs() {
  const box = $("crumbs-trail");
  if (!box) return;
  box.replaceChildren();
  const path = trail.length ? trail : [{ kind: doc.kind, name: doc.name }];
  path.forEach((t, i) => {
    if (i) box.append(h("span", { class: "crumb-sep" }, "›"));
    const current = t.kind === doc.kind && t.name === doc.name;
    box.append(h("button", {
      class: "crumb-btn" + (current ? " current" : ""), type: "button",
      title: t.kind === "project" ? "modulus.toml" : `${KIND_DEFS[t.kind].dir}/${t.name}.toml`,
      onclick: () => current ? null : openDoc(t.kind, t.name, { from: true }),
    }, h("span", { class: "crumb-kind" }, t.kind === "project" ? "vars" : t.kind), t.kind === "project" ? "modulus.toml" : t.name));
  });
  $("crumb-dir").textContent = library.directory;
}

// ---------- apply ----------

// Deployments `modulus run` is serving from this project: [{deployment, port}]
let running = [];

function renderApply() {
  const btn = $("apply-btn");
  if (!btn) return;
  $("apply-dot").hidden = !running.length;
  btn.title = running.length
    ? `Save, then update ${running.map(r => `${r.deployment} (port ${r.port})`).join(", ")} without restarting (${isMac ? "⌘↵" : "Ctrl ↵"})`
    : "Save. No deployment is running: start one with modulus run, then Apply updates it without restarting";
}

// Save the open file and every other file with unsaved edits. Returns false if one couldn't be saved.
async function saveAll() {
  if (isDirty() && !(await save())) return false;
  for (const [key, entry] of [...docCache]) {
    if (!entry.dirty || key === docKey(doc.kind, doc.name)) continue;
    const body = {
      kind: entry.doc.kind, name: entry.doc.name, mtime: entry.doc.mtime,
      blocks: entry.blocks.map(b => ({ section: b.section, name: b.name, values: b.values })),
      renames: entry.blocks.filter(b => b.orig && b.orig !== b.name).map(b => ({ section: b.section, from: b.orig, to: b.name })),
    };
    const { ok, status } = await api("/api/save", { method: "POST", body });
    if (!ok) {
      // Open it, so its conflict banner (or error) shows
      await openDoc(entry.doc.kind, entry.doc.name);
      if (status !== 409) toast(`Couldn't save ${entry.doc.file}`);
      else save();
      return false;
    }
    docCache.delete(key);   // read again from disk when it's opened
  }
  await refreshLibrary();
  return true;
}

let applying = false;
async function applyRunning() {
  if (applying) return;
  applying = true;
  const btn = $("apply-btn");
  btn.classList.add("busy");
  try {
    if (!(await saveAll())) return;
    if (!running.length) { toast("Saved. No deployment is running: start one with modulus run", 3200); return; }
    toast("Updating the running deployment…", 60000);
    const { ok, data } = await api("/api/apply", { method: "POST", body: {} });
    if (!ok) { toast("Couldn't reach the editor server", 3000); return; }
    const failed = data.results.filter(r => !r.ok);
    if (failed.length) {
      const r = failed[0];
      const problems = r.problems || [];
      const what = r.started ? `${r.deployment} couldn't start` : `${r.deployment} wasn't updated (it keeps running as before)`;
      showBanner(`${what}: ${problems[0] || "unknown error"}` +
        (problems.length > 1 ? ` (+${problems.length - 1} more; see modulus verify)` : ""), [["Dismiss", hideBanner]]);
      $("banner").title = problems.join("\n");
      toast("Not applied", 1500);
      return;
    }
    const parts = data.results.map(r => r.started ? `${r.deployment} started${r.port ? ` on port ${r.port}` : ""}` : r.changed?.length
      ? `${r.deployment} updated (${r.changed.length} file${r.changed.length > 1 ? "s" : ""})` : `${r.deployment} already up to date`);
    const notes = data.results.flatMap(r => r.notes || []);
    toast(parts.join(" · ") + (notes.length ? ` · ${notes[0]}` : ""), notes.length ? 5000 : 2600);
  } finally {
    applying = false;
    btn.classList.remove("busy");
  }
}

$("apply-btn").addEventListener("click", applyRunning);

// ---------- outside edits ----------

// Pick up edits made to the project's files outside the editor
async function poll() {
  try {
    const live = await api("/api/running");
    if (live.ok && JSON.stringify(live.data) !== JSON.stringify(running)) { running = live.data; renderApply(); }
    const { ok, data } = await api("/api/mtimes");
    if (ok) {
      const changed = JSON.stringify(data) !== JSON.stringify(mtimes);
      const before = mtimes;
      mtimes = data;
      if (changed && Object.keys(before).length) {
        // Unedited files kept in memory are simply forgotten and re-read when opened
        for (const [key, e] of [...docCache]) if (!e.dirty && data[e.doc.file] !== e.doc.mtime) docCache.delete(key);
        await refreshLibrary();
        const now = data[doc.file] ?? 0;
        if (now !== doc.mtime && !ui.banner) {
          if (isDirty()) {
            showBanner(`${doc.file} changed on disk.`, [
              ["Reload", () => { hideBanner(); load(); }],
              ["Keep mine", () => { doc.mtime = now; hideBanner(); }],
            ]);
          } else if (now || doc.kind === "project") {
            const wasBroken = !!fileError;
            await load();
            if (!wasBroken && !fileError) toast("Reloaded from disk");
          } else {
            toast(`${doc.file} was deleted`);
            await openDoc(...firstDoc());
          }
        }
      }
    }
  } catch (_) { /* server stopped; keep the page as it is */ }
  setTimeout(poll, 1200);
}

async function boot() {
  renderApply();
  await refreshLibrary();
  const [kind, ...rest] = decodeURIComponent(location.hash.slice(1)).split("/");
  const name = rest.join("/");
  if ((kind === "project") || (KIND_DEFS[kind] && libraryHas(kind, name))) await openDoc(kind, name);
  else await openDoc(...firstDoc());
  const { data } = await api("/api/mtimes");
  mtimes = data || {};
  setTimeout(poll, 1200);
}

boot();
