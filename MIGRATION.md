# Migrating to Modulus 0.23 (from 0.22 or earlier)

Modulus 0.23 removes deployments. A project is now agents and flows: the way people reach a flow (a terminal chat, a chat page, an HTTP endpoint, Discord) is a node inside the flow, not a separate file. This page explains what changed and how to move a project made for 0.22 or earlier. It is written so a person or a coding agent can follow it step by step.

## What changed

- **No more `deployments/`.** A project is `agents/` and `flows/`. A project that still has `deployments/*.toml` fails `modulus verify`, with a message pointing to `modulus migrate` and this page.
- **`[node.<name>]` replaces `[step.<name>]`** in flow files. `[flow]` still holds the flow's own settings. A node runs an agent (`agent = "x"`), another flow (`flow = "x"`), a node type (`type = "function"`, `template`, `http`, `read_file`, `write_file`, or a pack's `pack.type`), or is a trigger or a reply.
- **Triggers and replies.** Node types have a `kind` in `node.toml`: `"step"`, `"trigger"` (was `"source"`) or `"reply"` (was `"sink"`). A trigger is where work comes in, and it holds the conversation with whoever started a run (`ask`, `progress`, `failed`, `notify` moved from the sink to the trigger). A reply sends an answer out with `send`; it's an ordinary node reached by `next` and `routes`, and it ends its path.
- **Rules for flows with triggers.** A flow with triggers starts at its triggers (no `start`), nothing may lead into a trigger, at most one trigger may take over the terminal, and a flow with triggers can't run as a node of another flow.
- **Ports per trigger.** Every trigger that serves HTTP has a `port`. Triggers with the same port share one server; different ports get separate servers. The other `[deployment]` settings (`sweep_every`, `one_at_a_time`, `host`, `keep_runs`) are now `[flow]` settings.
- **Bundled packs** replace the deployment node types, with nothing to install: `terminal` (`terminal.chat`, `terminal.reply`, `terminal.print`), `web` (`web.chat`, `web.reply`) and `api` (`api.request`, `api.response`). A chat trigger must be able to reach a reply of its own pack.
- **Commands work on flows.** `modulus run <flow>` serves a flow's triggers; `modulus new <name>` creates an empty flow; `modulus config <flow>`, `modulus apply`, `modulus runs`, `modulus resume` and evals (`flow = "..."`, was `deployment = "..."`) all name flows.
- **The code pack** (0.2.0) ships `code.coding`, the reusable work, and `code.code`, a terminal chat around it. Flows that ran `code.code` as a node now run `code.coding`.
- **The discord pack** (0.2.0): `discord.interactions` is a trigger with a required `port` that holds the conversation, and `discord.thread` is a reply.

## Step 1: run `modulus migrate`

From the project folder (the one with `modulus.toml`), see what would change, then change it:

```bash
modulus migrate --check     # only says what it would do
modulus migrate
```

`modulus migrate` makes these changes, and prints one line for each:

- **Flow files:** `[step.<name>]` blocks become `[node.<name>]`, keeping comments and layout. A node that ran `code.code` now runs `code.coding`.
- **Your node types** (`nodes/<type>/node.toml`): `kind = "source"` becomes `"trigger"` and `kind = "sink"` becomes `"reply"`.
- **Evals** (`evals/*.toml`): `deployment = "..."` becomes `flow = "..."`.
- **Each `deployments/<name>.toml`** becomes `flows/<name>.toml`, or `flows/<name>_app.toml` when a flow already has that name:
  - `api`, `web` and `terminal` nodes become `api.request`, `web.chat` and `terminal.chat` triggers. Where the answer went back to them, a `<node>_reply` node (`api.response`, `web.reply`, `terminal.reply`) is added.
  - `flow` nodes become nodes that run the flow (`flow = "..."`).
  - Nodes of your own source and sink types become triggers and replies. A trigger that serves HTTP (its `node.py` defines `routes()`) gets the old `[deployment]` port.
  - `api` and `web` triggers get the old `[deployment]` port.
  - `console` nodes become `terminal.print` replies, and `file` nodes with an input become `write_file` nodes.
  - `text` nodes and `file` nodes without an input are left out, with a note: send that text with `modulus run <flow> -p "..."` instead.
  - Each node's `input` becomes `next` on the node it came from.
  - The old file is moved to `.modulus/migrated/deployments/`.
- **Installed packs** made for 0.22 or earlier (old node kinds, or `[step.*]` in their flows) are reported, not changed: reinstall each with `modulus install <pack>`.

Running it again changes nothing, so it's safe to run after fixing things by hand.

## Step 2: run `modulus verify` and fix what remains

```bash
modulus verify
```

Each message names the file, the node and the fix. These are the ones a migrated project can still show, and how to fix each.

### `[step.<name>]` blocks in a pack's flow

A pack installed for 0.22 still has old flows (`packs/<pack>/flows/*.toml: [step.x] blocks are now [node.x]`), or node types with the old kinds. Don't edit files under `packs/`: reinstall the pack.

```bash
modulus install <pack>
```

### A `text` or `file` node was left out

`modulus migrate` printed a note such as `text.question sent text through once at startup, which flows don't do`. Flows don't send text through at startup. Send it as one request instead:

```toml
# Before: deployments/weekly.toml
[text.question]
text = "Summarize this week's notes"

[flow.summary]
input = "question"

[file.out]
path = "summary.md"
input = "summary"
```

```toml
# After: flows/weekly.toml, written by modulus migrate
[node.summary]
flow = "summary"
next = ["out"]

[node.out]
type = "write_file"
path = "summary.md"
```

```bash
modulus run weekly -p "Summarize this week's notes"
```

A `file` node that read a document at startup is done the same way: pipe the file in (`modulus run weekly -p "Summarize this" < notes.md`), or add a `read_file` node at the start of the flow:

```toml
[node.notes]
type = "read_file"
path = "notes.md"
next = ["summary"]
```

### A source or sink node type written for deployments

`modulus migrate` changes the kinds, but not the code. Before 0.23, the sink held the conversation with the person; now the trigger does. Move `ask`, `progress`, `failed` and `notify` from the reply's `node.py` to the trigger's `node.py`, with the same arguments. `modulus verify` reports a reply node type that still defines any of them ("reply node type 'outbox' defines ask(), progress(), which only a trigger's module gets called with"): until they move, they are never called, so questions from tools fail with "no one to ask" and progress isn't shown.

```python
# Before: nodes/outbox/node.py (kind = "sink")
def send(reply_to, message, config, ctx): ...
def ask(reply_to, question, choices, wait_key, config, ctx): ...
def progress(reply_to, event, config, ctx): ...
def failed(reply_to, error, config, ctx): ...
def notify(reply_to, text, config, ctx): ...
```

```python
# After: nodes/outbox/node.py (kind = "reply")
def send(reply_to, message, config, ctx): ...
```

```python
# After: nodes/inbox/node.py (kind = "trigger")
def routes(config, ctx): ...
def ask(reply_to, question, choices, wait_key, config, ctx): ...
def progress(reply_to, event, config, ctx): ...
def failed(reply_to, error, config, ctx): ...
def notify(reply_to, text, config, ctx): ...
```

A trigger that serves HTTP needs a `port` on its node. `modulus migrate` sets it from the old `[deployment] port`; if the deployment had none, `modulus verify` says `Node 'inbox' serves HTTP: set port, ...`:

```toml
[node.inbox]
type = "inbox"
port = 8080
next = ["worker"]
```

Its routes are still served at `/hooks/<node name><path>`, now on that port.

### A deployment renamed to `<name>_app`

When a deployment and a flow had the same name (`deployments/research.toml` running `flows/research.toml`), the deployment became `flows/research_app.toml`, and `modulus migrate` said so. Run it with `modulus run research_app`, and update anything that named it: scripts, container settings, evals.

Runs, `--continue` sessions and waiting runs are kept per flow name, so the old deployment's history stays under `research` and isn't carried on by `research_app`. To keep the old name for the application instead, rename the work flow and the app flow, and update the node that runs the work:

```bash
git mv flows/research.toml flows/research_work.toml
git mv flows/research_app.toml flows/research.toml
```

```toml
# flows/research.toml
[node.research]
flow = "research_work"
next = ["ask_reply", "chat_reply"]
```

Search the project for other nodes and evals that ran the work flow by its old name (`flow = "research"`) and point them at the new one.

### A node runs a flow that has triggers

`Node 'x' runs flow 'y', which has triggers (...), so it can't run as a node: move the work into a flow without triggers`. A flow with triggers is an application; the work inside it must be its own flow to be reused. Split it:

```toml
# Before: flows/assistant.toml, run as a node by another flow
[node.chat]
type = "web.chat"
port = 8080
next = ["answer"]

[node.answer]
agent = "assistant"
next = ["chat_reply"]

[node.chat_reply]
type = "web.reply"
```

```toml
# After: flows/assistant.toml, the work (no triggers): other flows run this one
[node.answer]
agent = "assistant"
```

```toml
# After: flows/assistant_app.toml, how people reach it
[node.chat]
type = "web.chat"
port = 8080
next = ["assistant"]

[node.assistant]
flow = "assistant"
next = ["chat_reply"]

[node.chat_reply]
type = "web.reply"
```

### `code.code` is now `code.coding`

The code pack's reusable flow is `code.coding`; `code.code` is now a terminal chat around it, so it can't run as a node. `modulus migrate` updates `flow = "code.code"` in your flows. Then install the new pack, or `modulus verify` reports that `code.coding` doesn't exist:

```bash
modulus install code
```

```toml
# Before
[step.build]
flow = "code.code"
workspace = "@var:PRODUCT_DIR"

# After
[node.build]
flow = "code.coding"
workspace = "@var:PRODUCT_DIR"
```

### The Discord pack

Install the 0.2.0 pack, which has the new node kinds:

```bash
modulus install discord
```

Then give the `discord.interactions` node a `port` (if `modulus migrate` didn't set one), and move `progress` and `mention_on_question` from the `discord.thread` node to it: the trigger now posts progress and questions in the run's thread. `modulus verify` reports `'progress' isn't a setting of discord.thread nodes` until you do.

```toml
# Before: deployments/feedback.toml
[deployment]
port = 8790

[node.discord]
type = "discord.interactions"
commands = { bug = "Bug report from {user}: {description}" }

[flow.owner]
flow = "own_product"
input = "discord"

[node.thread]
type = "discord.thread"
input = "owner"
progress = "milestones"
mention_on_question = true
```

```toml
# After: flows/feedback.toml
[node.discord]
type = "discord.interactions"
port = 8790
commands = { bug = "Bug report from {user}: {description}" }
progress = "milestones"
mention_on_question = true
next = ["owner"]

[node.owner]
flow = "own_product"
next = ["thread"]

[node.thread]
type = "discord.thread"
```

The Interactions Endpoint URL in the Discord Developer Portal stays `https://<your-host>/hooks/<node name>/interactions`, now served on the node's `port`.

### Evals

`modulus migrate` renames `deployment = "..."` to `flow = "..."`. An eval file that still says `deployment` is refused with that fix. If its deployment became `<name>_app`, point it at the new name:

```toml
# Before
deployment = "support"

# After
flow = "support"
```

### Other messages

- `Node 'x' is a chat waiting for an answer, but no terminal.reply node can be reached from it`: a chat trigger's answer must reach a reply of its own pack. Add one (`terminal.reply` for `terminal.chat`, `web.reply` for `web.chat`, `api.response` for `api.request`) where the answer is ready.
- `start is set, but a flow with triggers starts at its triggers`: remove `start` from `[flow]`.
- `Node 'x' is a reply, which ends its path`: remove its `next` or `routes`.
- `Node 'x' leads to trigger 'y'`: nothing may lead into a trigger; lead to the node after it instead.

## Step 3: run it

```bash
modulus run <flow>                     # serve the flow's triggers (and chat, if it has a terminal.chat)
modulus run                            # choose among the flows that have triggers
modulus run --all                      # every flow that has triggers
modulus run <flow> -p "a request"      # one request, the answer on stdout
```

With `-p`, a request to a flow with triggers comes in through its first chat trigger (or its first trigger), reply nodes hold back what they'd send, and that answer is printed (or the flow's own answer, if no reply was reached). The run is recorded like any other, so it can be resumed. A flow without triggers answers `-p` directly. `modulus run <flow>` without `-p`, for a flow without triggers, is refused: it has nothing to serve.

## A whole project, before and after

Before, a flow and a deployment that served it:

```toml
# flows/research.toml
[flow]
start = "researcher"
max_rounds = 3

[step.researcher]
agent = "researcher"
next = ["verifier"]

[step.verifier]
agent = "verifier"
routes = [
    { label = "approved", to = "@exit", when = "The answer is correct" },
    { label = "revise", to = "researcher", when = "Something is missing or wrong" },
]
```

```toml
# deployments/default.toml
[deployment]
port = 8080
keep_runs = 100

[api.ask]
path = "/research"
input = "research"

[web.chat]
path = "/chat"
title = "Research"
input = "research"

[flow.research]
flow = "research"
input = ["ask", "chat"]

[console.log]
input = "research"
```

After, the work flow (only the block names change) and the application flow that replaces the deployment:

```toml
# flows/research.toml
[flow]
start = "researcher"
max_rounds = 3

[node.researcher]
agent = "researcher"
next = ["verifier"]

[node.verifier]
agent = "verifier"
routes = [
    { label = "approved", to = "@exit", when = "The answer is correct" },
    { label = "revise", to = "researcher", when = "Something is missing or wrong" },
]
```

```toml
# flows/default.toml
[flow]
keep_runs = 100

[node.ask]
type = "api.request"
path = "/research"
port = 8080
next = ["research"]

[node.ask_reply]
type = "api.response"

[node.chat]
type = "web.chat"
path = "/chat"
title = "Research"
port = 8080
next = ["research"]

[node.chat_reply]
type = "web.reply"

[node.research]
flow = "research"
next = ["ask_reply", "chat_reply", "log"]

[node.log]
type = "terminal.print"
```

`modulus run default` serves both triggers on port 8080, and `modulus run research -p "..."` (or `modulus run default -p "..."`) answers one request from the command line. Keeping the work (`research`) apart from the way people reach it (`default`) is the pattern to follow: the work can run as a node of any other flow, and the application flow can gain a terminal chat or a Discord trigger without touching it.

## Smaller behavior changes

- **Monthly budget.** The `[budget]` check now runs only before agent and subflow nodes, which can call models. Functions, templates and replies still run when the month's budget is spent, so an answer that's ready still gets sent.
- **Worktrees.** A flow with `isolation = "worktree"` run as a node gets its own worktree, unless the flow running it already has one; then it works in that one.
- **Runs and sessions are kept per flow.** `modulus runs`, `modulus resume`, `--continue` and `--resume` are keyed by flow name. A migrated deployment keeps its name when no flow had it, so its sessions and waiting runs carry on. One renamed to `<name>_app` does not.
- **The home project** (`modulus`, `modulus flow`) is upgraded automatically the first time you use it: `flows/code.toml` is a terminal chat around `flows/coding.toml`, and `flows/flow.toml` one around `flows/building.toml`.
