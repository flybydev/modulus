# Deployments

A deployment wires flows to the outside world. Each node names the node its `input` comes from: a value starts at a source (a request, a chat message, a text node), goes through the nodes that take it as input, and when it gets back to the node it came in on, it becomes the response.

```toml
# deployments/default.toml
[deployment]
port = 8080

[api.ask]                     # POST /research: the request goes out to the flow,
path = "/research"            # and what comes back into `input` is the response
input = "research"
input_schema = { question = "string" }
trace = false                 # true: respond {"output": ..., "trace": [what every step did]}

[web.chat]                    # chat with the flow in the chat page `modulus run` opens
path = "/chat"
input = "research"
title = "Research"

[flow.research]
flow = "research"             # flows/research.toml (defaults to the node's name)
input = ["ask", "chat"]       # each request from either runs the flow; the answer goes back to whichever sent it
```

## Nodes

| Node | Output | Input |
| --- | --- | --- |
| `api` (`path`, `input_schema`, `trace`) | each request's body | the response |
| `web` (`title`, `path`) | each message typed in the chat page | the reply |
| `terminal` (`title`, `undo`) | each message typed in the terminal | the reply |
| `flow` (`flow`) | the flow's answer | runs the flow on what arrives |
| `text` (`text`) | its text, once, when the deployment starts | |
| `console` | | prints what arrives |
| `file` (`path`, `append`) | without an input: its file's text, once, when the deployment starts (a PDF's or Word file's too) | writes what arrives to the file |
| `node` (`type`, plus the node type's fields) | `source` node types: starts background runs from HTTP routes under `/hooks/<name>` | `sink` node types: delivers replies, progress, and failures using the run's `reply_to` |

A `web` node is a chat page in the browser, and a `terminal` node is a chat in the terminal `modulus run` runs in. Both are wired the same way (`[terminal.chat]` with `input = "<flow node>"`, and the flow node's `input = "chat"`); only `web` needs a port. Files that say `[chat.<name>]`, from before `web` was called that, still work.

A terminal node's `undo` names a function (`"functions/<file>.<fn>"`) that `/undo` and `/rewind` call with the time the last request started, to take back what it did; the coder's puts changed files back. Agents with conversation memory forget the exchange either way.

Flows can be chained (`text → flow A → flow B → console`), and a deployment with no `api`, `web` or `terminal` node exits once its text has been processed, which makes deployments like `text → flow → file` batch jobs.

## Requests

A request body becomes the flow's input like this: a plain-text body is used as it is, a JSON body with one string field becomes that string, and any other JSON body is passed on as JSON. A `session_id` field is taken out first and selects the conversation, for agents with conversation memory.

```bash
curl -X POST http://localhost:8080/research -H "Content-Type: application/json" \
     -d '{"question": "Why is the sky blue?", "session_id": "operator-1"}'
```

A web node's path answers `POST` requests like an API node too, and with `"stream": true` it answers with one JSON object per line as the flow runs (see [Running: the chat page](running.md#the-chat-page)).

## Concurrency

Requests in different conversations run at the same time, so two people chatting don't wait for each other: each flow step runs its own copy of its agent. Requests in one conversation take turns, so a follow-up sees the answer before it, and requests without a `session_id` take turns with each other.

| `[deployment]` setting | |
| --- | --- |
| `port`, `host` | Where `api` and `web` nodes are served (`host` defaults to `0.0.0.0`). Two deployments can't share a port. |
| `one_at_a_time` | `true` makes every request wait for the one before, for function tools that keep state of their own. |
| `keep_runs` | Finished runs kept as history (default 200; `0` keeps none). See [Running: run history](running.md#run-history). |
| `sweep_every` | Seconds between background sweeps that resume runs waiting on a free step lock (default 30). |

## Documents

A `file` node without an input reads its file when the deployment starts and sends the text on, so a deployment can process a document as a batch job. For other ways of working with documents, see [Agents: working with documents](agents.md#working-with-documents).

## Source and sink nodes

A project can define its own deployment node types under `nodes/<type>/` with `kind = "source"` or `kind = "sink"` in `node.toml`, and wire them in a deployment with `[node.<name>]` and `type = "<type>"`.

- **Source nodes** (`kind = "source"`) define `routes(config, ctx)` in `node.py`, returning `(method, path, handler)` tuples mounted at `/hooks/<node_name><path>`. Each handler receives an `HttpRequest` and returns an `HttpResponse` (or a dict/str/bytes). `ctx.start_run(text, reply_to=..., session_id=...)` starts a run in the background and returns its `run_id` immediately; `ctx.runs()` lists recent runs and `ctx.stop(run_id)` stops an active run.
- **Sink nodes** (`kind = "sink"`) define `send(reply_to, message, config, ctx)` and optionally `progress(reply_to, event, config, ctx)` and `failed(reply_to, error, config, ctx)`. The `reply_to` value passed to `start_run` is persisted on the run record (so `resume()` preserves it) and is available to flow steps via `ctx.reply_to` and `{reply_to.<key>}` templates.

```toml
# nodes/inbox/node.toml
[node]
name = "inbox"
kind = "source"
```

```python
# nodes/inbox/node.py
from modulus.core.nodes import HttpResponse

def routes(config, ctx):
    def handle(req):
        data = req.json()
        run_id = ctx.start_run(data["text"], reply_to={"channel": data["channel"]})
        return HttpResponse(202, {"run_id": run_id})
    return [("POST", "/events", handle)]
```

```toml
# nodes/outbox/node.toml
[node]
name = "outbox"
kind = "sink"
```

```python
# nodes/outbox/node.py
def send(reply_to, message, config, ctx):
    ctx.log(f"-> {reply_to['channel']}: {message}")
```

```toml
# deployments/default.toml
[deployment]
port = 8080

[node.hooks]
type = "inbox"

[flow.worker]
input = "hooks"

[node.reply]
type = "outbox"
input = "worker"
```

### Asking from a deployment

Tools can call `modulus.core.resources.human.ask_user(question, choices)` during a source-triggered run without holding a thread while waiting for an answer. Define `ask(reply_to, question, choices, wait_key, config, ctx)` on a downstream sink node and call `ctx.resume_waiting(wait_key, answer)` from a source route when the reply arrives:

- When `ask_user` is called (and no live asker such as the terminal chat is active), the deployment generates a random `wait_key`, calls the sink's `ask(...)`, records the wait on the run record, checkpoints the agent's pending tool call, and stops the run with status `"waiting"`.
- When the person answers later (even after a process restart), the source calls `ctx.resume_waiting(wait_key, answer)`. It atomically claims the waiting run via compare-and-swap, clears the wait, and resumes the run in the background with `answer` as the pending `ask_user` tool result. Unknown or already-answered keys raise `KeyError`.
- Waiting runs appear in `ctx.runs()` with status `"waiting"` and can be cancelled with `ctx.stop(run_id)`. Without a downstream sink defining `ask()`, `ask_user` raises `NoOneToAsk`.

Sinks can also define an optional `notify(reply_to, text, config, ctx)` entry point for out-of-band notices from the runtime, such as monthly budget warnings (`warn_at`) and budget-exhausted pauses. When a run has no downstream sink with `notify()`, the notice is printed as `[modulus] warning: ...` to stderr.
