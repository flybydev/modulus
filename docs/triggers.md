# Triggers and replies: how people reach a flow

A flow does its work when something sends it some. Two kinds of node connect a flow to the people and services that use it:

- A **trigger** node is where work comes in: a chat in the terminal, a chat page in the browser, a JSON endpoint, a Discord command. Each message or request it gets starts a run of the flow.
- A **reply** node is where an answer goes out: back to the terminal or the chat page, as the response to the request, into a Discord thread. A reply is an ordinary node, reached by `next` and `routes` like any other, so conditions can decide where an answer goes.

A flow with triggers is an application: `modulus run <flow>` serves it (see [Running](running.md)). A flow without triggers is reusable work that other flows run as a node, or that takes one request from the command line with `modulus run <flow> -p "..."`.

```toml
# flows/app.toml: the research flow over HTTP and on a chat page, both on port 8080
[flow]
description = "Research questions over HTTP or on a chat page"

# POST /research {"question": "..."} runs the flow and responds with its answer
[node.ask]
type = "api.request"
path = "/research"
port = 8080
input_schema = { question = "string" }
next = ["research"]

# A chat page at http://localhost:8080/chat
[node.chat]
type = "web.chat"
path = "/chat"
port = 8080
title = "Research"
next = ["research"]

# The work itself: flows/research.toml, which has no triggers
[node.research]
flow = "research"
next = ["ask_reply", "chat_reply"]

[node.ask_reply]
type = "api.response"

[node.chat_reply]
type = "web.reply"
```

This is the project `modulus example` creates. A request to `/research` runs `research` and the answer reaches both replies, but each reply only answers runs its own trigger started: `api.response` answers the HTTP request, and `web.reply` the chat page. Keeping the work in its own flow (`research`) and the way people reach it in another (`app`) means the work can be reused anywhere, and tried with `modulus run research -p "..."`.

## Triggers

- A flow with triggers starts at its triggers, so it has no `start` setting. Each run starts at the trigger that got the request and goes to the nodes that trigger leads to; the flow's other triggers aren't part of that run.
- A trigger needs `next` (or `routes`): somewhere for the work to go. Nothing may lead into a trigger.
- At most one trigger in a flow may take over the terminal (`terminal.chat` does).
- A flow with triggers can't run as a node of another flow. Put the work in a flow without triggers, and run that one from both.
- A chat trigger (`terminal.chat`, `web.chat`, `api.request`) waits for its answer, so a reply of its own pack (`terminal.reply`, `web.reply`, `api.response`) must be reachable from it; `modulus verify` reports one that can't reach any.

### Ports

Every trigger that serves HTTP has a `port`, the port its server listens on. Triggers with the same port share one server, on different paths; triggers on different ports get separate servers. Any trigger may set `port`, whether its node type lists the setting or not, and `modulus verify` asks for one on every trigger that serves HTTP. Two flows running at the same time can't use the same port.

### Flow settings for triggers

These `[flow]` settings only matter for a flow with triggers:

| Setting | |
| --- | --- |
| `host` | The address its servers listen on (default `0.0.0.0`). |
| `one_at_a_time` | `true` makes every request wait for the one before, for function tools that keep state of their own. |
| `keep_runs` | Finished runs kept as history (default 200; `0` keeps none). See [Running: run history](running.md#run-history). |
| `sweep_every` | Seconds between background sweeps that resume runs waiting on a free node lock or on the monthly budget (default 30). |

## Replies

A reply sends what reaches it where it publishes, and ends its path: it has no `next` or `routes`. Since it's an ordinary node, a flow can send its answer to one place or another depending on what happened:

```toml
# flows/support.toml (needs the discord pack: `modulus install discord`)
[node.chat]
type = "terminal.chat"
next = ["triage"]

[node.triage]
agent = "triage"
next = [
    "answer",                                                       # always
    { to = "team", if = { json = "severity", op = ">=", value = 4 } },   # and serious problems
]

# Serious problems also go to the team's Discord channel
[node.team]
type = "discord.thread"
channel = "@env:DISCORD_TEAM_CHANNEL"

[node.answer]
type = "terminal.reply"
```

A reply of a chat's pack answers only runs that pack's trigger started: a `web.reply` doesn't answer a terminal chat's run. A reply from another pack publishes where its own settings say (a Discord pack's `channel`, say), or wherever the run's trigger recorded (a Discord thread).

With `modulus run <flow> -p "..."`, replies send nothing: what would have been sent is the answer printed.

## Bundled packs

Four packs come with Modulus, so their node types work without installing anything:

| Node type | Kind | Settings | |
| --- | --- | --- | --- |
| `terminal.chat` | trigger | `title`, `undo`, `resume_command`, `listening`, `plan`, `job_left`, `rounds`, `risks` | A chat in the terminal `modulus run` runs in; each message starts a run. |
| `terminal.reply` | reply | | The chat's answer. |
| `terminal.print` | reply | | Prints what reaches it in the terminal, as `[<node>] <text>`. |
| `web.chat` | trigger | `path`, `port`, `title` | A chat page in the browser; each message starts a run. |
| `web.reply` | reply | | The chat page's answer. |
| `api.request` | trigger | `path`, `port`, `input_schema`, `trace` | A JSON endpoint (`POST <path>`); each request starts a run. |
| `api.response` | reply | | The response to the request. |
| `schedule.cron` | trigger | `every` or `cron`, `message`, `timezone`, `catch_up`, `at_start`, `session` | Starts a run with `message` on a schedule. See [Schedules](#schedules). |

`path` defaults to `/<node name>`. A terminal chat's `undo` names a function (`"functions/<file>.<fn>"`) that `/undo` and `/rewind` call with the time the last request started, to take back what it did; the code agent's puts changed files back. Agents with conversation memory forget the exchange either way. `resume_command` is the command shown when you leave the chat, to carry the session on (`{session}` is replaced with its id). `listening` names a function that says who gets the person's next message, for the line under the prompt: it's called with the session's id and whether a request is running, every two seconds, and returns a name, or `""` to show nothing. `plan` names a function that returns a conversation's [plan](running.md#the-plan), for when no request has written one: it's called with the session's id, every two seconds, and returns `{"items": [{"text": ..., "status": "todo", "doing" or "done"}], "text": a written plan in Markdown}`, both empty when there's none. `job_left` names a function for a chat that [reports to another and has workers of its own](protocol.md#jobs): it's called with the session's id, and returns what is left of the job when no worker is at it, or `""` when it's done. `rounds` names a function for a chat that [reports to another](protocol.md#reports) and whose flow answers in rounds: it's called with a run's trace (what every node did) when a request ends, and returns every round's answer, the last one's too, oldest first, as `[{"answer": ..., "why": what sent it back}]`, so the report has the earlier answers too. `risks` names one that is called with the same trace and returns what the run left open, as a list of short texts. Each has two seconds; when one fails, the report goes without what it would say, and the chat says why.

An `api.request` with `trace = true` responds with `{"output": ..., "trace": [what every node did]}`. `input_schema` documents the request body.

### Schedules

A `schedule.cron` trigger starts a run on its own: every so often (`every = "30m"`, in `s`, `m`, `h`, `d` or `w`, one minute at least), or at the times of a five-field cron expression (`cron = "0 9 * * 1-5"`: minute, hour, day of the month, month, day of the week, with `*`, lists, ranges, steps like `*/15`, and names like `mon` or `jan`). Each run's input is `message`. With `session`, every run carries on one conversation, so it remembers the last; without it, each run starts fresh.

```toml
# flows/nightly.toml
[node.tick]
type = "schedule.cron"
cron = "0 7 * * mon-fri"
timezone = "Europe/Berlin"
message = "Summarize yesterday's commits and open issues."
next = ["report"]

[node.report]
agent = "reporter"
next = ["post"]
```

`modulus run nightly` serves the flow until you stop it, and a flow with only schedules needs no port. Modulus looks at its schedules about every 30 seconds. When a schedule last fired is kept in the project's state (`.modulus/schedules/`), so a restart doesn't run it again early, and when several processes serve the same project, only one of them starts each run. Cron times are read in `timezone` (the machine's by default). A time missed while Modulus wasn't running is skipped, unless `catch_up = true`, which runs it once when Modulus is back (for times up to a week old). `at_start = true` also runs it when the flow starts.

### Requests

A request body becomes the run's input like this: a plain-text body is used as it is, a JSON body with one string field becomes that string, and any other JSON body is passed on as JSON. A `session_id` field is taken out first and selects the conversation, for agents with conversation memory.

```bash
curl -X POST http://localhost:8080/research -H "Content-Type: application/json" \
     -d '{"question": "Why is the sky blue?", "session_id": "operator-1"}'
```

A `web.chat` path answers `POST` requests like an `api.request` too, and with `"stream": true` it answers with one JSON object per line as the flow runs (see [Running: the chat page](running.md#the-chat-page)).

### Concurrency

Requests in different conversations run at the same time, so two people chatting don't wait for each other: each node runs its own copy of its agent. Requests in one conversation take turns, so a follow-up sees the answer before it, and requests without a `session_id` take turns with each other. `one_at_a_time = true` under `[flow]` makes every request wait for the one before.

## Writing a trigger or reply node type

A project can define its own triggers and replies under `nodes/<type>/`, with `kind = "trigger"` or `kind = "reply"` in `node.toml`, and an installed pack can ship them (named `<pack>.<type>`). See [Packs](packs.md) for the node type format.

**A trigger** defines, in `node.py`, at least one of:

- `routes(config, ctx)`, returning `(method, path, handler)` tuples served at `/hooks/<node name><path>` on the node's `port`. Each handler receives an `HttpRequest` (`method`, `path`, `headers`, `query`, `body`, `json()`) and returns an `HttpResponse(status, body, headers)`, or a dict, string or bytes.
- `run(config, ctx)`, which takes over the terminal. A flow can have only one such trigger.
- `due(config, last, now)`, for a trigger that fires on its own: Modulus asks it about every 30 seconds, with the timestamps of when it last fired and of now, and starts a run with its `message` setting when it returns true (and `session` as the run's conversation, if set). `schedule.cron` is one.
- `poll(config, ctx)`, for a trigger that looks elsewhere for something new: Modulus asks it at intervals, and starts one run for each event it returns. See [Polling](#polling). Such a trigger defines none of the three above.

`ctx.start_run(text, reply_to=..., session_id=..., max_cost=...)` starts a run in the background and returns its id at once. With a `run_id` of your own, it does nothing when there's a run with that id already. `reply_to` is any small JSON value saying where the run came from (a channel, a thread); it's saved with the run, so a resumed run keeps it, and nodes see it as `ctx.reply_to` and in templates as `{reply_to.<key>}`. `ctx.runs()` lists recent runs (`id`, `status`, `step`, `reply_to`, `cost`, `wait` and more), `ctx.stop(run_id)` stops one, and `ctx.resume_waiting(wait_key, answer)` answers a run waiting on a question (below).

The trigger also holds the conversation with whoever started a run. These are optional:

| Function | Called when |
| --- | --- |
| `ask(reply_to, question, choices, wait_key, config, ctx)` | A tool asks the person something (`ask_user`). |
| `progress(reply_to, event, config, ctx)` | The run makes progress: a node starts or finishes, a tool is called. |
| `failed(reply_to, error, config, ctx)` | The run fails. |
| `notify(reply_to, text, config, ctx)` | Modulus has a notice for the person, such as a monthly budget warning or a run paused on the budget. Without `notify`, the notice is printed as `[modulus] warning: ...`. |

**A reply** defines `send(reply_to, message, config, ctx)`. `reply_to` is what the run's trigger set (`None` for runs of the bundled chats). `ctx.answer(text)` answers the person waiting on the run's connection (the terminal chat, the chat page, an API request), and does nothing for a run nobody waits on. `ctx.node` is the node's name, as `flow/node`. Both kinds may define `check(config)`, returning a list of problems for `modulus verify`, and like any node type `check_flow(config, flow, project)`, which also sees [the flow around the node](packs.md#writing-a-pack).

```toml
# nodes/inbox/node.toml
[node]
name = "inbox"
kind = "trigger"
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

def failed(reply_to, error, config, ctx):
    ctx.log(f"run for {reply_to['channel']} failed: {error}")
```

```toml
# nodes/outbox/node.toml
[node]
name = "outbox"
kind = "reply"
```

```python
# nodes/outbox/node.py
def send(reply_to, message, config, ctx):
    ctx.log(f"-> {reply_to['channel']}: {message}")
```

```toml
# flows/events.toml
[node.inbox]
type = "inbox"
port = 8080              # POST http://localhost:8080/hooks/inbox/events
next = ["worker"]

[node.worker]
flow = "worker"          # flows/worker.toml, a flow without triggers
next = ["reply"]

[node.reply]
type = "outbox"
```

### Polling

A trigger that defines `poll(config, ctx)` needs no port and no public address. It returns a list of `PollEvent(key, message, reply_to=None, max_cost=None)`. The first time a key is seen, a run starts with `message` as its input, and the same key never starts another. `reply_to` is `{"key": key}` when it isn't given.

```python
# nodes/tickets/node.py
import json
import urllib.error
import urllib.request

from modulus.core.nodes import PollEvent

def poll(config, ctx):
    try:
        with urllib.request.urlopen(config["url"], timeout=20) as response:
            tickets = json.load(response)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            ctx.next_poll(float(e.headers.get("Retry-After", 60)))
        raise
    return [PollEvent(key=f"{t['id']}/opened", message=t["title"], reply_to={"ticket": t["id"]}) for t in tickets]
```

Return everything that is there now, not only what's new, and make each key from the thing itself (an id, a version), not from when you looked. Give network calls a timeout: a trigger is asked again only once its last `poll()` has returned.

`ctx.claims()` in `poll()` returns a copy of what is saved for each key returned before, to tell what is new or to count runs for a cap: `run` and `claimed` (a run's id, and the timestamp its key was claimed) for a key that started one, `skipped` (why) for one that was skipped. A run counts from its claim, also when a crash held it up. Outside `poll()` it's empty.

Every polled trigger takes these settings, whether or not its `node.toml` lists them. List one there to give it a default of its own.

| Setting | |
| --- | --- |
| `every` | How often it's asked, like `"5m"` (`s`, `m`, `h`, `d` or `w`; one minute at least). `"2m"` by default, exact to about 30 seconds. |
| `at_start` | `true` starts runs for what the very first look finds. By default that look only remembers what is there. |
| `max_minutes` | Stops a run that has been working longer than this, at its next step or model token. It can be resumed by hand (`modulus resume <flow>`), and then has the full time again. |

- **Once only.** What was seen is kept in the project's state (`.modulus/polls/`). A key is claimed there before its run starts, so a restart or a second process on the same machine doesn't start it twice, and only one process asks at a time. When Modulus dies between the claim and the run, the run is started at the first look 10 minutes or more after the claim, also when `poll()` no longer returns the event. A run that had already started and was cut off isn't started again: resume it with `modulus resume <flow>`.
- **Skipping.** `PollEvent(key, message, skip="over today's limit")` never starts a run, also when a later look returns the key without `skip`: the key is saved with the reason (`skipped`), and without the message or `reply_to`.
- **Forgetting.** A key is remembered for as long as `poll()` returns it, and for 30 days after it last did. An event that comes back later than that starts a run again.
- **Errors.** When `poll()` raises, Modulus says so once, without secrets, and asks again after `every`. Call `ctx.next_poll(seconds)` before returning or raising to be asked later than that, after a rate limit for example (a day at most).
- **Questions.** Nobody is there to answer. Without an `ask()` in the trigger, a question or an approval is refused at once: an agent sees a tool error and goes on, and a node that asks fails. The run's record lists what was refused under `refused` (`question`, `step`, `when`).

### Asking and waiting

A tool can call `ask_user(question, choices)` (from `modulus.core.resources.human`) during a run a trigger started, without holding a thread while it waits for the answer:

- When `ask_user` is called and no live asker such as the terminal chat is there, Modulus makes a random `wait_key`, calls the trigger's `ask(...)`, records the wait on the run, saves the agent's pending tool call, and stops the run with status `"waiting"`.
- When the person answers, even after a restart, the trigger calls `ctx.resume_waiting(wait_key, answer)` from one of its routes. That claims the waiting run, clears the wait, and resumes the run in the background with `answer` as the result of the pending `ask_user` call. Unknown or already answered keys raise `KeyError`.
- Waiting runs appear in `ctx.runs()` with status `"waiting"`, and `ctx.stop(run_id)` cancels one. Without a trigger that defines `ask()`, `ask_user` raises `NoOneToAsk`, which the agent sees as a tool error.

The [Discord pack](../nodes/discord/README.md) is a complete example: a trigger that serves Discord's interactions endpoint and holds the conversation in a thread per run, and a reply that posts the answer there. The [GitHub pack](../nodes/github/README.md) is one for polling: a trigger that asks GitHub about pull requests, with caps and rules that `modulus verify` checks, and a reply that comments once for each event.

## Documents

To process a document, read it in the flow: a `read_file` node (see [Flows: node types](flows.md#node-types)) after a trigger, or straight from the command line with `modulus run <flow> -p "..."` and the text piped in. For other ways of working with documents, see [Agents: working with documents](agents.md#working-with-documents).
