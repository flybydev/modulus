# Flows

A flow is a graph of nodes, each a `[node.<name>]` block in `flows/<name>.toml`. A node runs an agent (`agent = "..."`), [another flow](#flows-inside-flows-and-routers) (`flow = "..."`) or a [node type](#node-types) (`type = "..."`: an HTTP call, a Python function, a template, a file), and its answer goes to the nodes it leads to. A flow has one input and one output: the input goes to the start nodes, and the output is the answer of the node where it ends. Two more kinds of node connect a flow to the people who use it: triggers, where work comes in (a terminal chat, a chat page, an HTTP endpoint, Discord), and replies, where answers go out. They're described in [Triggers and replies](triggers.md). For the patterns flows are used for, see [the orchestration guide](orchestration.md).

```toml
# flows/research.toml
[flow]
description = "Research a question until the verifier approves the answer"
start = "researcher"
max_rounds = 3
max_cost = 2.00     # optional: the most one run may cost, in dollars, across every agent

[node.researcher]
agent = "researcher"
next = ["analyst"]

[node.analyst]
agent = "analyst"
next = ["verifier"]

[node.verifier]
agent = "verifier"
routes = [
    { label = "approved", to = "@exit", when = "The answer is correct, complete and supported by the evidence" },
    { label = "revise", to = "researcher", when = "Something is missing, wrong or unsupported" },
]
```

## `[flow]` settings

| Setting | |
| --- | --- |
| `start` | The nodes that get the flow's input. Defaults to every node nothing leads to; a flow that's all loop needs it. A flow with triggers starts at its triggers and has no `start`. |
| `max_rounds` | How many times each node may run in a flow, whatever edge delivers it (default 3). |
| `on_max_rounds` | A node that gets the work when a loop runs out of rounds, instead of ending the flow with whatever came last. A function or node type there can call `ctx.more_rounds()` to let the loops go round `max_rounds` more times and send the work back, for example after asking the person. |
| `max_cost` | The most one run may cost, in dollars, across every agent in it. |
| `parallel` | `false` runs nodes one at a time even when several are ready (default `true`). |
| `isolation` | `"worktree"` runs the flow in a temporary git worktree on its own branch (`modulus/<flow>-<id>`). On every exit, any uncommitted changes are committed to that branch (with a `[modulus] warning:` naming it) so work is never lost. Stopped, failed, or paused runs keep their worktree and branch so `modulus resume` reuses them; completed runs remove the worktree and delete the branch only when it has no unmerged commits. Starting a run also [tidies up after earlier ones](#what-a-new-run-clears-away); work that isn't proved to be on the current branch is always kept. The next request in the same conversation, also after a restart (`--continue`), carries on from unmerged work the last one left; `/new` starts afresh. When the checkout has uncommitted or untracked files, the worktree starts from a snapshot of it, so the agents see the files as they are (a warning at the start names them). Only the work after the snapshot lands: a change that applies and passes its checks without those files is committed and merged as usual, and one that needs them is applied to the working tree, uncommitted, for the person to commit with their own work. A flow with this setting can run as a node of another flow, with or without it. Inside another isolated flow it gets a worktree and a branch of its own, made from the outer flow's worktree as it is then, uncommitted files included. Its merge step lands its work on the outer flow's branch, not on yours. Without a merge step its branch is kept, and a warning names it: the outer flow's next nodes don't have that work. When its node names another `workspace`, it starts from that repository and its work lands there. |
| `description` | One line, for the editor's library. |
| `host`, `one_at_a_time`, `keep_runs`, `sweep_every` | For a flow with triggers: see [Triggers and replies](triggers.md#flow-settings-for-triggers). |

## What a new run clears away

Once its worktree is made, a flow with `isolation = "worktree"` clears what earlier ones left in the repository. It does so in the background, so the run doesn't wait for it, and one run at a time. If that fails or is cut off, the next run does it. It removes:

- **Worktrees whose work has landed**, when they have no uncommitted or untracked files and no run uses them. That includes one a merge left without its branch.
- **Worktrees nothing has touched for a day**, with no uncommitted or untracked files. Their branch is kept, with the work on it.
- **Branches whose work has landed**, and branches with no commits of their own, when no worktree uses them.
- **Branches with only the snapshot of your uncommitted files on them**, a day after it was made, when no run can go on from them. A stopped or failed run can be resumed for 14 days, or until there are 50 newer unfinished ones.

Work has landed when one of the commits on the current branch is proved to have everything it changes, whether it was merged, squashed or replayed there. Names, dates and commit messages don't count. When `main` changed or took back the same lines later, the work has still landed: it's in the history.

Everything else is kept: work that isn't proved to have landed (work that was changed on its way in, for example, or that landed more than 500 commits ago), a worktree whose merge is queued, a branch with an unfinished `update_branch`, and any branch whose name isn't one Modulus gives (`modulus/<flow>-<8 hex digits>` or `modulus/detached-<commit>`), such as your own `modulus/my-idea`. The search takes about a second at most. What it doesn't get to waits for the next run, and what hasn't landed is remembered in the repository's `.git` folder (`modulus-not-landed.json`, safe to delete), so it's looked at again only when `main` changes the same files.

## Where answers go

- **`next`** passes the node's answer to every node listed. Listing several runs them all (a fan-out). A node that several nodes lead to waits until all of them that will run have answered, then gets all their answers (a join), in the order of the file whichever finished first. Entries can have [conditions](#conditional-edges).
- **`routes`** chooses exactly one path. A route leads to a node, or to `@exit` to end the flow there. Each is chosen, in this order:
  1. by a **condition** (`contains`, `regex`, or an `if` table): the first route whose condition matches the answer is taken, with no judgment needed from a model;
  2. by the **agent**: routes with a `when` description are listed in its instructions, and it ends its reply with `ROUTE: <label>`. That line is removed from the answer (also inside Markdown like `**ROUTE: approved**`);
  3. otherwise, the first route without a condition.
- **Loops**: a `next` or route that leads back to an earlier node makes a loop; no node runs more than `max_rounds` times, whatever edge delivers it.
- A node with neither `next` nor `routes` ends the flow. If parallel branches end in different nodes, the output has a section per node.

## What each node is sent

The first node gets the request as it is. Every other node gets the request and the answers that led to it (`## From analyst`), and on later rounds of a loop its own previous answer, so a researcher sent back by a verifier sees its draft and the critique. A node that answered with nothing (a router that only picked a route) adds nothing.

| Node setting | |
| --- | --- |
| `title = "coder"` | On a node that runs an agent or a flow: the name people see for it in the terminal chat, before the agent's own `title`. Without either it's the agent's or the node's name. `title = ""` on a node that runs a flow shows only what runs in it. Inside a node with a title, an agent of the same name gets no line of its own for its first round. |
| `previous_answer = false` | Leave its previous answer out on later rounds: for loops that hand it new work each round. |
| `keep_context = true` | Carry on its whole conversation across rounds (what it read, the tools it called), sent only what came back since, with the same system prompt so a provider's prompt cache still covers the rest. The coder's lead and Flow work this way. |
| `escalate_after = 2` | On an agent step with `keep_context` whose agent has `escalate_llm`: once the step has been sent back this many times, its next rounds run on that stronger model, with the same conversation. A cheaper model does most of the work, and a round it's stuck on gets the stronger one. The coder's lead escalates from its third round. |
| `output_schema = "@file:schemas/review.json"` | On an agent step: a JSON Schema this node's answer must match, in place of its agent's own `output_schema` (see [Structured answers](agents.md#structured-answers)). The answer is the JSON text, so later nodes read its fields: `{from.review.verdict}` in a template, `json = "verdict"` in a condition. |
| `input = "{request}"` | On a flow node: what the inner flow gets, as a template. |
| `timeout`, `retries`, `retry_delay`, `on_error` | See [when a node fails](#when-a-node-fails). |
| `lock`, `lock_ttl` | Run the node in one run at a time across the flow's runs. See [locked nodes](#locked-nodes). |
| `isolation = "none"` | In a flow with `isolation = "worktree"`: this node only reads, so it doesn't need the worktree. The worktree is made just before the first node without this setting, or the first that runs an isolated flow (unless that node names a `workspace`), so that its work lands there; until then nodes work in the person's checkout, where the code agent's `run_command` runs only commands that read. Its other tools aren't restricted, so give such a node an agent that can't edit files. A run that already has a worktree (it was resumed, or carries on from unmerged work) uses it for every node. |

When a loop runs an agent several times, only its final answer is saved to its memory.

## Parallel nodes

Nodes that are ready at the same time (none of them can still be reached from another node that's waiting) run at the same time, each with its own copy of its agent. Their answers are passed on in the file's order, so the result never depends on which finished first. The same agent can be in several nodes (`[node.second_opinion] agent = "analyst"`) and in any number of flows. `parallel = false` under `[flow]` turns this off, for a local model that can only serve one request at a time.

## Conditional edges

An entry of `next` can be a node name (always taken), or a table with a condition:

```toml
[node.analyst]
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
| `tool = "hand_over"` | the node's agent called this tool, and the call succeeded. A model can write anything in its answer, but not this, so use it for a step that needs a tool's say, such as a person's yes. A tool that asks for one has to raise on a no, and ask only when `can_ask_now()` (`modulus.core.resources.human`): when a run stops to wait for an answer, that answer, a no included, becomes the call's result. `modulus verify` reports a tool the agent doesn't have. A tool from an MCP server is named `<block>_<tool>`. |
| `not = true` | flips the result |

Routes take the same `if` table (`{ label = "approved", to = "@exit", if = { json = "verdict", value = "approved" } }`). In the editor, click a wire to set its condition; conditional wires are dotted and labeled with their test.

## When a node fails

A node fails when its model or service can't be reached, its function raises, an HTTP call returns an error status, or it takes longer than its `timeout`. Each node can say what happens then:

```toml
[node.fetch]
type = "http"
url = "https://api.example.com/weather?city={input|url}"
timeout = 10          # seconds the node may take, not counting time spent waiting for your answers or for a
                      # lock another session holds (default: no limit, 30s for an HTTP request)
retries = 2           # run it again up to twice...
retry_delay = 1       # ...waiting 1s, then 2s (doubling each time)
on_error = "apology"  # then send the error to this node, or "@exit" to answer with the error
next = ["analyst"]
```

Without `on_error`, a failed node fails the request: an `api.request` trigger responds with HTTP 500 and `{"error", "flow", "step"}`, and the chat page shows the error with the trace. With `on_error`, the node it names gets `Step 'fetch' failed: ...` (an agent sees it under `## Error from fetch`) and the flow carries on. Errors that retrying can't fix, like an HTTP 404 or a missing file, aren't retried. A failed run can be resumed from the failed node once the cause is fixed (see [Running](running.md#pausing-and-resuming)).

Python code can't be ended from outside, so a function or node type that runs past its `timeout` fails the node but goes on running until it returns, with whatever it started. One that must clean up or answer for itself keeps its own, slightly shorter limit from `ctx.timeout`, as the code agent's merge does (see [the merge](code.md)).

For model failures inside an agent node, a [fallback LLM](agents.md#fallbacks) is usually better than node retries: it retries the one model call, not the whole node and its tool calls.

## Locked nodes

A node with `lock = "<name>"` runs in one run at a time across the flow's runs, in the order runs reach it:

```toml
[node.release]
type = "function"
function = "functions/steps.release"
lock = "release"
lock_ttl = 600   # seconds before a dead holder's lease expires (default 600)
```

While the node runs (including its retries), it holds and renews a lease (`lock-<name>`) in the project's state store, releasing it when the node finishes, fails, or is stopped. A run that reaches the node while the lock is held joins a FIFO queue in the state store, switches to status `"waiting"` without holding a thread, and is resumed from its checkpoint when the holder releases or when the flow's sweep (`sweep_every`) finds the lock free. Lock names may use letters, digits, `-` and `_`.

## Flows inside flows, and routers

A node with `flow = "<name>"` runs another flow as one node: it gets what an agent node would, and the inner flow's answer is its answer. Retries, `timeout`, `on_error`, `next` and `routes` work as for any node, and the activity view and trace show the inner flow's nodes under it.

The inner flow must have no triggers: a flow with triggers is an application, and can't run as a node of another. Keep reusable work in a flow without triggers, and reach it from a small flow that has the triggers and replies (see [Triggers and replies](triggers.md)).

A flow node may also set `workspace` (a path or `@var:NAME`) to run the inner flow against that folder: its worktree isolation branches from that repository, and code tools operate in it. `modulus verify` checks that a literal `workspace` points to an existing folder.

Together with routes, that makes a router: an agent that reads the request and picks the flow that handles it.

```toml
# flows/assistant.toml
[node.router]
agent = "router"     # a cheap model, no tools; its prompt says to reply with the ROUTE line only
routes = [
    { label = "ask", to = "ask", when = "A question about the code" },
    { label = "code", to = "code", when = "A request to change the code" },
]

[node.ask]
flow = "ask"

[node.code]
flow = "code"
```

A router that answers with the ROUTE line alone adds nothing, so the flow it picks gets the request exactly as it was sent. If it doesn't name a route, the first route without a condition is taken, so put the safe choice first. Give it a `conversation` memory so follow-ups ("now add a test for it") are read in context. `modulus run` loads the flows a flow runs without listing them, and `modulus verify` catches flows that run each other in a circle.

## Node types

A node with a `type` runs a node type instead of an agent: no model call, just the node's job. Its settings sit in the node's block, next to `next`, `retries` and the rest:

| Type | What it does | Settings |
| --- | --- | --- |
| `http` | Calls a URL. Its output is the response, or one field of it (`json_path`). With `output = "input"` it passes its input on unchanged, for pushing data out (webhooks, Slack, another service). | `url`, `method`, `headers`, `body` or `json`, `json_path`, `output` |
| `function` | Runs a Python function on the input: `fn(text)`, or `fn(text, ctx)` to see earlier nodes, the session and `[vars]`. What it returns is the output (non-text values become JSON). | `function = "functions/clean.strip_html"` |
| `template` | Builds text from the input and earlier nodes: combine answers, pull a field out of JSON, wrap text in instructions. | `template` |
| `read_file` | Reads a file: text, a PDF or a Word file, whose text is the output (a PDF's pages marked `[Page N]`). A path written as is can be anywhere (`~/Documents/report.pdf`); one built from placeholders must stay inside the project. | `path`, `missing = "error" \| "empty"` |
| `write_file` | Writes its input to a file in the project, then passes the input on. | `path`, `append` |

```toml
[node.brief]
type = "template"
template = """Write a briefing for a pilot about {input.city}.
Research notes:
{from.researcher}"""
next = ["writer"]
```

Template settings (`url`, `headers`, `body`, `json`, `template`, `path`) fill in placeholders before the node runs: `{input}`, `{request}` (the flow's input), `{from.<node>}` (a node's latest answer in this run), `{vars.NAME}`, `{env.NAME}` and `{session_id}`. `input`, `request` and `from.<node>` take a JSON path (`{input.items.0.title}`), and a filter encodes the value: `{input|url}` in URLs, `{input|json}` inside JSON text. `{{` and `}}` are literal braces. Any setting can also be `@env:NAME` or `@var:NAME`.

Routes on a node without an agent can only be chosen by a condition, since there's no agent to choose.

### Function nodes

A function node's function gets the text that arrived, and optionally a context:

```python
# functions/checks.py
import json

def score(text, ctx):
    """ctx: step, flow, request, inputs, outputs (each node's latest answer), session_id, vars, log(), notice() (a line
    that stays in the chat's transcript), stopped(), more_rounds(), tool_calls (the calls of each agent node's latest round: name, arguments, result, is_error),
    trace (what each step of this run did so far, a subflow's steps under its own "trace")."""
    ctx.log("scoring")                       # shown in the chat's activity view
    draft = ctx.outputs.get("writer", "")
    return json.dumps({"words": len(draft.split()), "ok": len(draft) < 2000})
```

Raise to fail the node. Function files are loaded once and again only when they change, so module-level state carries over between runs.

### Your own node types

A node type is a folder in `nodes/`, with a manifest and the code:

```toml
# nodes/translate/node.toml
[node]
name = "translate"                # the folder's name; nodes use it as their type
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
    """input: the text that arrived. config: the node's settings. ctx: the flow, earlier nodes, a logger."""
    key = config["api_key"]          # "@env:" and "@var:" values arrive resolved
    if not key:
        raise NodeError("set DEEPL_KEY", retry=False)
    ctx.log(f"translating to {config['to']}")
    return deepl.Translator(key).translate_text(input, target_lang=config["to"]).text

def check(config):   # optional: extra checks for `modulus verify`
    return []
```

The editor builds the node's form from the manifest, and `modulus verify` checks each node's settings against it. `run` returns text (anything else is sent on as JSON) and raises to fail the node: `NodeError` for errors that explain themselves (`retry=False` when trying again can't help); anything else is shown with its traceback. `ctx` has `step`, `flow`, `request`, `inputs` (`(node, text)` pairs), `outputs`, `session_id`, `vars`, `timeout`, `render(template)`, `path(relative)` (a path inside the project), `log(text)` and `stopped()`. A node that waits for something that isn't its own work can stop its `timeout` meanwhile, with `with clocks_paused():` from `modulus.core.resources.human` around the wait. The built-in types live in `modulus/core/nodes/builtin/` in the same format, so they double as examples. `modulus apply` picks up changes to a node's code without a restart. Node types with `kind = "trigger"` or `kind = "reply"` are written differently: see [Triggers and replies](triggers.md#writing-a-trigger-or-reply-node-type).

### Subflows from packs

A flow node can run a flow installed from a pack by naming it `<pack>.<flow>`:

```toml
[node.build]
flow = "helper.greet"
next = ["finish"]
```

The pack's own agents, prompts, functions and `[vars]` defaults are loaded automatically, and your project's `modulus.toml` `[vars]` override the pack's defaults. See [Packs](packs.md).
