/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at https://mozilla.org/MPL/2.0/. */

"use strict";

// What the editor knows about each kind of file in a project. Every [section.name] block is a node
// (single-table sections like [agent] and [flow] are one block named after the section). Reference
// fields are input ports; a node has an output port when some field in its file can reference it.
//
// Field kinds: string, number, text, bool, enum, list, dict, ref (one name), refs (names), and:
//   lib     the name of another file in the project (a step's agent, a deployment's flow)
//   next    a step's unconditional successors: an output port wired to other steps' inputs
//   routes  a step's conditional successors: one output port per route
//   secret  a reference to the project's secret store (@secret:NAME), set from a masked field
// A ref field's `to` may be one section or a list of them. `hidden` sections aren't drawn on the
// canvas; they show in the inspector when nothing is selected.

const EXIT = "@exit";

const isVectorMemoryValues = v => !!v && v.type !== "conversation" && v.type !== "notes";
const usesMemory = v => v.type === "vector_lookup" || v.type === "memory_write" || v.type === "notes";
// The memory blocks an agent references (memory can be one name or a list)
function agentMemories(v) {
  const list = Array.isArray(v.memory) ? v.memory : typeof v.memory === "string" ? [v.memory] : [];
  return list.map(n => byName("memory", n)?.values).filter(Boolean);
}

// A flow step runs an agent, another flow, or a node type: http, function, template, ... and the
// project's own nodes/<name>/ folders. Each node type's fields come from its node.toml, through the library.
const AGENT_STEP = "agent";
const FLOW_STEP = "flow";
const stepTypeOf = v => (v && typeof v.type === "string" && v.type) || AGENT_STEP;
const nodeTypes = () => (typeof library !== "undefined" && library.node_types) || [];
const nodeType = name => nodeTypes().find(t => t.name === name);

let stepFieldsCache = { types: null, fields: [] };
function stepFields() {
  const types = nodeTypes();
  if (stepFieldsCache.types === types) return stepFieldsCache.fields;
  const isAgent = v => stepTypeOf(v) === AGENT_STEP;
  const isFlow = v => stepTypeOf(v) === FLOW_STEP;
  const fields = [
    { key: "type", kind: "steptype" },
    { key: "agent", kind: "lib", lib: "agent", required: isAgent, show: isAgent },
    { key: "previous_answer", kind: "bool", show: isAgent, hint: "In a loop, show the agent its previous answer (the default). Turn off when each round is new work, like the next part of a document" },
    { key: "flow", kind: "lib", lib: "flow", required: isFlow, show: isFlow },
    { key: "input", kind: "text", show: isFlow, placeholder: "{request}",
      hint: "What the flow gets. Leave empty to send what an agent here would get: the request, and the answers that led here. Fills in {placeholders}" },
  ];
  for (const t of types) {
    const own = v => stepTypeOf(v) === t.name;
    for (const f of t.fields) {
      fields.push({ ...f, nodeType: t.name, show: own, required: f.required ? own : false,
                    hint: [f.hint, f.template ? "Fills in {placeholders}" : null].filter(Boolean).join(". ") || undefined });
    }
  }
  fields.push(
    { key: "next", kind: "next" },
    { key: "routes", kind: "routes" },
    { key: "retries", kind: "number", group: "errors", placeholder: "0", hint: "Run the step again this many times if it fails" },
    { key: "retry_delay", kind: "number", group: "errors", placeholder: "1", hint: "Seconds before the first retry; doubles after each", show: v => v.retries !== undefined },
    { key: "timeout", kind: "number", group: "errors", placeholder: "no limit", hint: "Seconds the step may take" },
    { key: "on_error", kind: "onerror", group: "errors" },
  );
  stepFieldsCache = { types, fields };
  return fields;
}

// Deployment nodes whose output another node can take as its input
const SOURCES = ["text", "api", "web", "chat", "terminal", "flow", "file"];
const inputField = (extra = {}) => ({
  key: "input", kind: "refs", to: SOURCES, scalar: true, required: true,
  hint: "Each value that arrives here is handled on its own", ...extra,
});

const webFields = () => [
  inputField({ label: "response", hint: "The node whose output is the chat's reply" }),
  { key: "path", kind: "string", placeholder: "/<name>" },
  { key: "title", kind: "string", placeholder: "Chat" },
  { key: "uploads", kind: "bool", hint: "Let the person attach files (a button, or drag one onto the page). They are kept in .modulus/uploads/ and the message names where, for a tool to read" },
];

const KIND_DEFS = {
  agent: {
    label: "Agent",
    dir: "agents",
    columns: [["provider"], ["embedding"], ["memory"], ["llm", "tool"], ["agent"]],
    schema: {
      agent: {
        single: true,
        desc: "The agent: its prompt, model, tools and memory",
        fields: [
          { key: "llm", kind: "ref", to: "llm", required: true },
          { key: "tools", kind: "refs", to: "tool" },
          { key: "memory", kind: "refs", to: "memory", scalar: true },
          { key: "remember", kind: "enum", options: ["exchanges", "none"], show: v => agentMemories(v).some(isVectorMemoryValues), hint: "exchanges: save each request and answer to the agent's vector memories (the default)" },
          { key: "prompt", kind: "prompt" },
          { key: "description", kind: "text", placeholder: "What this agent does", hint: "Shown in the library and when placing the agent in a flow" },
          { key: "max_tool_iterations", kind: "number", placeholder: "5" },
          { key: "max_cost", kind: "number", placeholder: "1.00", hint: "The most one request may cost, in dollars, with the agents it hands tasks to" },
          { key: "stall_timeout", kind: "number", placeholder: "180", hint: "Seconds without progress before aborting a stalled request" },
          { key: "tool_timeout", kind: "number", placeholder: "120", hint: "Maximum seconds a single tool call may run before timing out" },
          { key: "deferred_tools", kind: "list", placeholder: '["web_search"]', hint: "Tools (from this agent's tools) left out of each call until the agent loads them with load_tools" },
          { key: "compact_at", kind: "number", placeholder: "150000", hint: "Once a request's prompt has this many tokens, older work in it is shortened" },
          { key: "context", kind: "string", placeholder: "functions/file.fn", function_path: true, hint: "A function whose text joins the system prompt: what rarely changes, like a repository's guide" },
          { key: "skills", kind: "list", placeholder: '["release"]', hint: "Skills it may load (folders with a SKILL.md in skills/ or ~/.modulus/skills/); write skills = \"all\" in the file for every one" },
          { key: "skill_dirs", kind: "list", placeholder: '["@cwd/.modulus/skills"]', hint: "More folders to find skills in (@cwd: the folder the command was started in)" },
          { key: "turn_context", kind: "string", placeholder: "functions/file.fn", function_path: true, hint: "A function whose text is added to each new message: what changes, like uncommitted files. The system prompt stays the same, so the provider's cache keeps working" },
        ],
        defaults: () => ({ llm: "", tools: [] }),
      },
      provider: {
        desc: "API access for models",
        fields: [
          { key: "type", kind: "enum", options: ["openai", "anthropic", "ollama", "gemini", "vertex", "vllm"], dropdown: true, required: true },
          { key: "api_key", kind: "secret", placeholder: "@env:OPENAI_API_KEY", hint: "Kept in the project's secret store, not in the file. A secret can be used by any provider or node as @secret:NAME" },
          { key: "base_url", kind: "string", placeholder: "http://localhost:11434", show: v => v.type === "ollama" || v.type === "vllm" },
          { key: "project", kind: "string", placeholder: "my-gcp-project", show: v => v.type === "vertex", hint: "Signs in with Application Default Credentials; defaults to GOOGLE_CLOUD_PROJECT" },
          { key: "location", kind: "string", placeholder: "global", show: v => v.type === "vertex", hint: "Defaults to GOOGLE_CLOUD_LOCATION" },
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
          { key: "fallback", kind: "ref", to: "llm", hint: "Another model in this file to use for a turn when this one is overloaded, rate limited or down" },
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
          { key: "type", kind: "enum", options: ["local", "conversation", "notes"], required: true },
          { key: "embedding", kind: "ref", to: "embedding", required: isVectorMemoryValues, show: isVectorMemoryValues },
          { key: "top_k", kind: "number", placeholder: "4", show: isVectorMemoryValues, hint: "How many notes to recall per request" },
          { key: "min_score", kind: "number", placeholder: "0.3", show: isVectorMemoryValues, hint: "Skip notes less similar than this (0 to 1)" },
          { key: "sources", kind: "list", show: isVectorMemoryValues, hint: "Files to load into memory at startup, e.g. [\"docs/*.md\"]" },
          { key: "read_only", kind: "bool", show: v => isVectorMemoryValues(v) || v.type === "notes" },
          { key: "persist", kind: "bool", default: true, show: isVectorMemoryValues },
          { key: "path", kind: "string", placeholder: ".modulus/memory/<agent>/<name>", show: v => isVectorMemoryValues(v) || v.type === "notes" },
          { key: "namespace", kind: "string", placeholder: "main", show: isVectorMemoryValues },
          { key: "max_items", kind: "number", placeholder: "5000", show: isVectorMemoryValues },
          { key: "scope", kind: "enum", options: ["repo", "global"], show: v => v.type === "notes", hint: "repo: one folder per git repository; global: shared across all folders" },
          { key: "max_index_lines", kind: "number", placeholder: "200", show: v => v.type === "notes", hint: "Maximum note lines included in the system prompt index" },
          { key: "max_index_chars", kind: "number", placeholder: "8000", show: v => v.type === "notes", hint: "Maximum characters included in the system prompt index" },
          { key: "max_turns", kind: "number", placeholder: "20", show: v => v.type === "conversation", hint: "Turns of history the agent sees" },
          { key: "ttl_minutes", kind: "number", placeholder: "60", show: v => v.type === "conversation", hint: "Forget sessions idle this long" },
          { key: "tool_result_chars", kind: "number", placeholder: "300", show: v => v.type === "conversation", hint: "How much of each tool result a turn keeps for later requests" },
          { key: "shared", kind: "string", placeholder: "myapp", show: v => v.type === "conversation" || v.type === "notes", hint: "Agents whose memory has the same shared name share one store" },
        ],
        defaults: () => ({ type: "local", embedding: "" }),
      },
      tool: {
        desc: "A Python function, an API, or another agent",
        fields: [
          { key: "type", kind: "enum", options: ["function", "api", "vector_lookup", "memory_write", "notes", "agent", "mcp"], required: true },
          { key: "command", kind: "string", placeholder: "npx", show: v => v.type === "mcp", hint: "An MCP server to start (or set url for one over HTTP). Every tool it lists becomes a tool named <this block>_<tool>" },
          { key: "args", kind: "list", show: v => v.type === "mcp" && !v.url, hint: "e.g. [\"-y\", \"@modelcontextprotocol/server-github\"]" },
          { key: "env", kind: "dict", show: v => v.type === "mcp" && !v.url, hint: "Environment for the server, e.g. {\"GITHUB_TOKEN\": \"@env:GITHUB_TOKEN\"}" },
          { key: "url", kind: "string", placeholder: "https://example.com/mcp", show: v => v.type === "mcp" && !v.command, hint: "An MCP server over streamable HTTP" },
          { key: "headers", kind: "dict", show: v => v.type === "mcp" && !v.command, hint: "e.g. {\"Authorization\": \"@env:MCP_TOKEN\"}" },
          { key: "tools", kind: "list", show: v => v.type === "mcp", hint: "Only these of the server's tools (default: all)" },
          { key: "function", kind: "string", placeholder: "functions/file.fn", show: v => v.type === "function", function_path: true, hint: "Path to the .py file without the extension, then the function name" },
          { key: "agent", kind: "lib", lib: "agent", required: v => v.type === "agent", show: v => v.type === "agent", hint: "The agent this one hands tasks to; it starts from the task alone and its answer is the result" },
          { key: "description", kind: "text", placeholder: "Overrides the docstring" },
          { key: "read_only", kind: "bool", show: v => ["function", "agent", "mcp"].includes(v.type), hint: "It only looks (reads, searches): several calls asked for in one turn run at the same time" },
          { key: "isolation", kind: "enum", options: ["", "worktree"], show: v => v.type === "agent", hint: "worktree: each call runs in its own git worktree (in parallel when asked together) and returns a patch" },
          { key: "memory", kind: "ref", to: "memory", required: usesMemory, show: usesMemory },
        ],
        defaults: () => ({ type: "function", function: "functions/" }),
      },
    },
  },

  flow: {
    label: "Flow",
    dir: "flows",
    graph: true,
    schema: {
      step: {
        desc: "A step in this flow: an agent, another flow, or a node that runs without a model",
        // Built on use: node types come from the project (see stepFields)
        get fields() { return stepFields(); },
        defaults: () => ({ agent: "", next: [] }),
      },
      flow: {
        single: true,
        hidden: true,
        title: "Flow settings",
        desc: "Shown when nothing is selected",
        fields: [
          { key: "description", kind: "text", placeholder: "What this flow does" },
          { key: "start", kind: "refs", to: "step", scalar: true, noPort: true, hint: "Which steps get the flow's input. Leave empty to start at every step nothing leads to" },
          { key: "max_rounds", kind: "number", placeholder: "3", hint: "How many times each loop may run before the flow stops" },
          { key: "max_cost", kind: "number", placeholder: "2.00", hint: "The most one run may cost, in dollars, across every agent" },
          { key: "on_max_rounds", kind: "ref", to: "step", noPort: true, hint: "The step that gets the last answer when a loop runs out of rounds (to explain what went wrong). Without one, the flow ends with that answer as it is" },
        ],
        defaults: () => ({}),
      },
    },
  },

  deployment: {
    label: "Deployment",
    dir: "deployments",
    graph: true,
    schema: {
      text: {
        desc: "Text sent through once when the deployment starts",
        fields: [{ key: "text", kind: "text", required: true, placeholder: "Why is the sky blue?" }],
        defaults: () => ({ text: "" }),
      },
      api: {
        desc: "An HTTP endpoint: requests go out, responses come back in",
        fields: [
          inputField({ label: "response", hint: "The node whose output is sent back as the response" }),
          { key: "path", kind: "string", placeholder: "/<name>" },
          { key: "input_schema", kind: "dict", hint: "Documents the request body" },
          { key: "trace", kind: "bool", hint: "Respond with {output, trace}: what every agent did" },
        ],
        defaults: () => ({ input_schema: { message: "string" } }),
      },
      web: {
        desc: "A chat page in the browser, which `modulus run` opens",
        fields: webFields(),
        defaults: () => ({}),
      },
      // The earlier name of a web node: files that still say [chat.x] open as they are
      chat: {
        desc: "A chat page in the browser (the earlier name of a web node)",
        fields: webFields(),
        defaults: () => ({}),
      },
      terminal: {
        desc: "A chat in the terminal that `modulus run` starts",
        fields: [
          inputField({ label: "response", hint: "The node whose output is the chat's reply" }),
          { key: "title", kind: "string", placeholder: "Chat" },
          { key: "undo", kind: "string", placeholder: "functions/file.fn", function_path: true, hint: "A function /undo calls with the time the last request started, to take back what it did (code puts files back)" },
          { key: "resume_command", kind: "string", placeholder: "modulus run <name> --resume {session}", hint: "Command shown on exit to resume this session ({session} is replaced with the session id)" },
        ],
        defaults: () => ({}),
      },
      flow: {
        desc: "Runs a flow",
        fields: [
          { key: "flow", kind: "lib", lib: "flow", required: true },
          inputField(),
        ],
        defaults: () => ({ flow: "" }),
      },
      console: {
        desc: "Prints what arrives",
        fields: [inputField()],
        defaults: () => ({}),
      },
      file: {
        desc: "Writes what arrives to a file. Without an input, reads the file (text, PDF or .docx) when the deployment starts",
        fields: [
          inputField({ required: false, hint: "Leave empty to read the file instead, and send its text on when the deployment starts" }),
          { key: "path", kind: "string", placeholder: "out/<name>.txt" },
          { key: "append", kind: "bool" },
        ],
        defaults: () => ({ path: "out/answer.md" }),
      },
      deployment: {
        single: true,
        hidden: true,
        title: "Deployment settings",
        desc: "Shown when nothing is selected",
        fields: [
          { key: "port", kind: "number", placeholder: "8080", hint: "Where api and web nodes are served" },
          { key: "host", kind: "string", placeholder: "0.0.0.0" },
        ],
        defaults: () => ({ port: { $toml: "8080" } }),
      },
    },
  },

  project: {
    label: "Variables",
    columns: [["vars"]],
    schema: {
      vars: {
        single: true,
        desc: "Values for @var:NAME references in any file",
        fields: [],
        defaults: () => ({}),
      },
    },
  },
};
