/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

"use strict";

// The chat page `modulus run` serves for a chat node. It finds its node in /_modulus/info by
// path, sends each message as POST <path> {message, session_id}, and shows the answer with the
// trace of every flow and step that produced it. The side panel inspects the agents' memories.

const $ = id => document.getElementById(id);
const ICON_X = "M4.5 4.5l7 7M11.5 4.5l-7 7";
const ICON_CHEV = "M6 4l4 4-4 4";
const OUTPUT_CLIP = 600;   // step outputs longer than this start collapsed

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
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
function icon(d) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", d);
  svg.append(path);
  return svg;
}

// Chats are kept in this browser (localStorage), one list per chat page. Storage can be
// unavailable (private windows, blocked storage): the page then keeps chats until it's closed.
const store = {
  get(key) { try { return JSON.parse(localStorage.getItem(key)); } catch (_) { return null; } },
  set(key, value) { try { localStorage.setItem(key, JSON.stringify(value)); return true; } catch (_) { return false; } },
};

const MAX_CHATS = 50;
const MAX_MESSAGES = 100;

// The page talks to one chat node of one running deployment at a time (the "target"), chosen in
// the dropdown at the top left. Each target has its own list of chats.
const state = {
  deployments: [],     // from /_modulus/deployments: {deployment, port, version, chats: [{name, title, path, flows}], home}
  key: null,           // the target: "<deployment>/<chat node>"
  info: null,          // the target's deployment
  node: null,          // the target's chat node
  error: null,
  lists: {},           // key -> {chats, current}: each target's chats, newest first
  chat: null,          // the open chat (not in its list until its first message)
  activity: false,     // show which agent is working while a reply is on its way
};
// The open target's chats: {id, title, updated, thread}; id is the session_id sent with each message
Object.defineProperty(state, "chats", {
  get: () => listFor(state.key).chats,
  set: chats => { listFor(state.key).chats = chats; },
});

const storeKey = key => `modulus-chats:${key}`;
const newChat = () => ({ id: "chat-" + Math.random().toString(36).slice(2, 10), title: "", updated: Date.now(), thread: [] });

function listFor(key) {
  if (!state.lists[key]) {
    const saved = key ? store.get(storeKey(key)) : null;
    state.lists[key] = {
      chats: (Array.isArray(saved?.chats) ? saved.chats : []).filter(c => c && c.id && Array.isArray(c.thread)),
      current: saved?.current,
    };
  }
  return state.lists[key];
}

function persist(key = state.key) {
  if (!key) return;
  const list = listFor(key);
  if (key === state.key) list.current = state.chat?.id;
  // Finished messages only; the oldest chats go first if storage is full
  let chats = list.chats.slice(0, MAX_CHATS).map(c => ({ ...c, thread: c.thread.filter(m => !m.pending).slice(-MAX_MESSAGES) }));
  while (!store.set(storeKey(key), { chats, current: list.current }) && chats.length > 1) chats = chats.slice(0, -1);
}

// ---------- api ----------

async function getJSON(path, options = {}) {
  const res = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json" },
    body: options.body && JSON.stringify(options.body),
  });
  const text = await res.text();
  let data;
  try { data = JSON.parse(text); } catch (_) { data = text; }
  return { ok: res.ok, status: res.status, data };
}

function detail(data) {
  if (data && typeof data === "object" && "detail" in data) return typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
  return typeof data === "string" ? data : JSON.stringify(data);
}

// ---------- boot ----------

async function boot() {
  setActivity(!!store.get("modulus-chats:activity"));
  if (store.get("modulus-chats:hidden") || window.matchMedia("(max-width: 760px)").matches) toggleChats(false);

  try {
    const { ok, data } = await getJSON("/_modulus/deployments");
    if (!ok) throw new Error(detail(data));
    state.deployments = data;
  } catch (e) {
    state.error = `Couldn't read the deployments: ${e.message}`;
  }
  const key = initialTarget();
  if (key) selectTarget(key, { quiet: true });
  else if (!state.error) state.error = "None of the running deployments has a chat node. Add one in modulus config, then Apply.";
  renderTargets();
  render();
  $("input").focus();
  setInterval(checkVersion, 2000);
}

const targetKey = (deployment, chat) => `${deployment}/${chat}`;

// Which chat to open: the one the URL names, the one whose path this is, the last one used,
// or the first chat of this port's deployment (or of any)
function initialTarget() {
  const valid = key => state.deployments.some(d => d.chats.some(c => targetKey(d.deployment, c.name) === key));
  const params = new URLSearchParams(location.search);
  if (params.get("deployment")) {
    const d = state.deployments.find(d => d.deployment === params.get("deployment"));
    const chat = d && (d.chats.find(c => c.name === params.get("chat")) || d.chats[0]);
    if (chat) return targetKey(d.deployment, chat.name);
  }
  const path = location.pathname.replace(/\/+$/, "") || "/";
  const home = state.deployments.find(d => d.home);
  const byPath = path !== "/" && home?.chats.find(c => (c.path.replace(/\/+$/, "") || "/") === path);
  if (byPath) return targetKey(home.deployment, byPath.name);
  const last = store.get("modulus-chats:last");
  if (last && valid(last)) return last;
  for (const d of [home, ...state.deployments].filter(Boolean)) if (d.chats.length) return targetKey(d.deployment, d.chats[0].name);
  return null;
}

// Open a target: its deployment and chat node, and its own list of chats
function selectTarget(key, { quiet = false } = {}) {
  if (state.chat && state.key) persist();
  state.key = key;
  useTarget();
  const list = listFor(key);
  state.chat = list.chats.find(c => c.id === list.current) || newChat();
  store.set("modulus-chats:last", key);
  const [deployment, chat] = key.split("/");
  history.replaceState(null, "", `/?deployment=${encodeURIComponent(deployment)}&chat=${encodeURIComponent(chat)}`);
  $("updated").hidden = true;
  if (!quiet) { renderTargets(); render(); $("input").focus(); }
}

// Point state.info / state.node at the target in the latest deployment list
function useTarget() {
  const [deployment, chat] = (state.key || "/").split("/");
  state.info = state.deployments.find(d => d.deployment === deployment) || null;
  state.node = state.info?.chats.find(c => c.name === chat) || null;
  state.error = state.node ? null : state.info
    ? `Deployment ${deployment} has no chat node named ${chat} anymore.`
    : `Deployment ${deployment} isn't running anymore.`;
  $("crumb-title").textContent = state.node?.title && state.node.title !== chat ? state.node.title : "";
  document.title = `${state.node?.title || deployment} · modulus`;
  updateAttach();
}

// The dropdown at the top left: every running deployment, one entry per chat node
function renderTargets() {
  const select = $("target");
  select.replaceChildren();
  for (const d of state.deployments) {
    if (!d.chats.length) {
      select.append(h("option", { value: "", disabled: true }, `${d.deployment} (no chat)`));
      continue;
    }
    for (const c of d.chats) {
      const label = d.chats.length > 1 ? `${d.deployment} · ${c.title || c.name}` : d.deployment;
      select.append(h("option", { value: targetKey(d.deployment, c.name), selected: targetKey(d.deployment, c.name) === state.key }, label));
    }
  }
  if (!state.deployments.length) select.append(h("option", { value: "" }, "No deployments"));
  select.disabled = !state.key;
  select.title = state.info ? `${state.info.deployment} on port ${state.info.port}` : "";
}

// Notice when a deployment is updated (Apply in the editor, or modulus apply): the next message
// uses the new version, and a small note says so
async function checkVersion() {
  if (document.hidden || !state.deployments.length) return;
  let list;
  try {
    const { ok, data } = await getJSON("/_modulus/deployments");
    if (!ok) return;
    list = data;
  } catch (_) { return; }   // modulus run stopped or is restarting
  const before = state.info;
  const errorBefore = state.error;
  state.deployments = list;
  useTarget();
  renderTargets();
  if (state.info && before && state.info.version !== before.version) showUpdated(state.info);
  renderSub(); renderChats(); renderBusy();
  if (pending()) return;
  updateSend();
  // Rebuilding the messages would scroll to the bottom and close what's open (thoughts, traces),
  // so only when what they show depends on the deployment: an error, or an empty chat's intro
  if (state.error !== errorBefore || !state.chat.thread.length) renderThread();
}

function showUpdated(status) {
  const pill = $("updated");
  const time = new Date(status.updated * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  pill.textContent = `updated ${time}`;
  pill.title = ["Deployment updated. New messages use the new version.", ...(status.changed || []), ...(status.notes || [])].join("\n");
  pill.hidden = false;
  pill.classList.remove("fresh");
  void pill.offsetWidth;
  pill.classList.add("fresh");
  const files = status.changed || [];
  toast(files.length ? `Updated: ${files.slice(0, 3).join(", ")}${files.length > 3 ? ` +${files.length - 3}` : ""}` : "Deployment updated", 3000);
}

// ---------- rendering ----------

function render({ keepScroll = false } = {}) {
  renderChats();
  renderSub();
  renderThread({ keepScroll });
  updateSend();
  renderBusy();
}

function renderSub() {
  const sub = $("sub");
  sub.replaceChildren();
  if (!state.node) return;
  const flows = state.node.flows || [];
  sub.append(h("span", { class: "method" }, "POST"), `:${state.info.port}${state.node.path}`);
  if (flows.length) sub.append(h("span", { class: "flow", title: flows.join(" → ") }, flows.join(" → ")));
  sub.append(h("span", { class: "session", title: "Sent as session_id: agents with conversation memory see this chat's earlier turns" }, state.chat.id));
}

// Ends scrolled to the bottom, or with keepScroll where it was, unless it was at the bottom already
function renderThread({ keepScroll = false } = {}) {
  const log = $("log");
  const top = log.scrollTop;
  const atBottom = log.scrollHeight - top - log.clientHeight < 40;
  log.replaceChildren();
  if (state.error) {
    log.append(h("div", { class: "empty" }, h("div", { class: "title" }, "This chat isn't available"), h("div", { class: "msg-error" }, state.error)));
    return;
  }
  if (!state.chat.thread.length) {
    const flows = state.node?.flows || [];
    log.append(h("div", { class: "empty" },
      h("div", { class: "title" }, state.node?.title || "Chat"),
      flows.length ? h("div", {}, `Each message runs ${flows.join(" → ")}.`) : null,
      h("div", {}, "Agents with conversation memory see the earlier messages in this chat. New chat starts over."),
    ));
    return;
  }
  for (const m of state.chat.thread) log.append(m.role === "user" ? h("div", { class: "msg-user" }, m.text) : botMessage(m));
  log.scrollTop = keepScroll && !atBottom ? top : log.scrollHeight;
}

// The picker's earliest choice: now, to the minute, as the local "YYYY-MM-DDTHH:MM" a datetime-local input takes
function localNow() {
  const d = new Date();
  d.setSeconds(0, 0);
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

// A question a tool put to the person (an approval, usually): the choices as buttons, and a line to type
// something else. A question that wants a day and time (kind "datetime") also gets a picker. The answer
// goes back to the request, which is waiting on it
function askCard(ask) {
  const send = answer => answerAsk(ask, answer);
  const picker = ask.kind !== "datetime" ? null : (() => {
    const when = h("input", { type: "datetime-local", min: localNow(), step: 900, "aria-label": "Date and time", disabled: ask.answering || null });
    const confirm = h("button", { type: "button", class: "primary", disabled: ask.answering || null }, "Confirm");
    confirm.addEventListener("click", () => { if (when.value && when.value >= localNow()) send(when.value); else toast("Pick a date and time that hasn't passed", 2500); });
    return h("div", { class: "ask-when" }, when, confirm);
  })();
  const reply = h("input", { type: "text", placeholder: "Or type a reply", disabled: ask.answering || null });
  reply.addEventListener("keydown", e => { if (e.key === "Enter" && reply.value.trim()) send(reply.value.trim()); });
  return h("div", { class: "ask-card", "data-ask": ask.id, role: "alertdialog", "aria-label": "Waiting for your answer" },
    h("div", { class: "ask-label" }, "Waiting for you"),
    h("div", { class: "ask-question" }, ask.question),
    picker,
    ask.choices.length ? h("div", { class: "ask-choices" }, ask.choices.map((choice, i) => {
      const btn = h("button", { type: "button", class: i === 0 && !picker ? "primary" : "", disabled: ask.answering || null }, choice);
      btn.addEventListener("click", () => send(choice));
      return btn;
    })) : null,
    h("div", { class: "ask-reply" }, reply, (() => {
      const btn = h("button", { type: "button", disabled: ask.answering || null }, "Send");
      btn.addEventListener("click", () => { if (reply.value.trim()) send(reply.value.trim()); });
      return btn;
    })()));
}

async function answerAsk(ask, answer) {
  if (ask.answering) return;
  ask.answering = true;
  const bot = state.chat.thread.find(m => m.pending && (m.asks || []).includes(ask));
  if (bot) updatePending(bot);
  try {
    const res = await fetch(`/_modulus/deployments/${encodeURIComponent(state.info.deployment)}/answer/${encodeURIComponent(ask.id)}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ answer }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
  } catch (e) {
    ask.answering = false;
    toast(`Couldn't send your answer: ${e.message}`, 3000);
    if (bot) updatePending(bot);
  }
}

// Paths a tool saved for download (/_modulus/files/...) become links; the rest of the text stays text
function withFileLinks(text) {
  const parts = [];
  let last = 0;
  for (const m of text.matchAll(/\/_modulus\/files\/[^\s)>\]]+/g)) {
    parts.push(text.slice(last, m.index), h("a", { href: m[0], target: "_blank", rel: "noopener" }, m[0].split("/").pop()));
    last = m.index + m[0].length;
  }
  parts.push(text.slice(last));
  return parts;
}

function botMessage(m) {
  const el = h("div", { class: "msg-bot" });
  if (m.pending) {
    el.dataset.pending = "1";
    const flows = state.node?.flows || [];
    const working = m.progress?.current;
    el.append(h("div", { class: "thinking" },
      h("span", { class: "dots" }, h("i"), h("i"), h("i")),
      m.stopping ? h("span", {}, "Stopping…")
        : working ? h("span", {}, h("b", {}, working.agent || working.step), ` ${doing(working)}`,
                      progressText(working) ? h("span", { class: "act-progress" }, progressText(working)) : null)
        : flows.length ? `Running ${flows.join(" → ")}` : "Waiting for a response",
      clock(m.started), working ? quiet(working) : null));
    for (const ask of m.asks || []) el.append(askCard(ask));
    if (m.progress && state.activity) el.append(activityList(m.progress));
    else if (working) {
      const recent = timeline({ timeline: (working.timeline || []).slice(-3) });
      if (recent) el.append(recent);
      const live = liveStep(working);
      if (live) el.append(live);
    }
    return el;
  }

  const r = m.response || {};
  if (r.stopped) {
    el.append(h("div", { class: "msg-empty" }, "Stopped." + (r.trace?.length ? " The trace shows what ran before." : "")));
  } else if (r.error) {
    el.append(h("div", { class: "msg-error" }, r.error));
  } else if (r.output == null) {
    el.append(h("div", { class: "msg-error" }, "Nothing is connected back to this chat node, so there's no answer. Connect a flow's output to it in the deployment."));
  } else if (r.output === "") {
    el.append(h("div", { class: "msg-empty" }, "The flow answered with nothing. Open the trace to see what each step did."));
  } else {
    el.append(h("div", { class: "msg-text msg-output" }, typeof r.output === "string" ? withFileLinks(r.output) : JSON.stringify(r.output, null, 2)));
  }

  const trace = r.trace || [];
  const count = list => list.reduce((n, st) => n + 1 + count(st.trace || []), 0);
  const steps = trace.reduce((n, f) => n + count(f.steps || []), 0);
  const traceEl = h("div", { class: "trace", hidden: !m.traceOpen });
  if (m.traceOpen) fillTrace(traceEl, trace);

  const curl = h("pre", { class: "curl", hidden: true }, curlFor(m.body));
  const meta = h("div", { class: "msg-meta" });
  if (r.elapsed != null) meta.append(h("span", {}, `${Number(r.elapsed).toFixed(1)}s`));
  if (r.status && r.status >= 400) meta.append(h("span", {}, `HTTP ${r.status}`));
  if (steps) {
    const btn = h("button", {
      type: "button", class: m.traceOpen ? "on" : "",
      onclick: () => {
        m.traceOpen = !m.traceOpen;
        btn.classList.toggle("on", m.traceOpen);
        traceEl.hidden = !m.traceOpen;
        if (m.traceOpen && !traceEl.childElementCount) fillTrace(traceEl, trace);
      },
    }, `trace · ${steps} step${steps === 1 ? "" : "s"}`);
    meta.append(btn);
  }
  meta.append(
    h("button", { type: "button", onclick: () => { curl.hidden = !curl.hidden; } }, "curl"),
    h("button", { type: "button", onclick: () => copy(curlFor(m.body).replace(/ \\\n\s+/g, " "), "Copied curl command") }, "copy curl"),
  );
  el.append(meta, curl, traceEl);
  return el;
}

function fillTrace(el, trace) {
  for (const f of trace) {
    const box = h("div", { class: "trace-flow" },
      h("div", { class: "trace-flow-head" }, h("b", {}, f.flow), f.node !== f.flow ? h("span", {}, `node ${f.node}`) : null,
        f.elapsed != null ? h("span", {}, `${Number(f.elapsed).toFixed(1)}s`) : null));
    for (const st of f.steps || []) box.append(stepCard(st));
    el.append(box);
  }
}

function stepCard(st) {
  if (st.step == null && st.error) return h("div", { class: "step" }, h("div", { class: "msg-error" }, st.error));
  const node = !st.agent && st.type && st.type !== "agent";
  const card = h("div", { class: "step" + (st.error ? " failed" : "") }, h("div", { class: "step-head" },
    h("span", { class: "agent" }, st.agent || st.step),
    !node && st.step !== st.agent ? h("span", { class: "stepname" }, `as ${st.step}`) : null,
    node ? h("span", { class: "node-type" }, st.type) : h("span", { class: "model" }, st.model || ""),
    st.round > 1 ? h("span", { class: "round" }, `round ${st.round}`) : null,
    st.attempts > 1 ? h("span", { class: "round" }, `${st.attempts} attempts`) : null,
    st.tokens ? h("span", { class: "tokens", title: `${st.tokens.input} tokens sent over ${st.turns?.length || 1} model call(s), ${st.tokens.output} written` +
        (st.tokens.context ? `\nThe biggest request filled ${st.tokens.context_used} of ${st.tokens.context} tokens of context (num_ctx)` : "") },
      st.tokens.context ? `context ${Math.round(st.tokens.context_used * 100 / st.tokens.context)}%` : `${kTokens(st.tokens.input)} in`,
      ` · ${kTokens(st.tokens.output)} out`) : null,
    st.elapsed != null ? h("span", { class: "secs" }, `${Number(st.elapsed).toFixed(1)}s`) : null,
  ));

  if (st.thinking) card.append(thoughts(st.thinking, st.thoughtSecs, st));
  if (st.truncated) {
    card.append(h("div", { class: "route dropped" }, h("span", {},
      st.thinking && !String(st.output || "").trim()
        ? "ran out of tokens while thinking, before answering: raise max_tokens in the agent's LLM"
        : "the reply was cut off at max_tokens")));
  }
  for (const w of st.warnings || []) card.append(h("div", { class: "tl-warning" }, "⚠ ", w));
  const events = st.memory || [];
  for (const e of events.filter(e => e.direction === "recall")) card.append(memEvent(e));
  const toolCall = t => {
    const res = h("span", { class: "res", title: "Click to expand", onclick: () => res.classList.toggle("open") }, String(t.result ?? ""));
    return h("div", { class: "tool-call" + (t.is_error ? " error" : "") },
      h("span", { class: "sig" }, h("b", {}, t.name), `(${t.arguments == null ? "?" : JSON.stringify(t.arguments)})`),
      res);
  };
  const calls = st.tool_calls || [];
  if ((st.turns || []).length > 1) {
    // Model call by model call: what it wrote, then the tools it called
    for (const turn of st.turns) {
      const tokens = turn.input_tokens != null ? ` · ${kTokens(turn.input_tokens)} in · ${kTokens(turn.output_tokens)} out` : "";
      card.append(h("div", { class: "turn-head" }, `turn ${turn.turn}`, h("span", {}, `${Number(turn.elapsed || 0).toFixed(1)}s${tokens}`)));
      if (turn.text) card.append(h("div", { class: "tl-note" }, turn.text));
      for (const i of turn.calls || []) if (calls[i]) card.append(toolCall(calls[i]));
    }
  } else {
    for (const t of calls) card.append(toolCall(t));
  }
  for (const e of events.filter(e => e.direction !== "recall")) card.append(memEvent(e));

  if (st.error) card.append(h("div", { class: "msg-error" }, st.error));
  const out = String(st.output ?? "");
  if (out) {
    const long = out.length > OUTPUT_CLIP;
    const text = h("div", { class: "step-out" + (long ? " clipped" : "") }, out);
    card.append(text);
    if (long) {
      const more = h("button", { class: "more", type: "button", onclick: () => {
        const clipped = text.classList.toggle("clipped");
        more.textContent = clipped ? "show all" : "show less";
      } }, "show all");
      card.append(more);
    }
  }

  if (st.route) {
    const target = st.route.to === "@exit" ? "exit" : st.route.to;
    const how = { matched: "matched its condition", agent: "chosen by the agent", fallback: "fallback" }[st.route.how] || st.route.how;
    card.append(h("div", { class: "route" }, h("span", {}, "route ", h("b", {}, st.route.label), ` → ${target} `, h("span", { class: "how" }, `(${how})`))));
  } else if (st.exit) {
    card.append(h("div", { class: "route" }, h("span", {}, st.error ? "→ ended the flow with the error" : "→ exit")));
  } else if ((st.next || []).length) {
    card.append(h("div", { class: "route" }, h("span", {}, `${st.error ? "error → " : "→ "}${st.next.join(", ")}`)));
  }
  if ((st.skipped || []).length) {
    card.append(h("div", { class: "route skipped" }, h("span", {}, `not to ${st.skipped.join(", ")}: condition didn't hold`)));
  }
  for (const d of st.dropped || []) {
    card.append(h("div", { class: "route dropped" }, h("span", {}, `didn't go back to ${d}: max_rounds reached`)));
  }
  if (st.flow && (st.trace || []).length) {
    // A flow step: what each step of the flow it ran did
    const inner = h("div", { class: "trace-flow nested" }, h("div", { class: "trace-flow-head" }, "flow ", h("b", {}, st.flow)));
    for (const s of st.trace) inner.append(stepCard(s));
    card.append(inner);
  }
  return card;
}

function memEvent(e) {
  const save = e.direction !== "recall";
  return h("div", { class: "mem-event" + (e.is_error ? " error" : "") },
    h("span", {}, h("span", { class: "sig" }, h("b", {}, e.memory), save ? " ← " : " → "), h("span", { class: "res" }, e.detail)));
}

function curlFor(body) {
  // The chat node's own endpoint, on its deployment's port
  const url = `${location.protocol}//${location.hostname}:${state.info?.port || location.port}${state.node?.path || ""}`;
  const data = JSON.stringify(body || {}).replace(/'/g, "'\\''");
  return `curl -X POST ${url} \\\n     -H "Content-Type: application/json" \\\n     -d '${data}'`;
}

function copy(text, message) {
  const done = () => toast(message);
  if (navigator.clipboard?.writeText) navigator.clipboard.writeText(text).then(done, () => fallbackCopy(text, done));
  else fallbackCopy(text, done);
}
function fallbackCopy(text, done) {
  // Pages served over plain http on another machine have no clipboard API
  const ta = h("textarea", { style: "position:fixed;opacity:0" });
  ta.value = text;
  document.body.append(ta);
  ta.select();
  try { document.execCommand("copy"); done(); } catch (_) { toast("Couldn't copy"); }
  ta.remove();
}

let toastTimer = null;
function toast(text, ms = 1800) {
  const el = $("toast");
  el.textContent = text;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, ms);
}

// ---------- sending ----------

const pending = () => state.chat.thread.some(m => m.pending);

// The send button sends, or stops the reply on its way (Escape too)
const SEND_ICON = "M8 13V3.5M4 7l4-4 4 4";
const STOP_ICON = "M4.5 4.5h7v7h-7z";
function updateSend() {
  const btn = $("send");
  const busy = pending();
  btn.classList.toggle("stop", busy);
  btn.type = busy ? "button" : "submit";
  btn.title = busy ? "Stop (Esc)" : "Send (Enter)";
  btn.disabled = busy ? false : !state.node || !($("input").value.trim() || attachments.length);
  const path = btn.querySelector("path");
  if (path && path.getAttribute("d") !== (busy ? STOP_ICON : SEND_ICON)) path.setAttribute("d", busy ? STOP_ICON : SEND_ICON);
  $("input").disabled = !state.node;
}

// Stop the reply on its way in the open chat: ask the deployment to stop it, which ends the
// stream with what ran so far. If that doesn't happen soon, drop the connection (that stops it too).
async function stopReply() {
  const bot = state.chat.thread.find(m => m.pending);
  if (!bot || bot.stopping) return;
  bot.stopping = true;
  updatePending(bot);
  const { deployment, id } = bot.run || {};
  if (deployment && id) {
    try { await fetch(`/_modulus/deployments/${encodeURIComponent(deployment)}/stop/${encodeURIComponent(id)}`, { method: "POST" }); } catch (_) { /* aborted below */ }
  }
  setTimeout(() => { if (bot.pending) bot.abort?.abort(); }, deployment && id ? 4000 : 0);
}

// Requests this page sent, so the list of runs (refreshed every 2s) doesn't show them as someone else's
const ownRuns = new Set();
const othersRuns = () => (state.info?.runs || []).filter(r => !ownRuns.has(r.id));

// Requests the selected deployment is working on that this page didn't send (another tab, the
// API, a page that was closed), with a way to stop them
function renderBusy() {
  const runs = othersRuns();
  const el = $("busy");
  el.hidden = !runs.length;
  if (!runs.length) return;
  const stopping = runs.every(r => r.stopping);
  el.textContent = stopping ? "stopping…" : `${runs.length} running elsewhere · stop`;
  el.title = runs.map(r => `${r.node}: ${r.query || "(no text)"}${r.step ? ` (on ${r.step})` : r.waiting ? " (waiting)" : ""}`).join("\n")
    + "\n\nClick to stop them.";
}

async function stopOthers() {
  const runs = othersRuns();
  for (const r of runs) {
    try { await fetch(`/_modulus/deployments/${encodeURIComponent(state.info.deployment)}/stop/${encodeURIComponent(r.id)}`, { method: "POST" }); } catch (_) { /* finished meanwhile */ }
  }
  toast(`Stopping ${runs.length} request${runs.length > 1 ? "s" : ""}`, 2000);
  checkVersion();
}

async function send() {
  const box = $("input");
  const typed = box.value.trim();
  if (uploading()) { toast("Wait for the file to finish uploading", 2000); return; }
  if (!state.node || (!typed && !attachments.length) || pending()) return;
  // Files go with the message as lines naming where the server kept them: the agent's tools read them from there
  const text = [typed, ...attachments.map(a => `[Attached file: ${a.path}]`)].filter(Boolean).join("\n\n");
  attachments.length = 0;
  renderAttachments();

  // The chat joins the list with its first message, named after it
  const chat = state.chat;
  const key = state.key;
  if (!state.chats.includes(chat)) {
    chat.title = text.replace(/\s+/g, " ").slice(0, 60);
    state.chats.unshift(chat);
  }
  const body = { message: text, session_id: chat.id };
  const bot = { role: "bot", pending: true, started: Date.now(), body };
  chat.thread.push({ role: "user", text }, bot);
  chat.updated = Date.now();
  box.value = "";
  fitComposer();
  persist();
  render();

  let response;
  bot.abort = new AbortController();
  try {
    // Always streamed: thinking and replies show as they're written, and Agent activity adds the step list
    bot.progress = { steps: [], current: null };
    response = await streamReply(body, event => {
      if (event.event === "run") { bot.run = { deployment: event.deployment, id: event.id }; ownRuns.add(event.id); return; }
      if (event.event === "ask") { (bot.asks ||= []).push({ id: event.id, question: event.question, choices: event.choices || [], kind: event.kind || null }); }
      if (event.event === "ask_done") { bot.asks = (bot.asks || []).filter(a => a.id !== event.id); }
      trackProgress(bot.progress, event);
      if (state.chat === chat) updatePending(bot);
    }, bot.abort.signal);
  } catch (e) {
    response = bot.stopping ? { stopped: true, error: "Stopped" }
      : { error: `Request failed: ${e.message}. Is modulus run still going?` };
  }
  delete bot.abort;
  delete bot.run;
  delete bot.stopping;
  delete bot.asks;
  // Keep how long each step thought, for "Thought for 12s" in the trace
  const timings = (bot.progress?.steps || []).filter(s => s.thoughtSecs != null);
  for (const flow of response.trace || []) for (const st of flow.steps || []) {
    const live = timings.find(t => t.step === st.step && t.round === st.round && t.flow === flow.flow);
    if (live) st.thoughtSecs = live.thoughtSecs;
  }
  delete bot.progress;
  delete bot.pending;
  bot.response = response;
  chat.updated = Date.now();
  // Most recently active first
  const list = listFor(key);
  list.chats = [chat, ...list.chats.filter(c => c !== chat)];
  persist(key);
  // Another chat may be open by now: the reply is kept in this one, and only the list changes.
  // Someone who scrolled up to read stays where they are
  if (state.chat === chat) render({ keepScroll: true }); else renderChats();
}

function fitComposer() {
  const box = $("input");
  box.style.height = "auto";
  box.style.height = Math.min(200, box.scrollHeight) + "px";
}

// ---------- agent activity ----------

// Elapsed times of replies on their way, kept current by one clock for the whole page
function clock(started) {
  return h("span", { class: "secs", "data-started": started }, Math.floor((Date.now() - started) / 1000) + "s");
}
setInterval(() => {
  for (const el of document.querySelectorAll("[data-started]")) {
    el.textContent = Math.floor((Date.now() - Number(el.dataset.started)) / 1000) + "s";
  }
  for (const el of document.querySelectorAll("[data-since]")) el.textContent = quietText(Number(el.dataset.since));
}, 500);

// How long a working step has gone without any sign of life (no token, tool call or model call)
const QUIET_AFTER = 15;
function quietText(since) {
  const secs = Math.floor((Date.now() - since) / 1000);
  return secs >= QUIET_AFTER ? `quiet for ${secs}s` : "";
}
function quiet(s) { return h("span", { class: "act-quiet", "data-since": s.lastAt || s.started }, quietText(s.lastAt || s.started)); }

const kTokens = n => n == null ? "?" : n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
// "turn 3/16 · context 41%": how far along an agent is, and how full its model's context is
function progressText(s) {
  const parts = [];
  if (s.turn) parts.push(`turn ${s.turn}/${s.maxTurns}`);
  if (s.contextUsed) parts.push(s.context ? `context ${Math.round(s.contextUsed * 100 / s.context)}%` : `${kTokens(s.contextUsed)} tokens in`);
  return parts.join(" · ");
}

// A working step's recent tool calls, the notes its model wrote next to them, and warnings
const TIMELINE_SHOWN = 6;
function timeline(s) {
  const items = s.timeline || [];
  if (!items.length) return null;
  const box = h("div", { class: "timeline" });
  if (items.length > TIMELINE_SHOWN) box.append(h("div", { class: "tl-more" }, `${items.length - TIMELINE_SHOWN} earlier`));
  for (const item of items.slice(-TIMELINE_SHOWN)) box.append(timelineItem(item));
  return box;
}

function timelineItem(item) {
  if (item.kind === "note") return h("div", { class: "tl-note" }, item.text);
  if (item.kind === "warning") return h("div", { class: "tl-warning" }, "⚠ ", item.text);
  const result = String(item.result ?? "").split("\n").find(l => l.trim()) || "";
  return h("div", { class: "tl-tool" + (item.is_error ? " error" : ""), title: `${item.name}(${item.arguments || ""})\n\n${item.result ?? "…"}` },
    h("b", {}, item.name), h("span", { class: "tl-args" }, item.arguments || ""),
    item.done ? h("span", { class: "tl-result" }, (item.is_error ? "✕ " : "→ ") + result) : h("span", { class: "tl-result running" }, "running…"));
}

function setActivity(on) {
  state.activity = on;
  $("activity-btn").classList.toggle("on", on);
  $("activity-btn").setAttribute("aria-pressed", String(on));
  store.set("modulus-chats:activity", on);
}

// Send with {"stream": true}: the chat node answers with one JSON object per line as the flow runs.
// "interactive" says this page can answer the questions a tool asks (ask_user) along the way
async function streamReply(body, onEvent, signal) {
  const res = await fetch(`/_modulus/deployments/${encodeURIComponent(state.info.deployment)}/chat/${encodeURIComponent(state.node.name)}`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...body, stream: true, interactive: true }), signal,
  });
  if (!res.ok || !res.body) {
    const text = await res.text();
    let data; try { data = JSON.parse(text); } catch (_) { data = text; }
    return { error: `HTTP ${res.status}: ${detail(data)}\nSee the modulus run terminal for the traceback.`, status: res.status };
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffered = "";
  for (;;) {
    const { value, done } = await reader.read();
    buffered += decoder.decode(value || new Uint8Array(), { stream: !done });
    const lines = buffered.split("\n");
    buffered = lines.pop();
    for (const line of lines) {
      if (!line.trim()) continue;
      const event = JSON.parse(line);
      if (event.event === "done") return { output: event.output, trace: event.trace, elapsed: event.elapsed, status: res.status };
      if (event.event === "stopped") return { stopped: true, error: event.error, trace: event.trace, elapsed: event.elapsed, status: res.status };
      if (event.event === "error") {
        // A step that failed explains itself; anything else left a traceback in the terminal
        const where = event.step ? "" : "\nSee the modulus run terminal for the traceback.";
        return { error: event.error + where, trace: event.trace, elapsed: event.elapsed, status: res.status };
      }
      onEvent(event);
    }
    if (done) return { error: "The connection closed before the reply was finished. Is modulus run still going?" };
  }
}

// Fold progress events into the list the pending message shows
function trackProgress(progress, e) {
  if (progress.current && e.step === progress.current.step) progress.current.lastAt = Date.now();
  if (e.event === "flow") {
    progress.steps.push({ flowStart: true, flow: e.flow });
  } else if (e.event === "step") {
    const step = { flow: e.flow, step: e.step, agent: e.agent, type: e.type, round: e.round, from: e.from, started: Date.now(), tools: [],
                   subflow: e.subflow, depth: e.depth || 0 };
    progress.steps.push(step);
    progress.current = step;
  } else if (e.event === "delta") {
    const step = progress.current;
    if (!step || step.step !== e.step) return;
    if (e.kind === "thinking") {
      step.thinkStart ??= Date.now();
      step.thinking = (step.thinking || "") + e.text;
    } else {
      if (step.thinkStart && step.thoughtSecs == null) step.thoughtSecs = (Date.now() - step.thinkStart) / 1000;
      step.text = (step.text || "") + e.text;
    }
  } else if (e.event === "turn") {
    const step = progress.current;
    if (!step || step.step !== e.step) return;
    // A new model call: what it writes next is this call's, not the last one's
    Object.assign(step, { turn: e.turn, maxTurns: e.max, text: "" });
  } else if (e.event === "turn_done") {
    const step = progress.current;
    if (!step || step.step !== e.step) return;
    if (e.input_tokens != null) Object.assign(step, { contextUsed: e.input_tokens, context: e.context,
                                                      outputTokens: (step.outputTokens || 0) + (e.output_tokens || 0) });
    if (e.text) (step.timeline ||= []).push({ kind: "note", text: e.text });
  } else if (e.event === "tool") {
    const step = progress.current;
    if (step) {
      step.tools.push(e.name); step.tool = e.name;
      (step.timeline ||= []).push({ kind: "tool", name: e.name, arguments: e.arguments });
    }
  } else if (e.event === "tool_done") {
    const step = progress.current;
    const item = step && [...(step.timeline || [])].reverse().find(i => i.kind === "tool" && !i.done && i.name === e.name);
    if (item) Object.assign(item, { done: true, result: e.result, is_error: e.is_error });
    if (step) step.tool = null;
  } else if (e.event === "warning") {
    const step = [...progress.steps].reverse().find(s => s.step === e.step) || progress.current;
    if (step) {
      (step.timeline ||= []).push({ kind: "warning", text: e.text });
      (step.warnings ||= []).push(e.text);
    }
  } else if (e.event === "hook") {
    const step = [...progress.steps].reverse().find(s => s.step === e.step) || progress.current;
    if (step && e.warning) {
      (step.timeline ||= []).push({ kind: "warning", text: `hook ${e.hook}: ${e.text}` });
      (step.warnings ||= []).push(`hook ${e.hook}: ${e.text}`);
    }
  } else if (e.event === "retry") {
    const step = progress.current;
    if (step && step.step === e.step) Object.assign(step, { retry: { attempt: e.attempt, error: e.error }, thinking: "", text: "", tool: null });
  } else if (e.event === "log") {
    const step = progress.current;
    if (step && step.step === e.step) step.log = e.text;
  } else if (e.event === "step_done") {
    // Matched by flow too: a flow step and a step of the flow it runs can have the same name
    const step = [...progress.steps].reverse().find(s => s.step === e.step && s.flow === e.flow && !s.done);
    if (step) {
      Object.assign(step, { done: true, elapsed: e.elapsed, route: e.route, next: e.next, dropped: e.dropped, exit: e.exit, tool: null,
                            error: e.error, skipped: e.skipped });
      if (step.thinkStart && step.thoughtSecs == null) step.thoughtSecs = (Date.now() - step.thinkStart) / 1000;
    }
    if (progress.current === step) progress.current = null;
    // Back in the flow step that ran this flow, which is still working
    if (e.depth) progress.current = [...progress.steps].reverse().find(s => !s.flowStart && !s.done && (s.depth || 0) < e.depth) || null;
  }
}

function activityList(progress) {
  const list = h("div", { class: "activity" });
  for (const s of progress.steps) {
    if (s.flowStart) { list.append(h("div", { class: "act-flow" }, "flow ", h("b", {}, s.flow))); continue; }
    // Steps of a flow that a flow step runs sit under that step
    const out = s.depth ? list.appendChild(h("div", { class: "act-nested", style: `--depth: ${s.depth}` })) : list;
    const who = h("span", { class: "act-agent" + (s.agent ? "" : " node") }, s.agent || s.step);
    const round = s.round > 1 ? h("span", { class: "act-round" }, `round ${s.round}`) : null;
    if (!s.done) {
      out.append(h("div", { class: "act-step live" },
        h("span", { class: "act-dot" }), who, round,
        h("span", { class: "act-what" + (s.retry ? " retry" : ""), title: s.retry?.error || null }, doing(s).replace(/^is /, "")),
        progressText(s) ? h("span", { class: "act-progress" }, progressText(s)) : null,
        clock(s.started), quiet(s)));
      const steps = timeline(s);
      if (steps) out.append(steps);
      const live = liveStep(s);
      if (live) out.append(live);
      continue;
    }
    const where = s.error && s.exit ? h("span", { class: "act-end" }, "ended with the error")
      : s.error && !s.next?.length ? h("span", { class: "act-dropped" }, "failed")
      : s.exit ? h("span", { class: "act-end" }, "done")
      : s.next?.length ? s.next.flatMap((n, i) => [i ? ", " : "", h("span", { class: "act-agent next" }, n)])
      : h("span", { class: "act-end" }, "output");
    out.append(h("div", { class: "act-step" },
      s.error ? h("span", { class: "act-fail", title: s.error }, "✕") : h("span", { class: "act-check" }, "✓"), who, round,
      h("span", { class: "act-arrow" + (s.error ? " error" : "") }, s.error ? "error →" : "→"),
      s.route ? h("span", { class: "act-route", title: `chosen by ${s.route.how}` }, s.route.label) : null,
      s.route ? h("span", { class: "act-arrow" }, "→") : null,
      where,
      s.dropped?.length ? h("span", { class: "act-dropped" }, "max_rounds reached") : null,
      s.tools.length ? h("span", { class: "act-tools", title: s.tools.join(", ") }, `${s.tools.length} tool call${s.tools.length > 1 ? "s" : ""}`) : null,
      s.turn > 1 ? h("span", { class: "act-progress" }, `${s.turn} turns`) : null,
      s.warnings?.length ? h("span", { class: "act-warning", title: s.warnings.join("\n") }, `⚠ ${s.warnings.length}`) : null,
      h("span", { class: "secs" }, `${s.elapsed.toFixed(1)}s`)));
    for (const w of s.warnings || []) out.append(h("div", { class: "tl-warning act-indent" }, "⚠ ", w));
    if (s.thinking) out.append(thoughts(s.thinking, s.thoughtSecs, s));
  }
  return list;
}

// Update the reply that's on its way. Tokens arrive one by one, so updates are batched to one per
// frame, and applied in place (see morph): elements that didn't change are left alone, so their
// animations (the waiting dots, the working agent's dot) keep running instead of restarting.
let redraw = null;
function updatePending(bot) {
  if (redraw) return;
  redraw = requestAnimationFrame(() => {
    redraw = null;
    const el = $("log").querySelector("[data-pending]");
    if (!el || !bot.pending) return;
    const log = $("log");
    const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
    morph(el, botMessage(bot));
    for (const box of log.querySelectorAll(".thoughts-live")) box.scrollTop = box.scrollHeight;
    if (atBottom) log.scrollTop = log.scrollHeight;
  });
}

// Make `current` look like `next` while keeping every node that can stay: same-kind nodes are
// updated (text, attributes, children) rather than replaced. Event listeners stay on the kept
// nodes; ours close over the same objects either way.
function morph(current, next) {
  // A card for another question is a new node: the old one's buttons answer the old question
  if (current.nodeType !== next.nodeType || current.nodeName !== next.nodeName
      || (current.dataset && current.dataset.ask) !== (next.dataset && next.dataset.ask)) {
    current.replaceWith(next);
    return;
  }
  if (current.nodeType === Node.TEXT_NODE) {
    if (current.data !== next.data) current.data = next.data;
    return;
  }
  for (const { name } of [...current.attributes]) if (!next.hasAttribute(name)) current.removeAttribute(name);
  for (const { name, value } of [...next.attributes]) if (current.getAttribute(name) !== value) current.setAttribute(name, value);
  const have = [...current.childNodes], want = [...next.childNodes];
  want.forEach((node, i) => (i < have.length ? morph(have[i], node) : current.append(node)));
  for (const extra of have.slice(want.length)) extra.remove();
}

// What a working step is doing, in a few words
function doing(s) {
  if (s.retry) return `failed, trying again (attempt ${s.retry.attempt})…`;
  if (s.subflow) return `is running flow ${s.subflow}…`;
  if (s.tool) return `is calling ${s.tool}…`;
  if (!s.agent) return s.log ? `${s.log}…` : `is running (${s.type})…`;
  return s.text ? "is writing…" : "is thinking…";
}

// A working step's thinking (gray, newest text in view) and the reply as it's written
function liveStep(s) {
  const box = h("div", { class: "live-step" });
  if (s.thinking) box.append(h("div", { class: "thoughts-live", "aria-label": `${s.agent} is thinking` }, s.thinking.trimStart()));
  const text = (s.text || "").replace(/^[\s>*_`#-]*ROUTE\s*:.*$/gim, "").trim();
  if (text) box.append(h("div", { class: "live-text" }, text));
  return box.childNodes.length ? box : null;
}

// Finished thinking: one collapsed line that opens to the whole thing
function thoughts(text, secs, holder) {
  const label = secs != null ? `Thought for ${secs < 10 ? secs.toFixed(1) : Math.round(secs)}s` : "Thoughts";
  const el = h("details", { class: "thoughts", open: !!holder?.thoughtsOpen },
    h("summary", {}, label),
    h("div", { class: "thoughts-text" }, text.trim()));
  el.addEventListener("toggle", () => { if (holder) holder.thoughtsOpen = el.open; });
  return el;
}

// ---------- chats ----------

function newConversation() {
  if (state.chat.thread.length) state.chat = newChat();
  persist();
  render();
  closeChatsOnPhone();
  $("input").focus();
}

function openChat(chat) {
  state.chat = chat;
  persist();
  render();
  closeChatsOnPhone();
  $("input").focus();
}

function deleteChat(chat) {
  if (!confirm(`Delete “${chat.title || "this chat"}”?`)) return;
  state.chats = state.chats.filter(c => c !== chat);
  if (state.chat === chat) state.chat = newChat();
  persist();
  render();
}

function dayGroup(time) {
  const start = new Date(); start.setHours(0, 0, 0, 0);
  const day = 86400000;
  if (time >= start.getTime()) return "Today";
  if (time >= start.getTime() - day) return "Yesterday";
  if (time >= start.getTime() - 7 * day) return "Previous 7 days";
  if (time >= start.getTime() - 30 * day) return "Previous 30 days";
  return "Older";
}

function renderChats() {
  const list = $("chat-list");
  list.replaceChildren();
  let group = null;
  for (const chat of state.chats) {
    const g = dayGroup(chat.updated);
    if (g !== group) { group = g; list.append(h("div", { class: "chat-group" }, g)); }
    const busy = chat.thread.some(m => m.pending);
    list.append(h("div", {
      class: "chat-item" + (chat === state.chat ? " current" : ""), role: "button", tabindex: "0", title: chat.title,
      onclick: () => openChat(chat),
      onkeydown: e => { if (e.key === "Enter") openChat(chat); },
    },
      h("span", { class: "chat-title" }, chat.title || "Untitled"),
      busy ? h("span", { class: "chat-busy", title: "Waiting for a reply" }) : null,
      h("button", { class: "icon-btn chat-delete", type: "button", title: "Delete chat", onclick: e => { e.stopPropagation(); deleteChat(chat); } }, icon(ICON_X)),
    ));
  }
  if (!state.chats.length) list.append(h("div", { class: "chat-none" }, "Your chats show up here."));
}

const isPhone = () => window.matchMedia("(max-width: 760px)").matches;

function toggleChats(open = $("chats").classList.contains("closed")) {
  $("chats").classList.toggle("closed", !open);
  $("scrim").hidden = !(open && isPhone());
  if (!isPhone()) store.set("modulus-chats:hidden", !open);
}

function closeChatsOnPhone() { if (isPhone()) toggleChats(false); }

// ---------- attached files ----------

// Files dropped or picked for the next message: {name, path} once the server has kept them, {name, uploading} before
const attachments = [];
const uploading = () => attachments.some(a => a.uploading);
const takesUploads = () => !!state.node?.uploads;

function renderAttachments() {
  const bar = $("attached");
  bar.replaceChildren(...attachments.map(a => {
    const remove = h("button", { type: "button", title: "Remove", "aria-label": `Remove ${a.name}` }, "×");
    remove.addEventListener("click", () => { attachments.splice(attachments.indexOf(a), 1); renderAttachments(); });
    return h("span", { class: "chip" + (a.uploading ? " uploading" : ""), title: a.path || "" }, a.name + (a.uploading ? " (uploading…)" : ""), remove);
  }));
  bar.hidden = !attachments.length;
  updateSend();
}

async function attachFile(file) {
  if (!takesUploads()) return;
  const item = { name: file.name, uploading: true };
  attachments.push(item);
  renderAttachments();
  try {
    const res = await fetch(`/_modulus/deployments/${encodeURIComponent(state.info.deployment)}/upload?filename=${encodeURIComponent(file.name)}`, {
      method: "POST", body: file,
    });
    if (!res.ok) {
      let why = `HTTP ${res.status}`;
      try { why = detail(await res.json()); } catch (_) { /* keep the status */ }
      throw new Error(why);
    }
    const kept = await res.json();
    item.path = kept.path;
    delete item.uploading;
  } catch (e) {
    attachments.splice(attachments.indexOf(item), 1);
    toast(`Couldn't attach ${file.name}: ${e.message}`, 4000);
  }
  renderAttachments();
}

// The attach button and the page-wide drop overlay show only on chat pages that take uploads
function updateAttach() { $("attach-btn").hidden = !takesUploads(); }
$("attach-btn").addEventListener("click", () => $("file-input").click());
$("file-input").addEventListener("change", e => {
  for (const file of e.target.files) attachFile(file);
  e.target.value = "";
});
let dragDepth = 0;
const hasFiles = e => [...(e.dataTransfer?.types || [])].includes("Files");
document.addEventListener("dragenter", e => { if (takesUploads() && hasFiles(e)) { dragDepth++; $("drop-overlay").hidden = false; } });
document.addEventListener("dragleave", e => { if (takesUploads() && hasFiles(e) && --dragDepth <= 0) { dragDepth = 0; $("drop-overlay").hidden = true; } });
document.addEventListener("dragover", e => { if (takesUploads() && hasFiles(e)) e.preventDefault(); });
document.addEventListener("drop", e => {
  if (!takesUploads() || !hasFiles(e)) return;
  e.preventDefault();
  dragDepth = 0;
  $("drop-overlay").hidden = true;
  for (const file of e.dataTransfer.files) attachFile(file);
});

// ---------- events ----------

$("composer").addEventListener("submit", e => { e.preventDefault(); send(); });
$("input").addEventListener("input", () => { fitComposer(); updateSend(); });
$("input").addEventListener("keydown", e => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
});
$("send").addEventListener("click", e => { if (pending()) { e.preventDefault(); stopReply(); } });
document.addEventListener("keydown", e => { if (e.key === "Escape" && state.chat && pending()) { e.preventDefault(); stopReply(); } });
$("busy").addEventListener("click", stopOthers);
$("new-btn").addEventListener("click", newConversation);
$("target").addEventListener("change", e => { if (e.target.value) selectTarget(e.target.value); });
$("activity-btn").addEventListener("click", () => {
  setActivity(!state.activity);
  toast(state.activity ? "Agent activity on: while a reply is on its way, you'll see each agent as it works"
    : "Agent activity off", 2600);
});
$("chats-toggle").addEventListener("click", () => toggleChats());
$("scrim").addEventListener("click", () => toggleChats(false));

boot();
