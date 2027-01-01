# Modulus recipes

Step-by-step recipes for the common kinds of change. AGENTS.md keeps a one-line pointer to each.

## Add a provider backend

1. `core/resources/provider/<name>_provider.py`: a `Provider` subclass with `__init__(api_key, params)`,
   `connect()` and `get_client()`. Export it from the package `__init__.py`. Reach the SDK through
   `LazySDK` as the others do, and name its `module` in the registry: the chat's prompt doesn't wait for it.
2. `core/resources/llm/<name>_llm.py`: an `LLM` subclass. `chat(messages, system, tools, on_delta,
   timeout)` translates `Message`/`ToolCall`/`ToolResult` to the provider's format and returns an
   `LLMResponse` with `stop_reason` normalized to `end_turn`, `tool_use` or `max_tokens`. Stream
   and call `on_delta(kind, text)` when it's given: the agent raises from it to stop a request.
   Report `input_tokens` as the whole prompt, with `cached_input_tokens` and `cache_write_tokens`
   as parts of it, so costs come out right. Opaque per-call state the provider needs back goes in
   `ToolCall.signature` (Gemini's thought signatures) or, for a whole turn, `LLMResponse.raw` /
   `Message.raw` (Claude's content blocks, thinking included). Give the client a timeout and
   retries if its SDK has none by default: a stalled connection otherwise hangs the request.
3. Optionally `core/resources/embedding/<name>_embedding.py` with `embed` and `embed_batch`.
4. Register it in `core/resources/registry.py` (`key_env` for the SDK's own key variables,
   `requires_api_key=False` if it has another way to sign in), add the type to the provider `type`
   options in `editor/static/kinds.js`, add the SDK to `pyproject.toml`, its models' prices to
   `DEFAULT_PRICES` (or the home template's `[prices]`) when they're published, document it under
   "Providers" in `docs/agents.md`, and add a test with a fake client.

## Change the code agent or Flow

The code agent and Flow are applications built with Modulus, not part of it: nothing outside
`modulus/templates/` knows about them except `modulus`, a short alias for `modulus run modulus` in
the home project (`tests/cli/test_home.py` checks this). When the code agent needs something Modulus can't do,
add a general feature any project can use (an agent setting, a node hook, a `modulus run` option),
then use it from the template.

They live in `modulus/templates/home/`, and `modulus update` (`cli/commands/update.py`, `sync_home_files`) copies them into a home project
(adding new `[vars]` to its modulus.toml without touching the user's values). The code agent's tools,
permissions and test comparison are in `functions/code_tools/` (re-exported by `functions/code.py`); its routing is
`flows/coding.toml` plus `route_rules` / `route` in `code.py`; its behavior is mostly in `prompts/code*.prompt`. Test changes
with the tests in `tests/code_agent/` (scripted models against a temporary git repository, from `tests/support/coding_flow.py`). Prompt changes also
need a live run on a copy of a repository. It costs money, so say it's needed and run it only when the
owner asks: `modulus eval evals/code.toml` runs the benchmark
tasks in fresh clones and compares with the last run, and `modulus --print "..." --output-format json` against a
clone (with `MODULUS_HOME` pointing at a scratch home project) prints the answer, cost and full trace,
so turns, context sizes and tool calls can be checked. Flow's tools are `functions/flow.py`;
it writes agents on the `[vars]` model tiers and can run what it built with `try_flow`.

Things the code agent relies on, so keep them working: tools from one file share module state (`files_read`,
`approved_keys`, `baselines`); `run_process` runs commands in their own process group and polls the
request's stop flag; the lead's flow step has `keep_context = true`, so a round after a failed check
continues its conversation; `modulus` (`cli/commands/code.py`) creates or updates the home
project and hands over to `modulus run modulus`, which runs the setup (`cli/setup.py`, driven by `[setup]` in
the template's modulus.toml) and keeps the last session per folder for `--continue`.
Flows also support `isolation = "worktree"` (`core/models/flow.py`, `core/resources/flow/engine.py`),
running top-level flows in a temporary git worktree/branch and setting `WORKSPACE_OVERRIDE`,
`ORIGIN_WORKSPACE`, and `ORIGIN_BRANCH` contextvars (used by `flows/coding.toml`). In `functions/code.py`,
`merge_to_origin` serializes merges from flow worktrees back into the origin branch and safely
stashes/restores dirty origin checkouts, `read_crash_log` inspects crash logs from `core/crash.py`,
`dangerous_reason` forces one-time approval for destructive commands even when allowed by
`permissions.toml`, and `open_terminal`/`send_terminal`/`watch_terminal`/`read_terminal`/`close_terminal`
manage Rex terminal panes. The code agent's `deferred_tools` setting (`agents/code.toml`) keeps rarely
used tools out of every call; the agent loads them with `load_tools`, so a prompt that names one must say to load it first.
`tests/conftest.py` clears `MODULUS_CWD` in an autouse fixture so tests started from inside
`modulus` never create worktrees of the parent repository. A tool call that runs in a thread of its own
(`core/resources/agent/tool_calls.py` and `stopping.py`) must get a `contextvars.copy_context()` made on the
calling thread, so that it inherits `WORKSPACE_OVERRIDE`, `Budget`, and
`asking()`.

## Tune the code agent

Change how the code agent works by measurement, not by hunch: find what goes wrong in real sessions, fix the
cause where it lives, and show the difference on the same cases.

1. **Find it.** `modulus insights` counts workarounds in saved sessions (`nohup`, `sleep`, `| tail`, heredoc
   scripts, `ssh` by hand). Eval traces show the rest: read the run records an eval saved
   (`.modulus/runs/<flow>/<run_id>.json`, the `run_id` is in the results) for failed tool calls and slow steps.
2. **Fix the cause, in this order.** A tool that refuses the workaround and names the right tool
   (`workaround_reason` in `code_tools/shell/dangers.py`), or accepts what models send (`_validate` in
   `core/resources/tool.py` reads `"True"` and `'["a.py"]'`); then the flow (a step that does too much); then
   the prompt; and for one model family only, a prompt addendum (`prompts/code.<family>.prompt`).
3. **Add a case.** A case in `evals/behaviour.toml` that fails on the old behavior: `forbid_command`,
   `expect_command`, `max_seconds`, or a `check` script (see `evals/checks/`; clear `__pycache__` before running
   tests, since a fix that keeps a file's size can run the old code).
4. **Measure.** Run the eval before and after on the free local model, each from its own worktree:
   `modulus eval evals/behaviour.toml --profile local --no-compare`, then `modulus eval evals/behaviour.toml
   --scoreboard`. Put the before and after numbers in the commit message.

## Add a config key or block type

Dataclass in `core/models/`, parsing in `core/parser.py` (unknown sections print a warning, so add
it to the known ones), checks in `core/verify/`, use in `core/build.py` or the resource,
a field in `editor/static/kinds.js` so the editor can edit it, and the `docs/` page for that file
kind.

## Add a built-in node type

A folder in `core/nodes/builtin/<type>/` with `node.toml` (`[node]` plus `[[field]]` tables) and
`node.py` (`run(input, config, ctx)` and optionally `check(config)`). The editor builds the step's
form from the fields, so no JavaScript is needed. Field kinds are listed in `FIELD_KINDS` in
`core/nodes/__init__.py`. Extra keys on a field reach the editor as-is: `function_path = true`, for
example, adds a link that opens the named Python file. Document it under "Nodes" in `docs/flows.md` and
test it in `tests/core/nodes/test_nodes.py`.

## Change the editor

`kinds.js` declares each block's fields (`key`, `kind`, `options`, `show`, `hint`, `placeholder`,
plus flags like `dropdown` and `function_path`). `inspector.js` renders them in `fieldEditor` (the `case`
per kind), and holds the inspector and dialogs. The file dialog (`openFileEditor`) edits any
project text file through `/api/file` (`text_file` in `editor/project.py`), which refuses paths outside the project
and the files the editor edits as graphs. Keyboard shortcuts are in the `keydown` handler near the
end of `interaction.js`.

## Add a CLI command

A function in `cli/commands/<name>.py`, exported from `cli/commands/__init__.py`, and a Typer
command in `cli/main.py` that calls it. Document it in `docs/cli.md` and the page for its topic.
