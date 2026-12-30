# Working on Modulus

This file is for coding agents (and people) who are about to change Modulus. The
`modulus-contributor` skill (`.claude/skills/`, read by `modulus` and Claude Code alike) is the
working checklist for a change; this file is the full reference. It covers what the
code does, where each part lives, how to run and test it, the conventions the code follows, and
what surprises people. The [README](README.md) introduces Modulus, and [`docs/`](docs) is the user
manual, one page per topic ([`docs/code.md`](docs/code.md) for the code agent).

## What Modulus is

A declarative framework for LLM applications. A project is a folder of TOML files:

```
modulus.toml              [vars] for @var:NAME references
agents/<name>.toml        one agent, with its own [provider.*], [llm.*], [embedding.*], [memory.*], [tool.*]
flows/<name>.toml         [node.*] blocks that run agents, node types or other flows, wired with next/routes;
                          trigger nodes (terminal.chat, web.chat, api.request, a pack's) bring work in,
                          reply nodes send answers out
prompts/  functions/  nodes/<type>/   prompt files, Python tools, the project's own node types
packs/<pack>/             installed packs (agents, flows, node types); terminal, web, api are bundled
.modulus/                 runtime state: vector memories, run checkpoints (git-ignored)
```

File names are the names things are referred to by. Paths inside the files are relative to the
project folder, and the CLI changes into that folder before doing anything (`modulus/cli/main.py`),
after saving the folder it started in as `MODULUS_CWD`. Without a `modulus.toml` in the current
folder, commands use the home project, `~/.modulus` (or `$MODULUS_HOME`), which the first command that needs it
creates from `modulus/templates/home/`: the default chat (`modulus`, see [`docs/modulus.md`](docs/modulus.md)), the
code agent it escalates changes to (`modulus run code`, a coding agent for the repository it's started in) and Modulus
Flow (`modulus run flow`): terminal-chat flows (`flows/modulus.toml`, `flows/code.toml`, `flows/flow.toml`) around the
reusable work (`flows/working.toml`, `flows/coding.toml`, `flows/building.toml`). They are ordinary Modulus
applications built from the features below, and the best worked example of them.

## How a request runs

1. **Parse.** `core/project.py` (`load_project`) reads every file with `core/parser.py`
   (`TomlParser`) into the dataclasses in `core/models/`. A file that can't be parsed is recorded
   in `project.errors` rather than stopping the load. `@var:` and `@env:` in a provider's `type`
   and an LLM's or embedding's `model` are resolved here, so everything after sees real values.
2. **Check.** `core/verify/` holds every config check (with a thin CLI wrapper in
   `cli/commands/verify.py`). `modulus verify`, `modulus run`, the editor's issues badge and Modulus
   Flow all use it. `modulus run` checks once as it starts: the first build takes the project it checked,
   unless a file changed since (`LoadedProject` in `core/live.py`). Every reload loads and checks again.
3. **Build.** `core/build.py` turns configs into runtime objects. `registry.py` maps a provider
   `type` to its Provider, LLM and EmbeddingModel classes, by name: importing them imports the
   provider's SDK, so that waits until one is built, and in `modulus run` with a terminal chat until its
   prompt is up (`LazySDK` in `core/lazy.py`, `sdks_later` in `registry.py`, `LiveDeployment.load_sdks`;
   `tests/test_startup.py` checks this, and that starting Modulus loads no SDK, web stack or numpy).
4. **Serve.** A flow with triggers is served: `Project.flow_service` (`core/project.py`) turns its
   triggers into an internal service config (one copy of the flow per trigger, without the
   triggers), `core/live.py` keeps it running and reloads it in place (`modulus apply`, the editor's
   Apply), and `core/resources/deployment.py` (the internal runtime, kept from before 0.23) starts
   runs, records them, resumes them, and calls the trigger's conversation hooks.
   `runtime/fastapi_runtime.py` serves HTTP triggers on their ports, and `runtime/terminal/` the
   terminal chat. Reply nodes run inside the flow like any node (`core/reply.py`).
5. **Run a flow.** `core/resources/flow/` schedules nodes: joins, conditions, routes, loops capped
   by `max_rounds`, retries, `on_error`, and subflows. `core/runs.py` checkpoints after every node so
   a stopped run can resume.
6. **Run an agent.** `core/resources/agent/` runs the tool loop: recall memories, call the LLM,
   run tools, save the exchange, emit progress events. It charges each call's cost to a `Budget`
   chain (agent inside the flow, sub-agent inside its caller) and stops at `max_cost`, shortens long
   requests at `compact_at`, and runs agent tools (`AgentTool`: another agent as a tool, its events
   nested under the caller's). LLM adapters only translate the neutral types in
   `core/resources/llm/messages.py` to and from their provider's format.

Import boundaries between layers are enforced by `tests/test_conventions.py::test_import_boundaries`:
`core/models/` does not import `core/resources/`, `core/build.py`, `cli/`, or `editor/`; `core/`
does not import `cli/` or `editor/`; nothing outside `templates/` imports from `modulus.templates`;
and LLM adapters in `core/resources/llm/` import only `messages`, `prices`, `llm`, their own
provider, the standard library, and their SDK (plus reviewed exceptions in
`IMPORT_BOUNDARY_ALLOWLIST`).

## Where things live

| Area | Files |
| --- | --- |
| CLI entry and commands | `modulus/cli/main.py`, `modulus/cli/commands/*.py`, `modulus/cli/pick.py` |
| `modulus run` for one request (`-p`), `--continue`, `--resume`, a project's first-run setup (`[setup]`: providers, keys, models); `modulus` (default alias for `modulus run modulus`) | `modulus/cli/commands/run.py`, `modulus/core/sessions.py`, `modulus/cli/setup.py`, `modulus/core/setup_detect.py`, `modulus/cli/commands/code.py` |
| Config dataclasses and parsing | `modulus/core/models/`, `modulus/core/parser.py`, `modulus/core/project.py` |
| Config checks | `modulus/core/verify/` (`resources.py`, `agents.py`, `flows.py`), thin CLI wrapper `modulus/cli/commands/verify.py` |
| Building runtime objects | `modulus/core/build.py`, `modulus/core/resources/registry.py` |
| Shared worktree and process helpers | `modulus/core/worktree.py`, `modulus/core/process.py` |
| What the start of a flow clears of earlier ones, in the background, and how it's proved that their work has landed | `_tidy_in_background`, `tidy_flow_branches` and `_Landed` in `modulus/core/worktree.py`, `already_on` in `modulus/core/branches.py`, `tests/test_tidying.py` |
| What merging two commits gives, without a checkout; where a branch's own work starts, and whether it has landed already | `modulus/core/branches.py` |
| Providers, LLMs, embeddings | `modulus/core/resources/{provider,llm,embedding}/` |
| Agent loop, agent tools, budgets, compaction | `modulus/core/resources/agent/` (`budget.py`, `loop.py`, `subagent.py`) |
| Work cut short by the limit of tool rounds, a budget or a repeated call: the warning before it, going on (`continue_at_limit`), and `cut_short` in the trace, `step_done`, a helper's result and an outcome; the reviewer's limit by size and the files it didn't read | `_loop_body` in `modulus/core/resources/agent/loop.py`, `cut_short` in `modulus/core/resources/runtime/terminal/rounds.py`, `modulus/templates/home/functions/code_tools/review.py`; `tests/test_cut_short.py` |
| Prices and cost | `modulus/core/resources/llm/prices.py` (built-in prices; `[prices]` in modulus.toml) |
| Asking the person running a request | `modulus/core/resources/human.py` (`ask_user`; the terminal chat answers; `ask_later` keeps a question from an automatic turn until the person is back) |
| Lifecycle hooks (`[[hook]]` shell commands around requests and tool calls, workspace approval) | `modulus/core/hooks.py` (`HookSet`), `Agent._run_hooks` in `modulus/core/resources/agent/loop.py` |
| Images (`/image`, clipboard paste, attachments to a message) | `modulus/core/resources/attachments.py` |
| Attaching to a running session (`modulus attach`, interactive or `--read-only`; `modulus events`, `modulus answer` and `modulus send` for programs) | `modulus/core/session_bus.py`, `modulus/core/resources/runtime/terminal/attach_app.py`, `modulus/cli/commands/attach.py` |
| The session protocol's version, capabilities and message types (a new type or kind goes in both; `tests/test_protocol.py` compares them with the code) | `modulus/core/protocol.py`, `docs/protocol.md` |
| The messages a session was sent, on disk until the turn that got them has ended: the files and their states, and a chat's end of it (start, settle, restore after a restart, the order by priority, withdrawing) | `modulus/core/messages.py`, `modulus/core/resources/runtime/terminal/sent.py`; looked up after a timeout or taken back: `message_state` and `withdraw_message` in `modulus/core/session_bus.py`; `tests/test_messages.py` |
| A session's address, which stays, its conversation, which `/new` changes, and its name: claiming an address, finding a session by any of them, and a chat turning to another conversation | `modulus/core/addresses.py`, `modulus/core/resources/runtime/terminal/addressing.py`, `record_session` in `modulus/core/sessions.py`; `tests/test_addresses.py` |
| What a worker session tells its coordinator (its questions, which go up one level at a time, and how its requests end, delivered until they're settled): the mailbox on disk, who reports to whom (`chain_above`, `circle`), and a chat's two ends of it | `modulus/core/reports.py`, `modulus/core/resources/runtime/terminal/reporting.py`; `answer_session` in `modulus/templates/home/functions/code_tools/sessions.py` |
| A worker's question shown to a coordinator whose turn is running, with its next tool results: whole or not at all, and shown only once the model has replied | `on_the_way` in `modulus/core/resources/runtime/terminal/reporting.py`, `answering` in `modulus/core/resources/human.py`, `modulus/core/resources/agent/with_results.py`, `takes_whole` in `modulus/core/resources/llm/claude_code_llm.py`; `tests/test_reports.py`, `tests/test_claude_code.py` |
| A worker's change as its coordinator reads it (`show_change`): found by branch, session or commit, also after it merged, and compared with an earlier version | `modulus/templates/home/functions/code_tools/changes.py`; `tests/test_changes.py` |
| How a worker's request ended, as its coordinator is told: `push_outcome`, the merge facts (`merge` event, from `_tell_merge` in `told.py`), idle and dropped messages; the answers of its earlier rounds and what it left open (`rounds.py`, from the chat's `rounds` and `risks` functions); what a coordinating task said without a report (`Jobs.keep` in `jobs.py`) | `modulus/core/resources/runtime/terminal/outcomes.py`, `rounds.py` beside it; `rounds` in `code_tools/told.py`, `code_tools/risks.py`; `tests/test_rounds.py`, `tests/test_outcome_fields.py` |
| What the ask agent hears of the conversation's last change (each round's answer, the commit or branch), in its message through the route step | `modulus/templates/home/functions/code_tools/last_change.py`; `route` in `routing.py`, `_keep_change` in `told.py`; `tests/test_last_change.py` |
| The job a coordinating session has apart from its requests (open, stalled, done), and when its own coordinator hears of it | `modulus/core/resources/runtime/terminal/jobs.py`; what's left of the plan: `job_left` in `modulus/templates/home/functions/code_tools/escalate.py` |
| A worker's merges, which go on after their request: the order across sessions, a session that closes or dies (`post_if_gone` in `reports.py`), and the worktree the flow hands over (`FlowWorktree` in `worktree.py`) | `modulus/core/merge_queue.py`; `_queue_merge` in `git_flow.py` |
| Messaging Claude Code sessions over their undocumented local peer sockets (experimental; `list_claude_sessions`, `send_to_claude`, `listen_for_claude`) | `modulus/core/claude_peer.py`, `modulus/templates/home/functions/code_tools/claude.py` |
| The guide for agents that use Modulus (`modulus guide`, and the Claude Code skill `--install-claude` writes) | `modulus/cli/guide.md`, `modulus/cli/commands/guide.py` |
| Automatic wake-ups, agent-started tasks, and questions kept for the person | `modulus/core/resources/inbox.py` (`TaskInbox`, `KeptQuestion`, `with_inbox`, `with_spawner`; interactive terminal chat); what waits while automatic turns are paused at a limit: `modulus/core/resources/runtime/terminal/held.py`, `tests/test_held.py` |
| What a task has in the background: shells and monitors, described once for the bar, `/watchers`, the attached viewer and the session snapshot (tools report to the task's inbox) | `modulus/core/resources/background.py` (`background_of`), `Watch` in `modulus/core/resources/inbox.py`; what a selected one shows, and stopping it: `modulus/core/resources/runtime/terminal/background_pane.py` |
| Tools from Python functions (JSON Schema from type hints) | `modulus/core/resources/tool.py` |
| Tools from MCP servers (a small JSON-RPC client, stdio and streamable HTTP) | `modulus/core/resources/mcp.py` |
| Connections: the MCP servers a person adds with `/connect` (kept in the home folder, keys only as references, an agent's `connections` function decides on each call), the command, and the field a key is typed in | `modulus/core/connections.py`, `modulus/core/resources/runtime/terminal/connect.py`, `hidden_field.py` beside it, `modulus/templates/home/functions/code_tools/connections.py`; `tests/test_connections.py` |
| Skills (SKILL.md folders, auditing, registry, `load_skill` tool) | `modulus/core/skills/` (`loader.py`, `audit.py`, `registry.py`) |
| Memory (conversation, numpy vector store, persistent notes, memory tools) | `modulus/core/resources/memory/` (`notes.py`) |
| What a model is sent of a conversation that several agents share (`replayed`, not `history`, which is for people): who answered, what goes first when it's too long, and turns that were stopped | `modulus/core/resources/memory/conversation.py`, `_save` in `modulus/core/resources/flow/engine.py`; `tests/test_one_conversation.py` |
| Flow engine | `modulus/core/resources/flow/` (`graph.py`, `routing.py`, `engine.py`) |
| The names people see for agents and steps (`title` in `[agent]` or on a node that runs an agent or a flow; events, saved runs, costs and routing keep the real names) | `StepConfig.title` and `clean_title` in `modulus/core/models/flow.py`, `Flow.title_of` in `modulus/core/resources/flow/engine.py`, `Running.label` in `modulus/core/resources/runtime/terminal/state.py`; `tests/test_display_names.py` |
| Node types (manifest loading, templates) and built-ins | `modulus/core/nodes/__init__.py`, `modulus/core/nodes/text.py`, `modulus/core/nodes/builtin/<type>/` |
| Packs (manifests, SemVer ranges, hashing, local registry, lockfile, `modulus install` / `remove`) | `modulus/core/packs.py`, `modulus/cli/commands/packs.py` |
| First-party packs (registry index and installable packs, e.g. `discord`; `code` is built from the home template at install, `source = "modulus:code"`) | `nodes/` (`nodes/index.toml`, `nodes/discord/`), `modulus/core/code_pack.py` |
| The github pack (pull requests, polled through gh): calling gh, what others wrote made safe to read, and the comment made safe to post; what starts a run, the caps and what verify refuses; the comment that is there once | `nodes/github/_gh.py`, `nodes/github/nodes/pull_requests/`, `nodes/github/nodes/comment/`; `tests/test_github_pack.py` (a fake gh: never run the real one in a test) |
| Bundled packs (no install: `terminal`, `web`, `api` triggers and replies) | `modulus/packs/` |
| Serving a flow's triggers (internal runtime), HTTP server, chat page, terminal chat | `modulus/core/resources/deployment.py`, `modulus/core/resources/runtime/`, `modulus/core/resources/runtime/terminal/` (`chat.py`, `task.py`, `task_runner.py`, `textual_app.py`, `views.py`: whose each transcript line is) |
| The agents of a running deployment and whether a subscription pays for them, for the terminal chat and the dashboard alike | `modulus/core/resources/runtime/deployment_agents.py` |
| Fullscreen TUI dashboard (`/dashboard`: machine telemetry, models/costs, tasks) | `modulus/core/resources/runtime/dashboard/` (`telemetry.py`, `inspector.py`, `view.py`, `loop.py`) |
| Terminal status and restart (OSC 7501, OSC 7577) for terminals like Rex | `modulus/core/resources/runtime/terminal_protocols.py` |
| Crash log recording, secret scrubbing, and crash handlers | `modulus/core/crash.py` |
| What the code agent may do without asking: the ladder every approval goes through (`permit`), rules in `permissions.toml`, the classifier, the log of decisions (`approvals.jsonl`, and `allowed.jsonl` for what a rule or the mode `allow` let through, `by`) | `modulus/templates/home/functions/code_tools/permissions.py`, `decision_log.py` beside it, `prompts/unattended_classifier.prompt` |
| The classifier's third answer, `avoid` (do it another way): the second try that asks the person, and the counts after which it's a question, kept for each agent run and request | `judge` in `modulus/templates/home/functions/code_tools/avoiding.py`; what followed one: `_count_workarounds` in `modulus/core/insights.py`; `tests/test_avoid.py` |
| What the person tells the classifier about their setup (`[auto]` in the home project's `permissions.toml`, never a workspace's): reading it for `classify`, and the check in `modulus verify` with its limits | `modulus/templates/home/functions/code_tools/auto_settings.py`, `modulus/core/verify/approvals.py`; `tests/test_permissions.py` |
| Which git commands reach beyond a flow's worktree, and so ask whatever is allowed: the list by command, and finding git in a command's text (`reaches_beyond`) | `modulus/templates/home/functions/code_tools/git_reach.py`, `code_tools/shell_calls.py`; `tests/test_git_reach.py` |
| What the classifier is told that the code knows, never from an agent's text: the session's own folder, the scripts a command runs from outside the workspace, where it writes (`writes_outside`, which stands alone: the paths, and whether they're sure to be all; when they aren't, the model is told `unknown`, or that there may be others; `stays_inside` decides with it what mode `allow` covers), and the sites and connections read from (`note_read`, which a new tool that brings in text from the network calls too) | `facts` in `modulus/templates/home/functions/code_tools/classifier_facts.py`; `tests/test_permissions.py`, `tests/test_classifier_facts.py` |
| The shell commands agents run: reading one as the shell would (quotes, substitutions, loops, the folders it works in), why one is destructive or works around a tool, whether it runs without asking, the question before it, and running it | `shell_read.py`, `shell_danger.py`, `shell_rules.py`, `shell_approve.py` and `shell.py` in `modulus/templates/home/functions/code_tools/` |
| Whose a file is while several workers change one repository: a brief's `files`, in the worker's registry entry while it's at work (`_files_of` in `chat.py`), the question before another worker's edit (`permit_edit`), and what was changed outside them | `modulus/templates/home/functions/code_tools/ownership.py`; `tests/test_ownership.py` |
| A brief: the files and limits (dollars, working time) a coordinator gives a worker with a request; its budgets stand apart from the request's (`apart` in `budget.py`), and work that had to stop at one stays unmerged, also in later requests, until it's finished or a request says to merge it (`says_to_merge`). It's sent with `send_to_session` and saved with the task (`_briefed` in `chat.py`) | `modulus/core/brief.py`, `modulus/core/resources/agent/budget.py`, `modulus/templates/home/functions/code_tools/stopped_work.py`; `tests/test_brief.py`, `tests/test_brief_sessions.py` |
| What one job may do without asking (`@scope` at the start of a person's request; the chat's `_take_scope` and `-p` read it, tools see `current_scope()`) | `modulus/core/scope.py`, `tests/test_scope.py` |
| How allow rules match a command, and the rules the log of decisions suggests (`/permissions suggest`, `modulus insights`); which rules are broad (`broad`, the only such list) | `modulus/core/allow_rules.py` |
| What a saved rule may settle: broad ones nothing in auto mode (`_rules` leaves them out, `_all_rules` doesn't), which rules let a command through (`rules_behind`), and what a command deletes outside the workspace (`deleted_outside`), which only a rule that names it covers (`rules_for`) | `broad_rules.py` and `delete_targets.py` in `modulus/templates/home/functions/code_tools/`; `tests/test_saved_rules.py` |
| What the person allowed for the chat session: kept through `/new`, retries and a new worktree, handed over by `/restart` (`/permissions session` and `forget`) | `modulus/core/session_grants.py` |
| Several approvals put as one question (`BatchItem`, `batch_question`; the chat gathers them) | `modulus/core/resources/human.py`, `_gather` and `_batch` in `modulus/core/resources/runtime/terminal/chat.py` |
| Settings changed for a chat session (`/set`, `/effort`, `/compact 2m`, `/tests` ...), laid over the project on a live rebuild and read first by the code agent's `_var` | `modulus/core/settings.py`, `modulus/core/resources/runtime/terminal/settings_commands.py`, `LiveDeployment.apply_settings` in `modulus/core/live.py` |
| The "update available" line (PyPI, at most daily) | `modulus/core/updates.py` |
| Durable state behind one interface with compare-and-swap (`[state]` in modulus.toml: local, memory) and leases | `modulus/core/state.py`, `modulus/core/leases.py` |
| Triggers that are polled (`poll()` in a trigger's node.py): when each is asked, claiming an event's key so it starts one run, `max_minutes`; a question in such a run is refused and kept in its record (`_record_refused` in `deployment.py`) | `modulus/core/polling.py`; `tests/test_polling.py` |
| Locks shared by every session on the machine, and the one full test run at a time they're for (`clocks_paused` in `human.py` stops time limits during a wait) | `modulus/core/machine_lock.py`; who takes it: `_full_suite` in `modulus/templates/home/functions/code_tools/running_tests.py`, `_runs_full_suite` in `code_tools/shell.py`, and this repository's own whole test runs (`tests/suite_lock.py`) |
| The machine's cores, shared by every run of some tests, with few of them beside a full run | `share` in `modulus/core/machine_lock.py`; who takes them: `_share` in `code_tools/running_tests.py` (`_run_tests_in`, `_cached_targeted_run`, `_failing_again`), `_turn` in `code_tools/shell.py`; `tests/test_machine_lock.py` |
| Which tests the code agent's check runs on a change: the related ones, all of them or a first look with a share of the suite and a time limit, and what a run stopped at its limit still says | `_quick_check` in `modulus/templates/home/functions/code_tools/checking.py`; `related_selection` and `_first_look` in `choosing_tests.py`, `_run_tests_in` in `running_tests.py` beside it; the import graph, and the tests that read data files naming what changed: `code_tools/impact.py`; `tests/test_merge_gate.py` |
| What the code agent's flow steps are built from: whether the step or the merge under way was stopped, a repository's own linters and type checkers and what they found, what changed since the request began (files, lines, the reviewer's diff, `/undo`), new files that aren't committed without asking, and tests a change weakened | `stopping.py`, `static_checks.py`, `change_since.py`, `held_back.py` and `weakened.py` in `modulus/templates/home/functions/code_tools/`; the steps themselves, beside them: `routing.py` (the route and the baseline), `checking.py` (the check and its evidence), `commit_step.py` (the commit message), `asks.py` (whether a request wants its change committed), `verify_merged.py` (the checks on the merged tree) and `git_flow.py` (the merge) |
| When a pytest run that has to finish is ended (no test finishes any more), and the pytest plugin that tells | `modulus/templates/home/functions/code_tools/suite_watch.py`, `pytest_progress.py` beside it; `_run_tests_now` in `running_tests.py`; `tests/test_suite_watch.py` |
| What keeps usage low: tools loaded on demand, also where a model's tool list is fixed (`call_tool`), a system prompt that's the same in every worktree (`environment` without paths, `place` with them), how long Claude keeps a prompt cached (`cache_ttl`), and a quick change going back to its own agent once (`_back_to_quick`). Measure a change with `evals/efficiency/` before believing it | `modulus/core/resources/agent/deferred.py`, `modulus/templates/home/functions/code_tools/meta.py`, `checking.py` beside it, `modulus/core/resources/llm/claude_code_llm.py`; `tests/test_deferred_tools.py` |
| Monthly project budget ledger (`[budget]` in modulus.toml, `modulus budget`) | `modulus/core/budget.py`, `modulus/cli/commands/budget.py` |
| Live reload, pause and resume, run history (`modulus runs`, `replay`) | `modulus/core/live.py`, `modulus/core/runs.py`, `modulus/cli/commands/runs.py` |
| Reply address propagation for trigger/reply runs, and how reply nodes answer (`-p` holds them back) | `modulus/core/reply.py` |
| Document reading and PDF writing (no libraries for PDF output) | `modulus/core/documents.py`, `modulus/core/pdf/` (`writer.py`, `layout.py`, `charts.py`) |
| Node editor server (file API, comment-preserving TOML patching, Test pane proxy) | `modulus/editor/server.py`, `modulus/editor/document.py`, `modulus/core/testing.py` |
| Node editor UI | `modulus/editor/static/kinds.js` (field schemas per block), `state.js` (state, `h()` helper, schema helpers), `graph.js` (graph model, history, copy and paste), `api.js` (load and save), `canvas.js` (layout, viewport, rendering), `inspector.js` (inspector, prompt and file editors), `interaction.js` (menus, pointer, keyboard, boot), `library.js` (sidebar, file cache, wiring of buttons) |
| Home project template: the code agent and Modulus Flow | `modulus/templates/home/` (`functions/code.py`, `functions/code_tools/` (`repomap.py`: the `repo_map`, `definition` and `references` tools and the prompt's map; `language_server.py`: the language server client behind `definition`, `references` and `diagnostics.py`, which says what an edit broke, in other files too; `rewind.py`: `/undo` and `/rewind`; `git_flow.py`: flow branches and `merge_to_origin`; `commit_message.py`: what the commit agent sees of a diff, repairs to its message, and the message written from the diff without it; `update.py`: `update_branch`, which brings a flow branch up to its origin branch), `functions/flow.py`, `agents/code*.toml`, `agents/flow*.toml`, `flows/code.toml`, `flows/coding.toml`, `flows/flow.toml`, `flows/building.toml`, `prompts/`) |
| Creating and updating the home project (`refresh_home`: edited files are merged three-way with the new template, and collisions reported until settled), and old defaults in its `modulus.toml` that move to new ones (`move_defaults`; add a changed default to the table) | `modulus/cli/commands/init.py`, `modulus/core/merge.py`, `modulus/templates/moved-defaults.toml` |
| The default chat (`modulus`): a first agent that answers and does small things in the checkout, escalates (its `escalate` tool) to the coder (the coding flow) or a coordinator, and who gets each message, the person's or one that wakes the chat (`waiting_for`; the status line shows it through `modulus/core/resources/runtime/terminal/listening.py`) | `modulus/templates/home/` (`flows/modulus.toml`, `flows/working.toml`, `agents/modulus.toml`, `agents/coordinator.toml`, their prompts, `functions/code_tools/escalate.py`, `functions/code_tools/job.py`: the coordinator's job, kept in its view, and `functions/code_tools/minor_edits.py`: what it may change in the repository itself), `tests/test_escalation.py`, `tests/test_minor_edits.py` |
| Evals (`modulus eval`) and the code agent's benchmark tasks | `modulus/core/evals.py`, `modulus/core/eval_drafts.py`, `modulus/cli/commands/eval.py`, `evals/code.toml` |
| The approvals eval (`modulus eval approvals`): labelled actions scored against the permission ladder's hard limits and classifier | `evals/approvals.toml`, `modulus/templates/home/functions/code_tools/approval_eval.py`, `function_runner` and `approval_bar` in `modulus/core/evals.py` |
| GitHub PR loop (`modulus pr`: inspect failing checks/logs, fix locally, confirmed push only, never merge; `/pr` in the chat: push the work's branch and open or update its PR) | `modulus/core/github_pr.py`, `modulus/cli/commands/pr.py`, `open_pr` in `modulus/core/resources/runtime/terminal/commands.py` |
| What agents did in saved sessions, and the workarounds to tune away (`modulus insights`) | `modulus/core/insights.py`, `modulus/cli/commands/insights.py` |
| Example project | `examples/memory/` (see `examples/README.md`) |

## Running and testing

```bash
uv venv && uv pip install -e '.[dev]'     # or: python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
scripts/check.sh                          # lint and full test suite, in parallel (~2.5 min, offline): run this before reporting, outside a flow
.venv/bin/python -m pytest -q -m "not slow"  # skip slow subprocess/UI tests while iterating
cd examples/memory && modulus verify      # check a project without running it
```

Before tagging a release, also run the full suite in a CI-like environment: without Rex on `PATH` or in the environment, and without your credentials (an empty home folder, outside `/tmp`, which the sandbox lets commands write to), to catch machine-dependent tests such as one that passes only because you're signed in with `ant auth login`:

```bash
ci_home=$(mktemp -d "$HOME/.cache/modulus-ci.XXXX")
env -u REX_BLOCK -u REX_SERVER -u ANTHROPIC_API_KEY CI=1 HOME="$ci_home" \
    PATH="<PATH without the folder containing rex>" .venv/bin/python -m pytest -q -p no:cacheprovider -n auto
rm -rf "$ci_home"
```

- Inside a flow (you're on a flow branch with an origin branch, as `modulus run code` works), don't run `check.sh` or the
  whole suite before reporting: run the tests your change can affect (`run_tests` with `changed=true` or `paths`), ruff
  and pyright. The flow runs the whole suite once, on the merged result, and sends back what fails.
- Tests run in parallel (`check.sh` uses pytest-xdist's `-n auto`), so each test keeps to its own temporary
  folders and environment, takes a free port rather than a fixed one, and waits for background work with a
  deadline rather than assuming it has finished: a busy machine makes a race show up. In UI tests, wait with
  `until(condition, what)` from `tests/tui_helpers.py`, and type with its `type_text` when the keys aren't what's tested.
- `tests/conftest.py` keeps the suite fast: test runs that a test starts itself get no parallel workers and skip plugins
  they don't use (`inner_test_runs_start_fast`), git is the real one rather than Apple's `/usr/bin/git` stub, and an idle
  pytest-xdist worker takes tests from a busy one.
- Many cheap cases of one function are one test that loops over them and reports every case that's wrong. A test
  function with more than 40 cases fails when it's collected (`CASE_LIMIT` in `tests/conftest.py`). The older ones over
  it are listed there in `CASES_OVER_LIMIT`, which may only get shorter: turn one into a loop and remove its entry.
- A test still running after 300 seconds is ended as hung, with its name and every thread's stack in the output
  (`tests/time_limit.py`). Give one test another limit with `@pytest.mark.time_limit(600)`; keep it under
  700, since the code agent ends a full run where no test has finished for 720 (`suite_watch.py`).
- A run of the whole suite, from `scripts/check.sh` or plain pytest, takes its turn with every other full run on the
  machine, the code agent's included, and says so when it waits (`tests/suite_lock.py`). Runs of some tests (paths,
  `-k`) don't. The lock is in `~/.modulus`, so the CI-like run above, with a home folder of its own, waits for nobody:
  start it when no other full run is going.
- Tests never call a real model or network service (enforced by `tests/conftest.py::no_network`). They use fakes: a scripted LLM and a
  bag-of-words embedder in `tests/fakes.py`, fault-injecting fakes and bounded-execution helpers in
  `tests/faults.py`, fake Gemini and Anthropic clients (and a local
  stand-in for the Anthropic API) in `tests/test_gemini.py` and `tests/test_anthropic.py`, a
  temporary git repository for the code agent in `tests/test_code.py`, and a temporary folder for run
  checkpoints (`tests/conftest.py`). Follow that pattern. Live model runs cost money: do them only
  when asked, against a copy of a repository, not the working tree.
- To patch a name of the code agent's `git_flow` or `shell`, import those from `tests/tool_parts.py`, not `code_tools`: the
  patch reaches every module their code is in, and a name none of them has is an error.
- One test file per area, named for it (`tests/test_<area>.py`): list `tests/` to find it. The less obvious ones:
  `test_faults.py` (fault injection, with `tests/faults.py`), `test_resume_properties.py` (crash consistency),
  `test_replays.py` (with `tests/replay.py` and `tests/replays/`), `test_llm_golden.py` (with `tests/golden/`),
  `test_home.py` (home project and Flow), `test_code.py` (the code agent), and `test_dashboard.py` (with shared
  helpers in `tests/tui_helpers.py`).
- UI and command-surface contract goldens live in `tests/golden/ui/` (tested by `tests/test_ui_contract.py`). Run `MODULUS_UPDATE_GOLDENS=1 .venv/bin/python -m pytest tests/test_ui_contract.py` to rewrite them after an intentional UI, command, keybinding, route, or tool-schema change. Any golden diff must be deliberate and explained in the commit message.
- The editor and chat page have no browser tests. After changing their JavaScript, at least run
  `node --check` on the file, and say plainly when a UI change hasn't been seen in a browser.
- The `modulus` command on a developer's machine may be installed into a different Python than
  `.venv`. A new dependency in `pyproject.toml` has to be installed into whichever Python runs it.

## How Modulus checks itself

- **Static:** `ruff`, `pyright`, and `tests/test_conventions.py` (import boundaries, license headers, no secrets logged, TOML writes through `editor/document.py`, no emojis, and the replay-leak guard). For top-level `nodes/`, only the license header and emoji checks apply; the import, secrets and TOML checks cover `modulus/` alone.
- **Tests:** example tests, Hypothesis property tests (`tests/test_flow_properties.py`), fault injection (`tests/faults.py`, `tests/test_faults.py`), crash consistency (`tests/test_resume_properties.py`), recorded replays (`tests/replays/`, `tests/test_replays.py`), and golden files (`tests/golden/`, `tests/test_llm_golden.py`).
- **Runtime:** the stall watchdog (`tests/test_watchdog.py`) and runtime invariants (`modulus/core/invariants.py`, `MODULUS_STRICT=1` in tests, `tests/test_invariants.py`).
- **Evals:** `evals/code.toml` (`modulus eval evals/code.toml --runs 3`), `evals/efficiency/` (what the same tasks cost with Claude Code and with a checkout of Modulus: `python evals/efficiency/run.py --help`), and `evals/approvals.toml` (`modulus eval approvals`) for the approval classifier: its prompt, its model, or a new hard limit.

Reach for checks in this order: a type or lint rule first, then a test, then an invariant, and a prompt rule last.

## Conventions

- **License header.** Every source file starts with the three-line MPL 2.0 header (`tests/test_conventions.py::test_license_header`).
- **Comments say why.** Short, plain sentences above the code they explain, about intent, limits
  and surprising behavior, not a restatement of the line. Module docstrings explain the concept
  (see `flow/engine.py`, `runs.py`, `document.py`). Match the density of the surrounding code.
- **Names and shapes.** Config dataclasses in `core/models/` keep known keys as fields and pass
  everything else through `params`. Runtime classes take `(provider, model, params)` or similar and
  read options from `params`. Look at a sibling class before writing a new one, and mirror it.
- **File size.** A Python file under `modulus/` has at most 1,000 lines, and the larger ones don't grow (`LINES_OVER_LIMIT` in `tests/test_conventions.py`): put new code in a module of its own.
- **Secrets.** Enforced by `tests/test_conventions.py::test_no_secrets_logged` (record where a key is with `@env:` or `@file:`, and scrub error messages).
- **Errors users can act on.** Config problems are reported by `core/verify/` as one sentence naming
  the file, the block and the fix ("LLM 'x' references non-existent provider 'y': add a
  [provider.y] block"). Runtime warnings print as `[modulus] warning: ...`.
- **Few dependencies.** The editor and chat page are plain JavaScript with no build step and no
  libraries (DOM built with the `h()` helper in `state.js`). PDF output is hand-written. Add a Python
  dependency only when it's the provider's own SDK or clearly unavoidable.
- **Editing TOML.** Enforced by `tests/test_conventions.py::test_toml_writes_go_through_document`.
- **Docs.** Plain, direct prose in full sentences, written for users; no emojis anywhere (`tests/test_conventions.py::test_no_emojis`). A change in behavior updates the page in `docs/`
  that describes it (`docs/code.md` for the code agent), and `examples/` if they use it. `docs/code.md` has one sentence per line.
- **Commits.** One subject line in the imperative ("Add Gemini and Vertex AI providers"), then a
  short body of what changed and why. No emojis, PR attribution lines included. Agents may commit
  finished, checked work without asking. Pushing always needs the owner's go-ahead.
- **Versioning.** `pyproject.toml` (`[project].version`) is the single source of truth, and pushing
  a `v*` tag triggers `.github/workflows/publish.yml` to publish `flyby-modulus` to PyPI (which
  asserts the tag matches `pyproject.toml`, and waits for CI's result on the same commit of `main`: it runs the
  checks itself only when none passed). Agents bump the version and create a local `vX.Y.Z`
  tag automatically on qualifying changes using SemVer (`MAJOR.MINOR.PATCH`, currently `0.x.y`):
  - **Patch (`0.x.Z`)**: bug fixes, small UX or ergonomic improvements, prompt/template tweaks.
  - **Minor (`0.X.0`)**: new user-facing features, new CLI commands or flags, new providers or node
    types, or breaking changes while in `0.x`.
  - **Major (`1.0.0+`)**: never bumped automatically; only when explicitly requested.
  - **No bump**: pure docs, tests, internal refactors, or `AGENTS.md` updates.
  - **How to apply**: check `pyproject.toml` and `git tag -l 'v*' --sort=-v:refname` first to avoid
    collisions, update `version` in `pyproject.toml` (in the feature/fix commit or a `Bump version to
    X.Y.Z` commit), and tag the commit on `main` as `vX.Y.Z` (after `merge_to_origin` when working in
    a flow worktree: `git -C <origin> tag vX.Y.Z main`). Never push tags automatically unless asked,
    so the user controls when PyPI publishes.

## Recipes

Each recipe is a section of `.claude/skills/modulus-contributor/recipes.md` (load the `modulus-contributor` skill, then read it):

- **Add a provider backend**: provider, LLM and embedding classes, registry, editor options, prices, docs, test.
- **Change the code agent or Flow**: template files, tools, routing, prompts, evals, and what the code agent relies on. The `code` pack is built from `modulus/templates/home/` when it's installed (`modulus/core/code_pack.py`), so there's no copy to update.
- **Add a config key or block type**: model, parser, verify, build, editor field, docs.
- **Add a built-in node type**: `core/nodes/builtin/<type>/` with `node.toml` and `node.py` (a trigger or reply goes in a bundled pack instead, `modulus/packs/<pack>/nodes/<type>/`).
- **Change the editor**: `kinds.js` fields, `inspector.js`, `interaction.js` shortcuts.
- **Add a CLI command**: `cli/commands/<name>.py`, `cli/main.py`, `docs/cli.md`.

## Before you touch

- **LLM adapters.** Read the provider's current docs rather than relying on memory: these APIs change
  often, and new models arrive every few weeks. For example, the Anthropic API rejects sampling
  parameters, current Claude models reject edited history under their thinking blocks (so
  compaction drops `Message.raw` and rebuilds turns), and Gemini 3 and later reject tool calls sent
  back without their thought signatures. Every feature has to work on every backend, or fall back
  gracefully where a model can't support it.
- **Cost.** The price of a request is mostly its prompt tokens times its turns, so caching, compaction
  and handing work to cheaper agents matter more than shaving output.
- **How nodes run.** Read the docstring of `core/resources/flow/engine.py` first: it describes the
  DAG-plus-loops model. Flows and agents run on threads, not asyncio. The FastAPI server is the only
  async code.
- **Tool schemas.** They are generated from Python type hints in `core/resources/tool.py`.

## Things that surprise people

- Agents carry their own providers and LLMs: there's no project-wide provider file. Values like
  `@env:NAME` and `@var:NAME` keep secrets and shared settings out of agent files.
- `modulus run` contacts every Ollama server its agents use before serving, to pull missing models.
  An unreachable server fails that check after a timeout.
- Function files are loaded once per file (again only when the file changes), so tools from the same
  file share module state. The coder's edit check relies on that.
- Agents are built once per running flow, but every flow node and agent tool runs a copy
  (`Agent.fork()`) with its own per-request state (`last_*`, `budget`, events), so nodes run in
  parallel and requests in different conversations run at the same time (`SessionLocks` in
  `deployment.py`). An agent tool refuses to hand a task to an agent up its own chain (`chain`),
  which is what stops loops. Function tools that keep module state (the coder's) are shared by
  every copy.
- Conversation memory is per agent unless `shared = "<name>"`: the coder's agents share one so a
  follow-up makes sense whichever agent answered before.
- Vector memory stores remember which embedding model built them and refuse to load with another.
- Conversation memory lives in RAM unless it has `persist = true` (the coder's does). Vector memory, persisted
  conversations and run checkpoints live under `.modulus/`.
- The chat page's progress, the terminal chat and API traces are all driven by the same progress
  events from `core/resources/agent/` and `core/resources/flow/`. Change an event's shape in one place and check all three.
