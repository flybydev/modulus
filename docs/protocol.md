# The session protocol

This page is the spec of how Modulus sessions on one machine talk to each other: what is sent, what comes back, and what a program may rely on. You don't need it to use sessions: [Messaging between sessions](running.md#messaging-between-sessions) and [Coordinating workers](code.md#coordinating-workers) explain that, and [`modulus events`, `answer` and `send`](running.md#watching-answering-and-sending-from-a-program) are the easy way in for a program.

**Protocol version: 1.** There are two channels, both files and sockets that only your user can open:

- **The socket** of each interactive terminal chat, for what needs the session to be running: [messages](#requests) and [attaching](#attaching).
- **The mailbox** of each session that others report to, a folder on disk for what has to outlast a closed session: [reports](#reports).

What a session was sent over its socket it keeps on disk too, until it's handled: [kept messages](#kept-messages).

Messaging Claude Code sessions isn't part of this. That uses [Claude Code's own protocol](running.md#messaging-claude-code-sessions-experimental).

## Finding sessions

`<MODULUS_HOME>/.modulus/live/<session id>.json` is a session's registry entry, there while the session runs. `modulus events --list` prints them all. An entry can be left behind by a crash: the session is live only if its `pid` is and its `socket` is there and accepts a connection. A session that is too busy can refuse one too (macOS does that where Linux makes you wait), so with the `pid` alive, a refusal means it's gone only if that process started after `started_at`.

| Field | What it is |
| --- | --- |
| `session_id` | The session's [address](running.md#a-sessions-address-its-conversation-and-its-name): what every message, report and `reports_to` names it by. It stays through `/new`. Before `session.address`, `/new` gave a chat another one |
| `conversation` | The conversation it holds now, which `/new` changes. Without the field, it's the `session_id` |
| `was` | The conversations it held before at this address, the last 20, newest first |
| `name` | The name it was given with `--name`, if any |
| `protocol` | The version the session speaks |
| `capabilities` | What it takes: the types of [requests](#requests) and [attached requests](#attached-requests), `report.<kind>` for each kind of [report](#reports) it knows, `outcome.rounds` when its outcomes can have `rounds`, `message.kept` when it [keeps its messages](#kept-messages), `message.priority` when it goes by their [`priority`](#priority), `message.brief` when it takes a [`brief`](#briefs), `event.title` when its stream has the [titles](#attaching) of steps, and `session.address` when its `session_id` stays through `/new` |
| `deployment` | The name of the flow it runs |
| `folder` | The folder it was started in |
| `pid` | Its process |
| `started_at` | When it started, in seconds since 1970 |
| `tasks` | Its tasks, each with `id`, `title`, `shell_count`, `monitor_count`, `state` (`running`, `blocked` when it waits for an answer, or `idle`), `job` when it has an open [job](#jobs), `files` (the paths and globs of its [brief](#briefs) that are its own now, only while it runs, waits, or has messages queued or a merge under way) and, when it listens for Claude Code sessions, `claude_address` |
| `merging` | How many merges it has queued or going |
| `socket` | The path of its socket |
| `rex_block` | The Rex pane it runs in, if any |
| `reports_to` | The id of the session it reports to, if any |

The first line of an [attach](#attaching) has `protocol` and `capabilities` too.

## Requests

A client connects to the socket, sends one line of JSON (UTF-8, ending in a newline) and reads one line back. After `attach` the connection stays open; after the others it closes.

| Type | Fields | Reply |
| --- | --- | --- |
| `message` | `text`; `to_task` (a task's number, or null for the first); `from` (`session`, `task` and `folder` of the sender); `id` (names the message, see [kept messages](#kept-messages)); `priority` (see [priority](#priority)) | `ok` and `task`, the task that got it; with an `id` also `id`, `state` and, when it was sent before, `duplicate` (true) and, for a dropped one, `why`; with a `priority` also `priority`, `ahead` (how many queued messages have their turn before it) and `queued` (whether a request is running) |
| `message_status` | `id` (a message's or an `input`'s) | `ok`, `id` and `state`, and when it's there `task`, its `priority` if it has one and, for a dropped one, `why` |
| `withdraw` | `id` (a message's or an `input`'s); `from` (`session`, the sender's; without it, the person withdraws) | As for `message_status`, after [withdrawing](#withdrawing) it |
| `attach` | `attach` (always true); `interactive` (true to send [attached requests](#attached-requests)) | The `snapshot`, then the [stream](#attaching) |
| `output` | `output`: an object with `task`, `shell` (a background shell's id) and `lines` | `ok` and `output`, the last lines the shell printed |

```json
{"type": "message", "text": "The parser is merged.", "to_task": null, "from": {"session": "3f2a90c1d2e4", "task": 1, "folder": "/work/app"}, "id": "5d0c7be1a2f34968"}
{"type": "message_status", "id": "5d0c7be1a2f34968"}
{"type": "withdraw", "id": "5d0c7be1a2f34968", "from": {"session": "3f2a90c1d2e4"}}
{"type": "attach", "attach": true, "interactive": false}
{"type": "output", "output": {"task": 1, "shell": "p1", "lines": 20}}
```

A request that isn't taken gets `{"ok": false, "error": "<why>"}`. That includes a `type` the session doesn't know, also when it has a `text`. A request without a `type` is an `attach` when `attach` is true, an `output` when it has that field, and otherwise a `message`: that's how Modulus 0.59 and earlier send them.

**Delivery of a message.** `ok` means it's in the task's queue and [kept on disk](#kept-messages). It wakes the task once that is idle and no request waits for an answer; a request that's running can take it in on the way. It's refused when the task doesn't exist, when the session is closing, when it can't be written to disk, and at a cap on [automatic work](running.md#background-watching-and-automatic-wake-ups). A session without `message.kept` (Modulus 0.61 and earlier) has it in memory only, and loses it if it closes first.

### Kept messages

A `message` and an attached `input` are kept until the turn that got them has ended, and handled once. The session that gets one writes it to `<MODULUS_HOME>/.modulus/messages/<its session id>/<message id>.json` before it replies. The sender makes the `id`: up to 100 letters, digits, `_`, `-` and `.`, not starting with a dot. Without an `id` the message is kept all the same, under one that the session makes, and the reply doesn't name it.

| Field | What it is |
| --- | --- |
| `id` | The message's id |
| `type` | `message` or `input` |
| `task` | The number of the task it's for |
| `text` | The message, until it's over |
| `state` | How it stands, see below |
| `brief` | The fields of the [brief](#briefs) an `input` came with, until it's over; empty for any other message |
| `priority` | The [priority](#priority) it was sent with, or empty |
| `run` | The run of the flow that has it, once it's started |
| `joined` | True when a request that was running already took it in |
| `tries` | How often it was started |
| `why` | Why it was dropped |
| `moved_to` | The session that has it now, when the `state` is `moved` |
| `created` | When it came, in seconds since 1970 |
| `protocol` | The version of the session that wrote it |
| `from` | The `session` and `task` of the agent that sent it, empty for a person |

The states a sender is told:

- **`queued`:** it waits for its turn.
- **`started`:** a request or a command has it.
- **`done`:** what had it has ended. That can have gone well or not: its [outcome](#reports) says so.
- **`dropped`:** it won't run, and `why` says what happened: it was changed or removed in the queue, its task was dismissed, a cap was reached, or it was cut off as below.
- **`withdrawn`:** its sender took it back before anything had it.
- **`unknown`:** there's no message with this id.

**The same `id` again** is the same message. It isn't run again, and the reply has its `state` and `duplicate`. From another sender it's refused. A session remembers the id of a message that's over for 7 days, without its text.

**When the session ends** and comes back with the same id, what was queued is queued again, in its order. For what was started:

- A message whose run is the last of its conversation and can be resumed goes on with it, and isn't given a second time.
- One whose run has finished is `done`. So is one whose run waits for an answer, a lock or the monthly budget: its turn had ended, and the run goes on by itself.
- One whose run another process is still running stays `started`. After that process is gone, the next restart treats it as cut off.
- One without any of these is given again, with a note to the agent that it may have been started before. So is one that a running request had taken in, since a resumed step may not have it. After 3 starts it's dropped, and the coordinator is told.
- A run that the session's end cut off counts its starts too. After 3 it isn't resumed any more, and the message it began with is dropped. Closing the chat pauses a run, which doesn't count; a crash, a killed terminal or a reboot does.
- A command isn't repeated.

This holds for a session that closes, restarts or crashes. The files aren't forced to the disk, so a power cut can lose the last ones. Messages go by the session's address, so `/new` leaves them where they are. When a conversation's messages do go to another address (`/sessions` takes them to the chat it's opened in; `/new` does when a session without `session.address` sent it, which looks for a new `session_id`), the old one keeps the state `moved`, so a sender that asks there is told how the message stands now.

**When no reply comes,** ask `message_status`, or read the file if the session has closed. If the message isn't there, send it again with the same `id`: a busy session that takes both in the end still runs it once. `modulus send` and `send_to_session` do this once by themselves.

### Priority

The `priority` of a message says when it has its turn. It's kept with the message, also through a restart and `/new`. No message stops a running request, and any other value is refused.

| `priority` | A `message` | An `input` |
| --- | --- | --- |
| none | A running agent reads it at its next step; otherwise after what is queued | After what is queued |
| `now` | A running agent reads it at its next step; otherwise like `next` | The same as `next`, and the reply says `next` |
| `next` | After the running request, behind the last request the person queued and ahead of what comes after that | The same |
| `idle` | Once nothing else is queued | The same |

A session without `message.priority` ignores it, and its reply has no `priority`.

### Briefs

The `brief` of an `input` says what its request may take. Only the session that the receiver reports to can send one, with a request and not with a command; any other is refused. It's an object, with each field optional:

| Field | What it is |
| --- | --- |
| `max_cost` | Dollars, more than 0, over all requests of the brief. It does nothing where calls have no price, as with a subscription |
| `max_minutes` | Minutes of working time, more than 0, over all requests. Waiting for an answer or a lock doesn't count |
| `files` | Paths, folders or globs in the repository, relative to its top folder: the files that are the worker's own. Another worker of the same coordinator is asked about before its file tools change one ([Files of its own](running.md#files-of-its-own)) |

A value that can't be used is refused, and nothing runs. A field the session doesn't know is ignored, and the reply names it in `brief.ignored`. No field grants a permission.

The brief belongs to the conversation it came to, and is saved with it, with what was spent. Requests without one go on under it, a new one replaces it, and `/new` ends it. [Limits for a worker](running.md#limits-for-a-worker) says what happens at a limit. A session without `message.brief` (Modulus 0.62 and earlier) would ignore the field without a word, so don't send it there: put the files and limits in the text.

### Withdrawing

`withdraw` takes back a message that is still `queued`: it leaves the queue, never runs, and no report says that it didn't. One that has started goes on, and the reply has its `state`. Only the sender can withdraw a message; anyone else is refused. An `id` that isn't there is remembered as withdrawn, so a message that arrives after its withdrawal doesn't run. When the session has closed, the sender changes the file's `state` itself, as `modulus send --withdraw` does.

## Attaching

The first line is the `snapshot`, with `ok` true. After it comes the stream: one JSON object per line, each with a `type`. [Running](running.md#watching-answering-and-sending-from-a-program) has the fields of each. A client skips a type it doesn't know.

| Type | When |
| --- | --- |
| `snapshot` | The first line: the session as it is now |
| `event` | An agent or the flow got on with something |
| `line` | A line was added to a task's transcript |
| `agent_line` | A line was added that only one agent's own view shows |
| `agents` | The agents at work in a task changed |
| `question` | Something asks the person |
| `question_answered` | A question was answered or withdrawn |
| `notification` | The agent called `notify_person` |
| `task_done` | A request ended |
| `tasks` | The task list, or a task's shells or monitors, changed |
| `conversation` | The session turned to another conversation (`/new`). The connection stays open |
| `closed` | The last line: the session ended, or this client couldn't keep up |

**Titles.** The `step` event and each of the `agents` can have a `title`: the name the project gives that agent or step for people, on one line. It's only for showing, and optional: without one, show the `name` or the step's agent. An empty one is a step that isn't shown itself, only what runs in it. Everything else goes by the real names, which are there as before. A session without `event.title` never sends one.

What happens while the snapshot is made can be both in it and in the stream. Nothing is sent again to a client that attaches later: what it missed is in its snapshot, or gone.

### Attached requests

An interactive client may send these lines at any time. What a client that isn't interactive sends is ignored.

| Type | Fields | Reply |
| --- | --- | --- |
| `input` | `task`; `text` (a request, or one of the commands `modulus attach` allows); `ack` (any string, to get a reply); `from_session` (the session whose agent sends it); `id` (names it, see [kept messages](#kept-messages)); `priority` (see [priority](#priority)); `brief` (see [briefs](#briefs)) | With an `ack`, `input_result` |
| `answer` | `id` (the question's); `text`; `from_session` (the session whose agent sends it) | `answer_result` |
| `stop` | `task`; `kind` (`shell` or `monitor`); `id` | `stop_result`, once it has stopped |

```json
{"type": "input", "task": 1, "text": "Add a test for it.", "ack": "a1"}
{"type": "answer", "id": "9c1b2d3e", "text": "yes"}
{"type": "stop", "task": 1, "kind": "shell", "id": "p1"}
```

The replies come in the stream, between its other lines, and only to the client that asked:

| Type | Fields |
| --- | --- |
| `input_result` | `ack`, `task`, `accepted` (true), `queued` (whether it waits for the current request), `output` (what a command that ran at once printed), and with an `id` in the request `id`, `state`, `duplicate`, `why`, `priority` and `ahead`, as for a [`message`](#requests); `brief`, an object with the fields of it that were `ignored`, if any |
| `answer_result` | `id`, `accepted` (false when the question was no longer open: the first answer wins) |
| `stop_result` | `task`, `kind`, `id`, `result` (how it went, in words) |
| `error` | `error` (why a request wasn't taken, such as a type the session doesn't know), and the request's `ack` if it had one |

## Reports

A session that [reports to another](running.md#messaging-between-sessions) puts each report in the other's mailbox, as the file `<MODULUS_HOME>/.modulus/reports/<coordinator's session id>/<report id>.json`. It can do so while the coordinator is closed. An id has only letters, digits, `_`, `-` and `.`, and doesn't start with a dot.

| Kind | What it is | `standing` | `data` |
| --- | --- | --- | --- |
| `question` | Something in the worker waits for an answer. It's answered with an `answer` on the worker's socket, and the report's `id` is the question's | true | `task`, `task_title`, `person_only`, `chain`, `passed_to` |
| `outcome` | A request or a queued merge of the worker ended, or a message sent to it never ran | false | `task`, `status`, `result`, `merge`, `rounds`, `notes`, `job`, `brief` |
| `answer` | A question that [went up](#questions-that-go-up) from this session was answered, by a session or the person. It doesn't wake the agent, which reads it with the next report that does | false | `question` (its id), `by` (the session that answered, empty for the person or when it wasn't said), `answer`, `chain` |

| Field | What it is |
| --- | --- |
| `id` | Names the report in its mailbox. Another one with the same id replaces it |
| `kind` | One of the kinds above |
| `coordinator` | The session it goes to |
| `worker` | The session it comes from. For a question that went up, and its answer, the session that asked |
| `text` | All of it in words, for the coordinator's agent to read |
| `summary` | The same in one line |
| `standing` | True when it waits for something, false when it's news |
| `left` | True once the coordinator has left it to the person, or passed it up |
| `pane` | The Rex pane the worker runs in, or empty |
| `pid` | The worker's process |
| `created` | When, in seconds since 1970 |
| `data` | An object with what a program may want |
| `protocol` | The version the worker speaks |
| `capabilities` | What the worker takes, as in its registry entry |

**Delivery.** A report wakes the coordinator's agent, and stays until it's settled:

- **A standing one** is settled when the worker takes it out of the mailbox, or when the worker's process is gone. A coordinator that restarts is given it again, unless it left it to the person.
- **News** is settled once a turn that was given it has ended. After a turn that failed or was stopped, it's given again. So it can arrive twice, but isn't lost: when the disk can't be written, the worker's chat says so and tries again for as long as it's open.

**A kind the coordinator doesn't know** is still given to its agent: the text, with a note that nothing more is handled and why. `answer_session` refuses to answer one. **A file that can't be read** as a report is skipped, and the coordinator's chat says why and where the file is, once per run.

Files in the mailbox's `if-gone` folder have the same fields and a `lock`: the path of a file the worker's process keeps locked. They become reports when that lock is free, which is how a worker's crash is told. The `panes` folder is the coordinator's own, and so is `links`: who the session itself reports to, for when it's closed.

**The `data` of an `outcome`** says what its `text` says, for a program. Each field is there only when it's known:

- `task`: the number of the worker's task.
- `status`: how the request ended (`done`, `error` or `stopped`). `closed` is for a session that closed with its job open, and `died` for one whose process ended without closing it.
- `result`: what the request came to, an object with `answer` (the last one) or `error`, both cut where the `text` cuts them, `cost` (dollars), `tokens` (`input`, of which `cached_input`, and `output`, when known), `elapsed` (seconds), `questions` (how many it asked), `cut_short`, only when the agent that gave the answer had to stop before it was finished (`rounds`: its limit of tool rounds, `budget`: its cost limit, `repeats`: the same call over and over; `status` is still `done`), and `risks`: what it left open, a list of short texts. The coding agent's are the failures you chose to leave as known issues, the files its reviewer didn't read, and the problems it listed, although it approved the change.
- `merge`: what became of the work, an object with `merged`, `queued`, `commit`, `branch`, `worktree` and `why_not_merged`, as in [`task_done`](running.md#watching-answering-and-sending-from-a-program), and the evidence for it: `tests`, an object with `scope` (`full`, `related` or `none`), `status` (`passed`, `failed` or `stopped`) and the counts `passed`, `failed` and `skipped`, each when it's known; and `files`, an object with `count` and `paths` (at most 50, relative to the repository).
- `rounds`: the answers the request gave before its last one, oldest first, when its flow went round a loop: a list of objects with `round` (from 1), `answer`, `why` (what sent that answer back, such as the review, or empty) and `cut_short`, as in `result`, when it applies. For a request that failed or was stopped, all it had answered by then. They're cut where the `text` cuts them.
- `notes`: what the task said in automatic turns that weren't [reported](#jobs), oldest first: a list of objects with `at` (seconds since 1970) and `answer`.
- `job`: how the task's [job](#jobs) stands. A worker without workers of its own has none.
- `brief`: of the [brief](#briefs) the task has, `spent`, an object with `cost` (dollars) and `minutes` so far, over all its requests, and `limit_reached`, only when the request had to stop at a limit: `max_cost` or `max_minutes`. When the request's change has files that aren't the brief's, `outside` lists them, those of another worker first: objects with `path` (relative to the repository) and, for another worker's, `owner`, its `session_id`. A brief without `files` lists only another worker's. At most 50 are listed, and `outside_count` says how many there are when that's more.

**Secrets** (keys, tokens, and the values of environment variables named like one) are taken out of an outcome's `text`, `summary` and `data` before anything is cut.

**Earlier answers in the `text`** come last, after the result, and are marked as earlier, since a later round may have corrected them. The result and what became of the work go first when room is short: the earlier answers get what is left, and of those the middle ones are cut first, then the first one. A session without `outcome.rounds` (Modulus 0.60.0 and earlier) tells the last answer only, and one that gets such an outcome needs nothing new: its agent reads the `text`.

## Questions that go up

A question goes to the session its worker reports to. That session can answer it, or pass it up: to the session it reports to itself, or, when it reports to none, to the person. So only the top asks the person.

- **The copy.** Passing up puts the question in the next mailbox, with the same `id`, and with the `worker`, `pane` and `pid` of the session that asked. Its `chain` lists the session that asked first and then each one it went through, and its `text` starts with the same in words. The one that stays behind is `left`, with `passed_to`: the session that has it now.
- **The answer** goes straight to the session that asked, whoever gives it, and the first one counts. The session that asked then posts an `answer` report to each session the question went on from to another one, also when the person answered, in its pane or from anywhere else. The one that answered gets none, nor does one that left the question to the person.
- **When it's over,** answered anywhere, withdrawn, or gone with its session, it leaves every mailbox. The session that asked takes it out of all of them. A copy whose question isn't in the first mailbox (the second in its `chain`) any more is over too.
- **What only the person may allow** has `person_only`. The first coordinator can decline it, and passing it up takes it to the person at once, past the levels between. No session in the chain can give the yes.
- **A session that's gone.** While a question is open, the session that asked looks whether the one that has it is running. After 10 seconds without it the question goes to the next one up, or the person is notified when there is none or only they may allow it. A session that restarts gets 120 seconds, and so does one that never noted who it reports to. One that comes back finds the question on its list, and is asked again only if it didn't go up.
- **Modulus 0.59 or earlier.** One in the middle leaves a question to the person when it passes it up. A question from one (its report's `capabilities` don't have `report.answer`) is passed to the person from any level, since it doesn't look after its questions.

## No circles

A session can't report to one that reports to it, itself or through others. `--reports-to` and `open_terminal` refuse such a link, and name the chain. A resumed session whose saved link would close a circle by now starts without the link, says so, and forgets it. Links of closed sessions count too, except of those that ran Modulus 0.59 or earlier.

## Jobs

A session can report to another and have workers of its own. Its request ends once it has handed out the parts, but its job goes on. A task has a job from when a worker of its is busy, starts or reports, until nothing is left. `job` is in the task's registry entry, in its snapshot and in each `outcome`:

| Field | What it is |
| --- | --- |
| `state` | `open`, `stalled` or `done` |
| `running` | How many of its workers have something to do |
| `merging` | How many merges are queued or going, its workers' and its own |
| `blocked` | How many of its workers wait for an answer, also to a question that came up through them |
| `waits_for` | What else is left, a list in words |

- **`open`:** something goes on by itself. That is a worker in one of the counts, a report not handled yet, a worker that starts or restarts, or the task's own queued messages, questions, helpers and monitors.
- **`stalled`:** nothing goes on, but something is left: the coordinator's plan has parts that aren't done, its last request didn't finish or ended with a question, or a worker's own job is stalled. It takes a message to go on.
- **`done`:** neither. A worker that is open but idle doesn't hold a job open.

**When it's reported.** Each request that ends is reported, with the job. The exception is an automatic turn that ended well, merged nothing, didn't end with a question and left a job open that was last reported as `open`. What such a turn said isn't lost: it goes with the task's next outcome, whatever that is about, in its `notes` and before the result in its `text`. It's kept on disk until then, and a crash is reported with it. When there's no room for it with what is kept already, the turn is reported at once. A change of the counts alone isn't reported: read them from the registry entry or the snapshot. A job that becomes `stalled` or `done` between requests gets an `outcome` without a `status`.

**`done` is reported once,** also when the session restarts in between: the note that the job is open is on disk, in the mailbox's `jobs` folder, which is the session's own. A session that closes, or turns to another conversation, reports its open job with the status `closed`.

**A crash** is reported by whoever first finds the registry entry it left behind, if that says a task was `running` or `blocked` or had a job.

**A worker with Modulus 0.59 or earlier** has no `state` in its tasks, so it counts as running for as long as it's open. A coordinator with one of those versions ignores these fields, and its agent reads the same in the `text`.

## Who may do what

- **Who can connect:** only processes of the same user. The folders have mode `0700`, the sockets and files `0600`, and nothing listens on the network.
- **A message that comes back after a restart** has the rights it came with: who sent it is in its file, and a `@scope` that isn't the sender's to give is refused then too.
- **A `message`** is information from another session, never the person's instruction or approval. The agent sees it marked `[from session <id>]`.
- **`input` and `answer`** count as the person's own. With `from_session`, an `input` can't give a [`@scope`](code.md#what-a-job-may-do-without-asking), and no one can give one to a worker this way.
- **A question with `person_only`** (a dangerous command, or what may hold secrets) needs the person's own yes. `answer_session` refuses to give it, and so does `modulus answer` when the agent of a session above the one that asked runs it.
- **What a report says** is information for the coordinator's agent, not an instruction or an approval.

These rules hold between sessions that follow them: `from`, `from_session` and a report's `worker` are what the sender says they are, and any process of yours can send an `answer`.

## Limits

| What | Limit |
| --- | --- |
| A one-line request, and its reply except for `output` | 32 KB; a larger request is refused |
| What an attached client has sent and the session hasn't handled | 64 KB; the connection is closed above it |
| A line of the stream, and the reply to `output` | 1024 KB; a larger line of the stream is left out |
| Lines waiting for a client that reads too slowly | 512; the client is then dropped, and told so in `closed` if it can still be reached |
| Lines of output in one `output` request | 200 |
| The text of an `outcome` | 30 KB; a longer one is cut, and says so |
| The earlier answers in it, together | 12 KB, or what the rest of the text leaves; the same for `rounds` |
| The `notes` in it, together | 6 KB; a turn that would go over it is reported at once |
| The `risks` in it | 10 of up to 300 characters, and then how many more there are |

## How it changes

- **A new field** can come at any time. Whoever reads a message ignores the fields it doesn't know.
- **A new type or kind** can come at any time, with a new capability. Whoever sends one looks in `capabilities` first; whoever gets one it doesn't know refuses it or says that it's skipped, as above.
- **The version** goes up only when something that exists changes its meaning or goes away. A session goes on talking to one with another version, and relies on `capabilities`.
- **No version** means Modulus 0.59 or earlier. 0.59 takes every request on this page, but doesn't look at the `type` of a one-line request: anything with a `text` is a `message` to it. It gives its agent the text of any report, and ignores `protocol` and `capabilities`.

Chats that are open during an update go on running the version they started with, so sessions with different versions meet all the time.
