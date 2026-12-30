# Command line

Every command works on the project in the current folder when it has a `modulus.toml`, and otherwise on your home project (`~/.modulus`, or `$MODULUS_HOME`). `modulus --project <folder> <command>` picks a project explicitly. `modulus <command> --help` shows a command's options.

## Building

| Command | |
| --- | --- |
| `modulus --version` | Print the installed version (and, for a checkout installed with `pip install -e`, its folder). |
| `modulus update` | Upgrade Modulus itself, the way it was installed (pip, with `--break-system-packages` for a system Python like Homebrew's; `uv tool`; `pipx`; or `git pull --ff-only` for a checkout installed with `pip install -e`), then bring the home project's files up to date with the new version: files you haven't changed are replaced, your edits are kept (with the new version's merged in, or, when they [collide](projects.md#when-an-update-meets-your-edits), saved beside yours as `<file>.new`), files the new version adds are added, and your `modulus.toml` keeps its values and gains the new settings it needs (a value that is still an old default [moves to the new one](projects.md#the-home-project), once). `--home-only` skips the upgrade; `--reset-home` replaces the home files with this version's, losing your edits to them. `--ollama <url>` sets the Ollama server Modulus Flow's local agents use. The home project itself is created the first time any command needs it, so there is no install step. |
| `modulus example <folder>` | Create a project in a folder, with a working example: a researcher, analyst and verifier in a loop (`flows/research.toml`), served over HTTP and a chat page on port 8080 (`flows/app.toml`). |
| `modulus new <name>` | Add an empty flow to the project (`--description` for its one-line summary), to build with `modulus config <name>`. |
| `modulus config [flow]` | Edit a flow, the flows it runs and their agents as node graphs in the browser. `--all` shows every file; `--port`, `--no-open`, `--host`, `--allow-host`. See [the editor](editor.md). |
| `modulus verify [flow]` | Check every agent, flow, node type, pack and skill, with one sentence per problem naming the file and the fix. With a flow, check only the files it uses. Files left in `deployments/` are mentioned, but don't fail a project that has flows to run. `--online` also checks that Ollama servers are reachable and their models pulled. |
| `modulus install [pack]` | Install a pack (`<name>` or `<name>@<version>`) from the configured registry into `packs/<name>/`, updating `[packs]` in `modulus.toml` and `modulus.lock`. With no pack name, restore every pack pinned in `modulus.lock`. See [Packs](packs.md). |
| `modulus remove <name>` | Remove an installed pack from `packs/<name>/`, `[packs]` in `modulus.toml`, and `modulus.lock`. |
| `modulus pack setup <name>` | Run an installed pack's setup hook (`packs/<name>/setup.py`'s `setup(project, log)`). |
| `modulus show` | List the project's agents and flows. |

## Running

| Command | |
| --- | --- |
| `modulus run [flow]` | Run a flow that has [triggers](triggers.md): serve its HTTP triggers on their ports, and chat in the terminal if it has a `terminal.chat`. Without a name, choose from the flows that have triggers. `--all` runs every flow that has triggers; `--no-open` doesn't open the chat page; `--no-pull` skips pulling Ollama models; `--profile <name>` applies `[profile.<name>]` from `modulus.toml`; `--approvals ask`, `auto` or `allow` sets how actions are approved, for this session only (with `-p` too), in a flow whose chat has `/approvals`, like the [coding agent](code.md#safety-and-permissions)'s. |
| `modulus run <flow> -p "..."` | Send one request, print the answer and exit. A flow with triggers gets it through its first chat trigger (or its first trigger), and its replies' answer is printed instead of sent; a flow without triggers gets it directly. Text piped in is added to the request. `--output-format json` prints the answer with its error, cost, run id, session and trace; `--max-cost` limits what it may spend, and `--image` attaches an image file (repeatable). |
| `modulus run <flow> --continue` | Carry on the last conversation with the flow in this folder (`-c`; with or without `-p`). |
| `modulus run <flow> --resume` | Pick from recent conversations with the flow in this folder (`-r`). |
| `modulus run --setup` | Ask the project's setup questions (`[setup]` in `modulus.toml`) again. |
| `modulus apply [flow]` | Update running flows from the files on disk without restarting them (node types included, installed packs' too), and start the project's flows with triggers that aren't running yet. With none running, pull the Ollama models the agents use. |
| `modulus` | Chat about the folder you're in, with an agent that does small things at once and escalates larger work to the coder or a coordinator: alias for `modulus run modulus` in the home project, creating it the first time. `modulus run code` is the [coding agent](code.md) alone. Takes `-p` (`--print`), `--output-format`, `--max-cost`, `--continue`, `--resume`, `--setup`, `--profile`, `--approvals`, `--open` (also open the chat page in a browser), `--image` (with `-p`: attach an image file, repeatable), and `-m` (`--message`): open the chat and send it this first message as if typed (`modulus run` takes it too), and `--reports-to <session>`: start the chat as a [worker of a live session](running.md#messaging-between-sessions) (`modulus run` takes it too), and `--name <name>`: a [name](running.md#a-sessions-address-its-conversation-and-its-name) for the chat, to use in place of its id (`modulus run` takes it too). See [The modulus chat](modulus.md). |
| `modulus attach [session]` | Open a live terminal chat session running on this machine from another terminal: see its tasks and transcripts, send requests and the chat's session commands (`/new`, `/compact`, `/undo`, `/rewind`, `/budget`, `/watchers`, `/cost`, `/usage`, `/profile`, `/hooks`, `/parallel`, `/diff`, `/context`), and answer its questions and approvals. The session is picked by id or prefix, or from a list. Tab switches task; ctrl+c detaches and the session keeps running. Input typed here counts as the person's own, so answering an approval from the client approves it. `--read-only` only watches. |
| `modulus start ["task"]` | Start the coding agent's chat (`modulus run code`) in the background, without a terminal, with the task as its first message, and print `{"started", "session_id", "pid", "folder", "log"}` once it's live. `--folder` (`-C`) picks the repository (default: this folder), `--profile` the models. Supervise it with `events`, `answer` and `send`, watch it with `attach`, end it with `stop`. Its output goes to the `log` file. |
| `modulus mcp` | Serve the session commands as an MCP server over stdio, so an agent can hand work to Modulus and follow it as tool calls: `modulus_start`, `modulus_sessions`, `modulus_events` (the events since the last call, waiting up to `wait` seconds for one), `modulus_questions`, `modulus_answer`, `modulus_send` and `modulus_stop`. For Claude Code: `claude mcp add modulus -- modulus mcp`. |
| `modulus stop [session]` | End a live chat session the way `/quit` does: running requests are paused, so `--resume` carries them on. |
| `modulus events [session]` | Print a live terminal chat session's events as JSON lines until it ends, for a program supervising it: progress events, questions and approvals with their ids, answered questions, and each request's end with its result. Without a session, it picks the only live session, or the only one started in this folder. `--output FILE` appends them to a file, `--list` prints the live sessions, `--transcripts` keeps the ANSI transcripts. See [Running](running.md#watching-answering-and-sending-from-a-program). |
| `modulus answer <session> [question] [answer]` | Answer a live session's question or approval by its id (a choice's number, a choice, or your own words); prints JSON and exits 1 when the question is no longer pending. Without a question id, prints the pending questions. |
| `modulus send <session> "text"` | Send a live session a message, or a chat command such as `/budget off`, as the person's own, without typing into its terminal. It never answers an open question. `--task` picks the task, `--id` names the message so that it runs once however often it's sent, and `--priority next` or `idle` says when it has its turn. Instead of a text, `--status <id>` says how a message stands and `--withdraw <id>` takes back one that still waits; prints JSON. See [Running](running.md#watching-answering-and-sending-from-a-program). |
| `modulus insights` | Count what the agents did in this project's saved sessions: tool calls, commands, errors, and the workarounds an agent uses when it misses a built-in way (`nohup` and `sleep` instead of a background command with a wake-up, `| tail` and `cut` instead of reading saved output, `ssh` and `rsync` by hand), each with what to use instead and an example. It also groups failed tool calls by cause (an approval no one could give, an edit made without reading the file first, arguments of the wrong shape, ...), counts commands run again in the same request with only a trimming pipe changed (the first output wasn't enough), and, from the project's saved runs, shows where the model calls' cost went: navigation, running commands, edits, verification, answers, git and merging, planning (a call's cost is split over the tools it called). Beside it are each kind's calls and its tokens: new input, input read from the provider's cache, and output. Calls without a price, as on a subscription, show no dollars: once there are any, the shares are of the new input and output of all calls, as cached input costs far less, and the dollars shown are those of the calls with a price. Calls without token counts (they failed, were stopped, or are from an older run) are left out of the tokens, and it says how many there are. So are calls from before 0.42 of whose cache nothing was recorded, as all their input would count as new. When one run holds more than a quarter of the new input and output, it's named, with its share and date. A second table shows where the new input came from: it goes by the tool whose result a call was the first to carry, not by the tool the call used, with the first call of each step apart (what a missed cache sent again is in it too). Through Claude Code, "answers" gets too much of the output (see [What it costs](agents.md#what-it-costs)), and the turns that only carry on a call are in the calls, without tokens. It also shows, for each model whose provider caches prompts, the share of prompt tokens read from the cache, and why calls missed it: the cache expired in a gap of over 5 minutes, the tools or system prompt changed, another model answered (a fallback), or the history was rewritten (compaction). And it shows where the time went: model calls, each kind of tool call, and waiting for your answers (from runs whose records have the time of each tool call, which older ones lack; a helper's time is also in the call that started it). For the coding flow it shows how long requests took to start, by route: the median time to the first model call and to the first one of the route's agent, and how much of it was making the git worktree, with tidying up after earlier runs and the snapshot of uncommitted files (from runs made with 0.50 or later). From the home project's approval log, which covers every project, it counts approvals: the decisions, those the classifier allowed without asking, those that reached you, how often you and it agreed, and the questions per session, and lists the allow rules your answers suggest: what you allowed at least 3 times, in 2 sessions or on 2 days, and never declined (see [Safety and permissions](code.md#safety-and-permissions)). It counts the calls of the most used tools, and of every tool that finds or reads code. `--since DAYS` keeps recent sessions, `--until DAYS` those last active at least that long ago, `--session ID` one session, `--json` prints the counts for scripts. Use it before and after changing the code agent's prompts or tools to see whether the change helped: a week after a change, `--since 7` is after it and `--since 14 --until 7` before it. |
| `modulus guide` | Print the guide for agents that use Modulus: one-shot runs, supervising a live session with `modulus events` and `modulus answer`, and the commands worth knowing. `--install-claude` installs a Claude Code skill (`~/.claude/skills/modulus`, or under `$CLAUDE_CONFIG_DIR`) that runs `modulus guide`, so Claude sessions learn the installed version's commands; `--remove-claude` removes it. |
| `modulus flow` | Modulus Flow, on the home project (`modulus run flow`, creating it the first time). Takes `--setup`, `--open`, `--continue` (`-c`), `--resume` (`-r`), `-p` (`--print`), `--output-format`, `--max-cost`. See [Modulus Flow](modulus-flow.md). |

## Skills

| Command | |
| --- | --- |
| `modulus skill add <source>` | Fetch a skill from GitHub (`owner/repo[/path]`), any git URL or a local folder, audit it for prompt injection and malicious patterns, and install it in `~/.modulus/skills/` (`--project`: this project's). `--skill` picks one from a repository with several, `--force` overwrites one of the same name, and `--allow-risky` installs despite high-severity findings. |
| `modulus skill list` | Installed skills and where they came from. |
| `modulus skill update [name]` | Fetch installed skills again from their recorded source. |
| `modulus skill remove <name>` | Remove an installed skill. |
| `modulus skill verify [name]` | Audit installed skills again. |

See [Agents: skills](agents.md#skills).

## Runs

| Command | |
| --- | --- |
| `modulus runs [flow]` | Runs that were paused, failed or cut off, to resume. `--all` lists finished runs too, `--failed` only failed ones. |
| `modulus runs <id>` | One run: its request, each step with its time, cost and tool calls, and the answer (`--output-format json` for everything). `modulus runs <flow> <number>` picks one by its place in the list. |
| `modulus runs <flow> <id> --export-test <dir>` | Export a scrubbed run record and an offline replay assertion stub into `<dir>` for `tests/replays/`. |
| `modulus runs <id> --delete` | Delete one run. `modulus runs <flow> --delete` deletes the runs that flow's list shows (add `--all` or `--failed` to change which). |
| `modulus budget` | Show the current UTC month's spend, the `[budget]` cap in dollars, and any runs waiting on the budget. |
| `modulus resume [flow] [number or id]` | Carry on a paused, failed or cut-off run from the step it was on (the latest, by default). `--max-cost` sets a new limit in dollars for the whole run, with what it spent before. |
| `modulus replay <id>` | Run a kept run's request again with the files as they are now, and show the old and new answers, times and costs (`--flow <flow>` names the flow when the id is ambiguous). |

## Evals

| Command | |
| --- | --- |
| `modulus eval <file>` | Run an eval file's cases through its flow (`flow = "..."`), check them, save the results and compare each case with its last run. `--case <name>` (repeatable), `--runs <n>`, `--max-cost`, `--max-total-cost` (total run budget cap), `--auto` (opt-in automatic run, requires a positive `--max-total-cost`), `--baseline <file>`, `--no-compare`, `--output-format json`, `--profile`, `--scoreboard` (each profile's newest results as a table, without running), and `--draft` (turn failed runs and crash logs into a `draft = true` eval TOML file with `--source all\|runs\|crashes`, `--limit`, `--flow`; never runs automatically). The file is relative to the folder you're in, or the name of one in its `evals/` folder. `modulus eval approvals`, in this repository, scores the classifier that decides on the code agent's approvals: it runs no flow, and exits with 0 when the bar is met. See [Running: evals](running.md#evals). |
| `modulus pr [PR]` | Inspect a GitHub pull request's failing CI checks and scrubbed logs via `gh`. `--fix` runs the code agent to fix failing checks locally on the checked-out PR branch (`--max-cost`, `--profile`, `--log-lines`, `--repo`/`-R`, `--output-format json`); `--push` prompts interactively for explicit confirmation before pushing. Never merges. |

### `modulus pr`

`modulus pr [PR]` reads a pull request's check rollup via `gh pr view` and fetches failed GitHub Actions job logs via `gh run view --log-failed` (tailed to `--log-lines` and scrubbed for known secret patterns). Inspecting a PR never modifies files or creates a Modulus project.

- **`--fix`**: verifies that the current git branch matches the PR's head branch (prompting `gh pr checkout <PR>` otherwise), runs the code agent from the home project against your repository with PR metadata and CI logs marked as untrusted diagnostic data, and leaves all edits local.
- **`--push`** (requires `--fix` and interactive text mode): refuses if the working tree has uncommitted changes, refuses if `0` commits are ahead of the branch's configured upstream (`@{u}`), prints `git log --oneline @{u}..HEAD`, and asks for explicit `[y/N]` confirmation before running a non-force `git push` to the configured upstream (works with fork PRs). Never pushes `main`, `master`, detached `HEAD`, or the PR's base branch, and never merges.

### `/pr` in the chat

`/pr` opens a pull request for the work the chat just did, with the GitHub CLI (`gh`, signed in) and a GitHub remote.

- **Which branch:** the flow branch the last request left unmerged, or else the branch you're on, which the work was merged into. It says which, and lists the commits. A flow branch that starts from a copy of your uncommitted files isn't pushed, since that would publish them, and neither is one whose worktree still has uncommitted edits.
- **Where it goes:** the branch's upstream, or `origin` (with `-u`) when it has none or only tracks `main`, `master` or the base branch.
- **What it says:** the title is the last commit's subject. The body is that commit's message, the `Checked:` and `Changed:` lines the merge recorded, and what that request cost. They're included only when the commit that request merged is part of the pull request; otherwise the body says no check was recorded (so too for work applied uncommitted, and for requests from before 0.48.0).
- **When the branch has an open pull request:** it pushes, then replaces the part of the body `/pr` wrote. When someone else wrote the body, it adds a comment instead. The title stays as it is.

It always asks before pushing, naming the branch and the remote. It never force-pushes, never pushes `main`, `master` or the base branch, and never merges. On `main`, make a branch first (`git switch -c <name>`).

## Environment

| Variable | |
| --- | --- |
| `MODULUS_HOME` | The home project's folder (default `~/.modulus`). |
| `MODULUS_REGISTRY` | Pack registry location (overrides `[pack_settings].registry` in `modulus.toml`). |
| `CODE_WORKSPACE` | The folder the code agent works on, instead of the one it was started in. |
| `CODE_TEST_COMMAND` | The code agent's test command, over `TEST_COMMAND` in `modulus.toml`. |
| `MODULUS_TERMINAL_STATUS` | `0` stops the terminal chat from reporting its status to terminals like Rex. |
| `MODULUS_STRICT` | `1` turns runtime invariant checks (`modulus/core/invariants.py`) into `AssertionError` instead of warning once and recording a crash log. Enabled automatically during tests. |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION` | Provider credentials and settings, when the project doesn't say where they are. |
