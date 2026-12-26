# Pack: discord

Discord as a place to send work to a Modulus application and talk with it while it runs, without a
long-lived connection. Everything arrives over Discord's HTTP Interactions endpoint, and everything
goes out through Discord's REST API, so a scale-to-zero service can use it.

## How Discord is used

- **Slash commands** start runs: `/bug <description>`, `/feature <description>`. The commands and
  what each one turns into are configured per application, not fixed by the pack.
- **A message command** ("Send to Modulus", from a message's Apps menu) starts a run from a message
  someone already wrote, since a bot without a gateway connection doesn't see ordinary messages.
- **Each run gets a thread**, created from the command's reply. Progress, questions and the final
  report go there.
- **Questions** are messages in the thread with buttons: one per choice, plus "Answer", which opens
  a modal with a text field. Answering resumes the waiting run.
- **Status commands**: `/status` lists the application's active and waiting runs, and
  `/cancel run:<id>` stops one. These are on by default and can be turned off.

## Creating the Discord application

1. Open the Discord Developer Portal (<https://discord.com/developers/applications>) and click
   **New Application**. Give it a name and save.
2. On the **General Information** page, copy:
   - **Application ID** -> `DISCORD_APPLICATION_ID`
   - **Public Key** -> `DISCORD_PUBLIC_KEY`
3. On the **Bot** page, click **Reset Token** (or **Add Bot** if needed) and copy the token:
   - **Bot Token** -> `DISCORD_BOT_TOKEN`
4. Export the environment variables where your Modulus flow runs (never put the bot token in
   flow TOML files):

```bash
export DISCORD_APPLICATION_ID="..."
export DISCORD_PUBLIC_KEY="..."
export DISCORD_BOT_TOKEN="..."
# Optional: override the Discord REST API base URL (defaults to https://discord.com/api/v10)
# export DISCORD_API_URL="https://discord.com/api/v10"
```

5. Install the pack into your project (pointing `MODULUS_REGISTRY` at the repository's `nodes/`
   folder if installing locally):

```bash
MODULUS_REGISTRY=/path/to/modulus/nodes modulus install discord
```

6. Run the pack's setup hook to register your configured slash commands and print the
   Interactions Endpoint URL path and bot invite link:

```bash
modulus pack setup discord
```

7. Open the printed invite URL to add the bot to your server with the required scopes (`bot`,
   `applications.commands`) and permissions (Send Messages, Create Public Threads, Send Messages in
   Threads, Read Message History).
8. Run the flow (`modulus run <flow>`) behind a public HTTPS URL that reaches the trigger's `port`, then paste
   `https://<your-host>/hooks/<node>/interactions` into **General Information -> Interactions
   Endpoint URL** in the Discord Developer Portal. Discord immediately sends a signed `PING` to
   verify the endpoint.

## Node types

Since 0.2.0 (Modulus 0.23) the nodes sit in flows: the interactions trigger has a `port` and holds
the conversation with the person (progress, questions, failures), and the thread reply posts answers.

### `discord.interactions` (trigger)

Serves `POST /hooks/<node name>/interactions`, the URL pasted into the Discord application's
Interactions Endpoint URL.

For every request it:
1. Verifies the Ed25519 signature (`X-Signature-Ed25519`, `X-Signature-Timestamp`) with
   `DISCORD_PUBLIC_KEY`, and answers 401 if it doesn't match. Discord tests this when the URL is
   saved.
2. Answers `PING` with `{"type": 1}`.
3. For a configured command (or the configured message command):
   - turns away commands from channels not in `channels` with an ephemeral message and no run
   - answers Discord at once with an ephemeral deferred reply (type 5, flags 64) so only the person
     sees "thinking", well within Discord's 3-second limit
   - on a background thread, posts the request in the channel with the bot token, starts a thread
     from that message (a thread made from a message shares the message's ID), and retries
     transient timeouts, 429s, and 5xx responses
   - starts the run with `ctx.start_run(text, reply_to)`, where `reply_to` carries the thread
   - edits the deferred reply via the interaction webhook with a link to the thread (or, if
     posting or creating the thread failed, a short explanation so the person can send it again)
   Creating the thread here, rather than later, means the thread is known from the start: a run
   resumed days later doesn't depend on the interaction token, which expires after 15 minutes.
4. For `/status` and `/cancel run:<id>`, lists active and waiting runs or stops the requested run.
5. For a button or modal submission on a question, calls `ctx.resume_waiting(wait_key, answer)`
   (the wait key is in the component's `custom_id`) and answers with type 7, updating the question
   message to keep the question followed by the answer and who gave it (removing the buttons). An
   unknown or already answered question gets an
   ephemeral "already answered" message. The "Answer" button answers with a type 9 modal containing
   one paragraph text field.

Fields:

| Field | Kind | |
| --- | --- | --- |
| `commands` | dict | Command name to run text template, e.g. `bug = "Bug report from {user}: {description}"`. Each command takes one `description` option. |
| `message_command` | string | Name of the message command, e.g. `"Send to Modulus"`; empty to turn it off. Its template gets `{message}` and `{message_author}`. |
| `guild_id` | string | Register commands in one server (they appear at once) rather than globally. |
| `channels` | list | Channel IDs commands are accepted in; empty means any channel. |
| `status_commands` | bool | `/status` and `/cancel` (default true). |
| `port` | number | The port its server listens on (required). |
| `progress` | enum | Progress posted in the thread: `none`, `milestones` (default), or `all`. |
| `mention_on_question` | bool | Mention the person who sent the request when asking them something (default true). |

As the trigger, it holds the conversation with whoever started a run, in the run's thread:
- `progress`: with `progress = "milestones"`, posts a short line when each top-level flow step
  starts; `"none"` turns it off; `"all"` also posts each tool call: why the
  model made it, when it said so, and the tool's name.
- `ask`: posts the question, mentioning the user, with one button per choice plus "Answer", which
  opens a form for a written answer. The wait key and choice index go in the buttons' `custom_id`s
  (at most 100 characters).
- `failed`: posts what failed, mentioning the person who sent the request.
- `notify`: posts a notice (a budget stop, a warning) in the run's thread.

`reply_to` attached to each run: `application_id`, `guild_id`, `channel_id`, `thread_id`,
`user_id`, `user_name`, `thread_url`. No tokens: the bot token comes from the environment when a
message is sent, and never goes into run records.

### `discord.thread` (reply)

Posts what reaches it, reached by the flow's edges and routes like any node. For a run started by
`discord.interactions` (its `reply_to` names the thread), it posts in that thread, mentioning the
person who asked; for a run started another way, in its `channel`. Long messages are split at
Discord's 2000-character limit on paragraph boundaries.

Fields:

| Field | Kind | |
| --- | --- | --- |
| `mention_on_done` | bool | Mention the person who asked (default true). |
| `channel` | string | Channel or thread ID for runs not started from Discord. |

## Tools

For agents in runs that came from Discord (they fail with a clear message otherwise):
- `discord.post(text)`: post to the run's thread.
- `discord.read_thread(limit=20)`: read the thread's recent messages.

## In a flow

The trigger is where a flow starts, and the reply goes wherever the answer should be posted:

```toml
[node.feedback]
type = "discord.interactions"
port = 8790
commands = { bug = "Bug report from {user}: {description}", feature = "Feature request from {user}: {description}" }
message_command = "Send to Modulus"
guild_id = "@var:discord_guild"
progress = "milestones"
next = ["owner"]

[node.owner]
flow = "own_product"
next = ["updates"]

[node.updates]
type = "discord.thread"
```

`modulus run <flow>` serves the trigger on its port, at `/hooks/feedback/interactions`.
