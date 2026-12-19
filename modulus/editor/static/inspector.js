/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

"use strict";

// The inspector, the edge inspector, and the prompt and file editors.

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

// A secret setting holds a reference to the project's secret store ("@secret:NAME"), so the value never
// enters the file. The value is typed into a masked box and goes to the editor's server, which keeps it in
// .modulus/secrets/ and answers with names only: nothing here can read a value back
function secretEditor(b, f) {
  const v = b.values[f.key];
  const saved = typeof v === "string" && v.startsWith("@secret:") ? v.slice("@secret:".length) : null;
  const names = library.secrets || [];
  // What is shown under the picker: nothing, the typed reference, a name and value to keep, or a new value for the chosen name
  let view = saved !== null ? "saved" : v !== undefined && v !== "" ? "ref" : "none";
  const box = h("div", { class: "secret" });
  const suggestion = () => (f.key === "api_key" && b.values.type ? `${b.values.type}_${f.key}` : `${b.name || b.section}_${f.key}`)
    .toUpperCase().replace(/[^A-Z0-9_]/g, "_").replace(/^[^A-Z]+/, "S_");

  async function keep(name, value) {
    const res = await api("/api/secrets", { method: "POST", body: { name, value } });
    if (!res.ok) { toast(res.data.error || "Couldn't keep the secret", 3000); return false; }
    library.secrets = res.data.names;
    return true;
  }
  const masked = () => h("input", { class: "input", type: "password", autocomplete: "new-password", spellcheck: false,
                                    placeholder: "Paste the value", "data-1p-ignore": "" });

  function draw() {
    box.replaceChildren();
    const current = view === "saved" ? saved : view === "ref" ? "::ref" : view === "new" ? "::new" : "";
    const select = h("select", { class: "select", "aria-label": f.key },
      h("option", { value: "" }, "Not set"),
      names.map(n => h("option", { value: n, selected: n === current }, n)),
      saved !== null && !names.includes(saved) ? h("option", { value: saved, selected: true }, `${saved} (missing)`) : null,
      h("option", { value: "::ref", selected: current === "::ref" }, "A reference (@env:NAME, @file:path)"),
      h("option", { value: "::new", selected: current === "::new" }, "New secret…"));
    select.value = current;
    select.addEventListener("change", () => {
      const pick = select.value;
      if (pick === "::new") { view = "new"; return draw(); }
      if (pick === "::ref") { view = "ref"; return draw(); }
      view = pick ? "saved" : "none";
      setValue(b, f.key, pick ? `@secret:${pick}` : undefined);
      renderInspector();
    });
    box.append(select);

    if (view === "ref") {
      const input = h("input", { class: "input", spellcheck: false, placeholder: f.placeholder || "@env:NAME", value: saved === null && typeof v === "string" ? v : "" });
      input.addEventListener("input", () => setValue(b, f.key, input.value === "" ? undefined : input.value, `${b.id}:${f.key}`));
      box.append(input);
    } else if (view === "new" || view === "replace") {
      const name = h("input", { class: "input", spellcheck: false, placeholder: "NAME", value: view === "replace" ? saved : suggestion(), readOnly: view === "replace" || null });
      const value = masked();
      const go = h("button", { class: "btn primary", type: "button" }, "Save secret");
      go.addEventListener("click", async () => {
        if (!name.value.trim() || !value.value) return toast("Give the secret a name and a value", 2500);
        go.disabled = true;
        const ok = await keep(name.value.trim(), value.value);
        value.value = "";
        go.disabled = false;
        if (!ok) return;
        view = "saved";
        setValue(b, f.key, `@secret:${name.value.trim()}`);
        renderInspector();
      });
      box.append(h("div", { class: "secret-row" }, name), h("div", { class: "secret-row" }, value, go));
    } else if (view === "saved") {
      box.append(h("div", { class: "secret-row" },
        h("span", { class: "hint" }, names.includes(saved) ? "Saved. The value is never shown." : "Not saved yet: replace it to set a value."),
        h("button", { class: "btn", type: "button", onclick: () => { view = "replace"; draw(); } }, "Replace value"),
        h("button", { class: "btn danger", type: "button", onclick: async () => {
          if (!confirm(`Delete the secret ${saved}? Anything that references it stops working.`)) return;
          const res = await api("/api/secrets/delete", { method: "POST", body: { name: saved } });
          if (!res.ok) return toast(res.data.error || "Couldn't delete it", 3000);
          library.secrets = res.data.names;
          renderInspector();
        } }, "Delete")));
    }
  }
  draw();
  return box;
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
    case "secret": wrap.append(labelFor(b, f), secretEditor(b, f)); if (f.hint) wrap.append(h("div", { class: "hint" }, f.hint)); break;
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

