# Flows

A flow is a graph of steps. Each step runs an agent, a [node](#nodes) (an HTTP call, a Python function, a template, a file) or [another flow](#flows-inside-flows-and-routers), and its answer goes to the steps it leads to. A flow has one input and one output: the input goes to the start steps, and the output is the answer of the step where it ends. For the patterns flows are used for, see [the orchestration guide](orchestration.md).

```toml
# flows/research.toml
[flow]
description = "Research a question until the verifier approves the answer"
start = "researcher"
max_rounds = 3
max_cost = 2.00     # optional: the most one run may cost, in dollars, across every agent

[step.researcher]
agent = "researcher"
next = ["analyst"]

[step.analyst]
agent = "analyst"
next = ["verifier"]

[step.verifier]
agent = "verifier"
routes = [
    { label = "approved", to = "@exit", when = "The answer is correct, complete and supported by the evidence" },
    { label = "revise", to = "researcher", when = "Something is missing, wrong or unsupported" },
]
```

## `[flow]` settings

| Setting | |
| --- | --- |
| `start` | The steps that get the flow's input. Defaults to every step nothing leads to; a flow that's all loop needs it. |
| `max_rounds` | How many times each step may run in a flow, whatever edge delivers it (default 3). |
| `on_max_rounds` | A step that gets the work when a loop runs out of rounds, instead of ending the flow with whatever came last. |
| `max_cost` | The most one run may cost, in dollars, across every agent in it. |
| `parallel` | `false` runs steps one at a time even when several are ready (default `true`). |
| `isolation` | `"worktree"` runs the flow in a temporary git worktree on its own branch (`modulus/<flow>-<id>`). On every exit, any uncommitted changes are committed to that branch (with a `[modulus] warning:` naming it) so work is never lost. Stopped, failed, or paused runs keep their worktree and branch so `modulus runs resume` reuses them; completed runs remove the worktree and delete the branch only when it has no unmerged commits. |
| `description` | One line, for the editor's library. |

## Where answers go

- **`next`** passes the step's answer to every step listed. Listing several runs them all (a fan-out). A step that several steps lead to waits until all of them that will run have answered, then gets all their answers (a join), in the order of the file whichever finished first. Entries can have [conditions](#conditional-edges).
- **`routes`** chooses exactly one path. A route leads to a step, or to `@exit` to end the flow there. Each is chosen, in this order:
  1. by a **condition** (`contains`, `regex`, or an `if` table): the first route whose condition matches the answer is taken, with no judgment needed from a model;
  2. by the **agent**: routes with a `when` description are listed in its instructions, and it ends its reply with `ROUTE: <label>`. That line is removed from the answer (also inside Markdown like `**ROUTE: approved**`);
  3. otherwise, the first route without a condition.
- **Loops**: a `next` or route that leads back to an earlier step makes a loop; no step runs more than `max_rounds` times, whatever edge delivers it.
- A step with neither `next` nor `routes` ends the flow. If parallel branches end in different steps, the output has a section per step.

## What each step is sent

The first step gets the request as it is. Every other step gets the request and the answers that led to it (`## From analyst`), and on later rounds of a loop its own previous answer, so a researcher sent back by a verifier sees its draft and the critique. A step that answered with nothing (a router that only picked a route) adds nothing.

| Step setting | |
| --- | --- |
| `previous_answer = false` | Leave its previous answer out on later rounds: for loops that hand it new work each round. |
| `keep_context = true` | Carry on its whole conversation across rounds (what it read, the tools it called), sent only what came back since, with the same system prompt so a provider's prompt cache still covers the rest. The coder's lead and Flow work this way. |
| `input = "{request}"` | On a flow step: what the inner flow gets, as a template. |
| `timeout`, `retries`, `retry_delay`, `on_error` | See [when a step fails](#when-a-step-fails). |
| `lock`, `lock_ttl` | Run the step in one run at a time across the deployment. See [locked steps](#locked-steps). |

When a loop runs an agent several times, only its final answer is saved to its memory.

## Parallel steps

Steps that are ready at the same time (none of them can still be reached from another step that's waiting) run at the same time, each with its own copy of its agent. Their answers are passed on in the file's order, so the result never depends on which finished first. The same agent can be in several steps (`[step.second_opinion] agent = "analyst"`) and in any number of flows. `parallel = false` under `[flow]` turns this off, for a local model that can only serve one request at a time.

## Conditional edges

An entry of `next` can be a step name (always taken), or a table with a condition:

```toml
[step.analyst]
agent = "analyst"
next = [
    "logger",                                                          # always
    { to = "verifier", if = { contains = "CLAIM" } },                  # when the answer contains CLAIM
    { to = "alert", if = { json = "risk", op = ">", value = 0.8 } },   # when its JSON says risk > 0.8
    { to = "writer", else = true },                                    # when no `if` above was taken
]
```

Every edge whose condition holds is taken, so a condition can start several branches at once. A join only waits for branches that were taken. A condition (`if`) holds when every test in it passes:

| Test | Passes when |
| --- | --- |
| `contains = "text"` | the answer contains the text (any case) |
| `regex = "^yes\\b"` | the answer matches the regular expression (any case) |
| `json = "path", op = "...", value = ...` | a field of the answer, read as JSON, compares as asked. The path is dotted (`items.0.score`). `op` is `==` (the default with a `value`), `!=`, `>`, `>=`, `<`, `<=`, `contains`, `in` or `exists` (the default without one). JSON inside a code block or surrounded by prose is found too. |
| `function = "functions/checks.urgent"` | a Python function, given the answer, returns something truthy |
| `not = true` | flips the result |

Routes take the same `if` table (`{ label = "approved", to = "@exit", if = { json = "verdict", value = "approved" } }`). In the editor, click a wire to set its condition; conditional wires are dotted and labeled with their test.

## When a step fails

A step fails when its model or service can't be reached, its function raises, an HTTP call returns an error status, or it takes longer than its `timeout`. Each step can say what happens then:

```toml
[step.fetch]
type = "http"
url = "https://api.example.com/weather?city={input|url}"
timeout = 10          # seconds the step may take (default: no limit, 30s for an HTTP request)
retries = 2           # run it again up to twice...
retry_delay = 1       # ...waiting 1s, then 2s (doubling each time)
on_error = "apology"  # then send the error to this step, or "@exit" to answer with the error
next = ["analyst"]
```

Without `on_error`, a failed step fails the request: an API node responds with HTTP 500 and `{"error", "flow", "step"}`, and the chat page shows the error with the trace. With `on_error`, the step it names gets `Step 'fetch' failed: ...` (an agent sees it under `## Error from fetch`) and the flow carries on. Errors that retrying can't fix, like an HTTP 404 or a missing file, aren't retried. A failed run can be resumed from the failed step once the cause is fixed (see [Running](running.md#pausing-and-resuming)).

For model failures inside an agent step, a [fallback LLM](agents.md#fallbacks) is usually better than step retries: it retries the one model call, not the whole step and its tool calls.

## Locked steps

A step with `lock = "<name>"` runs in one run at a time across the deployment, in the order runs reach it:

```toml
[step.release]
type = "function"
function = "functions/steps.release"
lock = "release"
lock_ttl = 600   # seconds before a dead holder's lease expires (default 600)
```

While the step runs (including its retries), it holds and renews a lease (`lock-<name>`) in the deployment's state store, releasing it when the step finishes, fails, or is stopped. A run that reaches the step while the lock is held joins a FIFO queue in the state store, switches to status `"waiting"` without holding a thread, and is resumed from its checkpoint when the holder releases or when the deployment's sweep finds the lock free. Lock names may use letters, digits, `-` and `_`.

## Flows inside flows, and routers

A step with `flow = "<name>"` runs another flow as one step: it gets what an agent step would, and the inner flow's answer is its answer. Retries, `timeout`, `on_error`, `next` and `routes` work as for any step, and the activity view and trace show the inner flow's steps under it.

A subflow step may also set `workspace` (a path or `@var:NAME`) to run the inner flow against that folder: its worktree isolation branches from that repository, and code tools operate in it. `modulus verify` checks that a literal `workspace` points to an existing folder.

Together with routes, that makes a router: an agent that reads the request and picks the flow that handles it.

```toml
# flows/assistant.toml
[step.router]
agent = "router"     # a cheap model, no tools; its prompt says to reply with the ROUTE line only
routes = [
    { label = "ask", to = "ask", when = "A question about the code" },
    { label = "code", to = "code", when = "A request to change the code" },
]

[step.ask]
flow = "ask"

[step.code]
flow = "code"
```

A router that answers with the ROUTE line alone adds nothing, so the flow it picks gets the request exactly as it was sent. If it doesn't name a route, the first route without a condition is taken, so put the safe choice first. Give it a `conversation` memory so follow-ups ("now add a test for it") are read in context. A deployment runs the flows its flows run without listing them, and `modulus verify` catches flows that run each other in a circle.

## Nodes

A step with a `type` runs a node instead of an agent: no model call, just the node's job. Its settings sit in the step's block, next to `next`, `retries` and the rest:

| Type | What it does | Settings |
| --- | --- | --- |
| `http` | Calls a URL. Its output is the response, or one field of it (`json_path`). With `output = "input"` it passes its input on unchanged, for pushing data out (webhooks, Slack, another service). | `url`, `method`, `headers`, `body` or `json`, `json_path`, `output` |
| `function` | Runs a Python function on the input: `fn(text)`, or `fn(text, ctx)` to see earlier steps, the session and `[vars]`. What it returns is the output (non-text values become JSON). | `function = "functions/clean.strip_html"` |
| `template` | Builds text from the input and earlier steps: combine answers, pull a field out of JSON, wrap text in instructions. | `template` |
| `read_file` | Reads a file: text, a PDF or a Word file, whose text is the output (a PDF's pages marked `[Page N]`). A path written as is can be anywhere (`~/Documents/report.pdf`); one built from placeholders must stay inside the project. | `path`, `missing = "error" \| "empty"` |
| `write_file` | Writes its input to a file in the project, then passes the input on. | `path`, `append` |

```toml
[step.brief]
type = "template"
template = """Write a briefing for a pilot about {input.city}.
Research notes:
{from.researcher}"""
next = ["writer"]
```

Template settings (`url`, `headers`, `body`, `json`, `template`, `path`) fill in placeholders before the node runs: `{input}`, `{request}` (the flow's input), `{from.<step>}` (a step's latest answer in this run), `{vars.NAME}`, `{env.NAME}` and `{session_id}`. `input`, `request` and `from.<step>` take a JSON path (`{input.items.0.title}`), and a filter encodes the value: `{input|url}` in URLs, `{input|json}` inside JSON text. `{{` and `}}` are literal braces. Any setting can also be `@env:NAME` or `@var:NAME`.

Routes on a node step can only be chosen by a condition, since there's no agent to choose.

### Function steps

A function step's function gets the text that arrived, and optionally a context:

```python
# functions/checks.py
import json

def score(text, ctx):
    """ctx: step, flow, request, inputs, outputs (each step's latest answer), session_id, vars, log(), stopped()."""
    ctx.log("scoring")                       # shown in the chat's activity view
    draft = ctx.outputs.get("writer", "")
    return json.dumps({"words": len(draft.split()), "ok": len(draft) < 2000})
```

Raise to fail the step. Function files are loaded once and again only when they change, so module-level state carries over between runs.

### Your own node types

A node type is a folder in `nodes/`, with a manifest and the code:

```toml
# nodes/translate/node.toml
[node]
name = "translate"                # the folder's name; steps use it as their type
label = "Translate"
version = "0.1.0"
description = "Translates the input with DeepL"
requires = ["deepl>=1.16"]        # pip packages it needs (for sharing it; not installed for you)

[[field]]
key = "to"
kind = "enum"                     # string, text, number, bool, enum, list or dict
options = ["DE", "FR", "ES"]
required = true

[[field]]
key = "api_key"
kind = "string"
default = "@env:DEEPL_KEY"
```

```python
# nodes/translate/node.py
import deepl
from modulus.core.nodes import NodeError

def run(input, config, ctx):
    """input: the text that arrived. config: the step's settings. ctx: the flow, earlier steps, a logger."""
    key = config["api_key"]          # "@env:" and "@var:" values arrive resolved
    if not key:
        raise NodeError("set DEEPL_KEY", retry=False)
    ctx.log(f"translating to {config['to']}")
    return deepl.Translator(key).translate_text(input, target_lang=config["to"]).text

def check(config):   # optional: extra checks for `modulus verify`
    return []
```

The editor builds the step's form from the manifest, and `modulus verify` checks each step's settings against it. `run` returns text (anything else is sent on as JSON) and raises to fail the step: `NodeError` for errors that explain themselves (`retry=False` when trying again can't help); anything else is shown with its traceback. `ctx` has `step`, `flow`, `request`, `inputs` (`(step, text)` pairs), `outputs`, `session_id`, `vars`, `timeout`, `render(template)`, `path(relative)` (a path inside the project), `log(text)` and `stopped()`. The built-in types live in `modulus/core/nodes/builtin/` in the same format, so they double as examples. `modulus apply` picks up changes to a node's code without a restart.

### Subflows from packs

A flow step can run a flow installed from a pack by naming it `<pack>.<flow>`:

```toml
[step.build]
flow = "helper.greet"
next = ["finish"]
```

A deployment's `[flow.<name>]` node can run a pack flow the same way (`flow = "helper.greet"`). The pack's own agents, prompts, functions and `[vars]` defaults are loaded automatically, and your project's `modulus.toml` `[vars]` override the pack's defaults. See [Packs](packs.md).
