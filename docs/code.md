# Modulus code

`modulus` is a coding agent for the repository you start it in. It reads and searches the code, plans, edits files, runs commands and tests, checks its own work, and reports what it did, in a terminal chat with a live view of every step. It's built to be fast and cheap without cutting corners: several agents share the work, each on the cheapest model that does its part well, and the test suite, not the model's opinion, decides when a change is done.

It's also an ordinary Modulus application. `modulus` is `modulus run code` in your home project; its agents, flow, prompts and tools are files in `~/.modulus` you can read and change; and a test in this repository checks that nothing outside the home template knows it exists. Everything below is built from the features described in the other guides, so a coding agent of your own, or a very different agent, can be built the same way.

## Using it

```bash
cd ~/code/my-project
modulus                               # chat with the code agent about this repository
modulus -m "fix the flaky auth test"  # open the chat and start it with this message (--message)
modulus start "fix the flaky auth test"  # the same chat in the background, without a terminal (modulus stop ends it)
modulus --continue                    # carry on the last conversation in this folder (-c)
modulus --resume <session_id>         # resume a specific conversation by ID (-r)
modulus -p "fix the flaky auth test"                            # one request, then print the answer and exit
git diff | modulus -p "review this change"                      # text piped in is added to the request
modulus -p "..." --output-format json --max-cost 1              # the answer with its cost, run id and trace
modulus --setup                       # ask the setup questions again
```

Type a request at the `>` prompt. As it works you see each step, each tool call (why it's made, in plain words, then the call itself, dim) with the start of what came back, and every edit as a diff with line numbers (added lines on green, removed on red). The status line shows the steps so far (`rules ✓ › triage ✓ › lead ●`), what's happening in words (`code · Check the fix  42s`, `code · Check the merge result · waiting for its model  14s`: the todo item in progress or the last call's purpose, and how long this tool or model call has taken) with the latest line of a long command's output, and the time, tokens and cost so far. Ctrl+C stops it at once, including any command it's running and everything that command started.

A request can start with a word that decides who handles it:

| Prefix | What happens |
| --- | --- |
| *(none)* | A cheap triage agent picks the route, and says how sure it is. Anything it's unsure of goes to the lead agent. |
| `@ask` | A question about the code: answered by an agent that reads but never changes anything. |
| `@quick` | A small, fully specified change: made by a fast agent, handed to the lead if its change breaks tests or the job turns out not to be small. |
| `@task` (or `@deep`) | Straight to the lead agent. |
| `@plan` | The lead explores without changing anything, writes a plan, and asks you to approve it. No file can change until you do. Asked for changes, it revises the plan and asks again. |

In the chat:

| Command | |
| --- | --- |
| `/rewind` | Go back to an earlier request of the focused task: pick it, then take back the conversation, the files, or both. |
| `/undo` | Take back the last request: the files it changed are put back as they were before it, files it created are deleted, and the agents forget the exchange. |
| `/pr` | Push the work's branch and open a GitHub pull request with the merge's check results and cost in its body, or update the open one. It asks before pushing, and never merges (see [`/pr`](cli.md#pr-in-the-chat)). |
| `/permissions mode` | How actions get approval in this chat: `ask`, `auto` or `allow` (see [Safety and permissions](#safety-and-permissions)). `Shift+Tab` cycles them, and the line under the prompt shows the current one. `/approvals` is the same. |
| `/budget 5` | What each reply may cost, in dollars (`/budget session 20` caps the whole chat, `/budget off` removes both caps, the flow's own `max_cost` included, and `/budget default` brings back the flow's). |
| `/cost` | What this chat has cost so far, by agent, with tokens in and out. |
| `/trace` | Every step of the last reply: inputs, tool calls and results, warnings, routes. |
| `/runs`, `/resume` | Requests that were stopped or failed part way, and carrying one on from where it stopped. |
| `/task` | Work on several identical tasks in one chat, each with its own conversation, transcript, approvals, and follow-ups. Start one with `/task new [title]` or `/parallel <prompt>`, and switch with `Alt+Left`/`Alt+Right`, `Down` then `Enter`, or `/task <n>`. |
| `/parallel` | List all tasks (`/parallel`), start a new task immediately (`/parallel <prompt>`), focus one (`/parallel #id`), stop one (`/parallel stop #id`), or dismiss finished ones (`/parallel clear`). |
| `/hooks` | List lifecycle hooks (`hooks.toml`, `.modulus/hooks.toml`), their source and whether they are approved; see [docs/agents.md](agents.md#lifecycle-hooks). |
| `/watchers` | List background notify watchers, scheduled wake-ups, and agent-started monitor tasks (`/watchers stop <id>` or `/watchers stop all`), and the questions automatic turns left for you (`/watchers ask` to answer them). |
| `/btw` | Ask a quick side question without disturbing the main conversation. |
| `/image` | Attach the clipboard image to your next message, or `/image <path>` to attach a file. Ctrl+V does the same in the prompt; `@image.png` or a pasted image path also attach. |
| `/dashboard` | Open a fullscreen TUI dashboard showing machine telemetry, models/costs, and active tasks. |
| `/sessions` | List, switch, rename, or delete saved sessions. |
| `/compact` | Shorten the conversation history on demand. |
| `/thinking` | Toggle showing the models' thinking in full (default) or only how long they thought. |
| `/new` | Start a new conversation for the focused task. |

To follow or drive a running chat from a second terminal on the same machine, run `modulus attach` (pick a session, or pass its id or prefix). You can send requests and answer questions and approvals; ctrl+c detaches and the session keeps going. `modulus attach --read-only` only watches. A program can do the same without a terminal: `modulus events` prints the session's events as JSON lines, and `modulus answer <session> <question id> <answer>` answers a question by its id. For coding agents, `modulus guide` prints how to use all of this, and `modulus guide --install-claude` installs a Claude Code skill that reads it.

The conversation, its tasks, and pending watchers or timers are kept on disk for a week, so `--continue` and `--resume` bring them back, even after a restart. With `-p`, nobody is there to approve commands, so commands that would ask you aren't run (the agent is told why, and what would allow them), and a `@plan` request answers with its plan.

## First run

The first time, `modulus` asks a few questions, and writes the answers to `~/.modulus/modulus.toml`, where you can change them later:

- **Providers**: one or several of Anthropic, Gemini on Vertex AI (your Google Cloud sign-in, no key), the Gemini API, OpenAI, and models on your own machine: Ollama, or any OpenAI-compatible server such as vLLM, LM Studio or llama.cpp, whose models the setup lists for you to pick. Each tier can use a different one: the lead on Claude and the searching on Gemini, say.
- **Keys**: where each key is, never the key itself. Point it at an environment variable or a file you already have (a key file, or one variable in a `.env` file), or type the key once, hidden, and it's saved to `~/.modulus/.secrets/`, readable only by you. Each key is checked by listing the provider's models, which costs nothing, and is sent only to its provider.
- **Models**: one for each tier, with a suggestion for each provider.
- **Speed and care**: how hard each tier thinks before it acts.

## How it works

Each request goes through the coder's flow (`flows/coding.toml` in your home project):

```
request ─▶ rules ─▶ triage ─▶ route ─┬─▶ ask ─────────────────────────────────────▶ answer
           (prefix)  (cheap)         │
                                     └─▶ baseline ─┬─▶ quick ─▶ check ─┬─▶ answer
                                         (snapshot) │                  └─▶ lead (tests broke)
                                                    └─▶ lead ◀──────────────┐
                                                         │                  │ new test failures,
                                                         ▼                  │ review findings,
                                                       check ──▶ review ────┤ or merge failure
                                                         │         │        │
                                                         └──▶ merge ────────┘
                                                               │
                                                               ▼
                                                             answer
```

1. **Routing.** A prefix settles the route without a model. Otherwise the triage agent, on the cheap tier, answers with a route and a confidence, as JSON checked against a schema (an answer that doesn't match is sent back to it); an unclear or unsure answer goes to the lead. A routing mistake costs a little money rather than a wrong answer. Routing and questions (`ask`) work in your checkout, without waiting for a worktree: the ask agent has no tools that edit, and its `run_command` runs only commands that read (no tests, scripts or redirects), whatever you've approved before or set in `CODE_APPROVALS` or `SANDBOX`. A question that takes running something is one for `@quick`. When an earlier request in the conversation left unmerged work, a question is answered in a worktree with that work, so it can be about it. Questions about where the project stands or what to work on next are questions too. Each chat session also has a folder of its own, kept from one request to the next (a worktree is made again for each), where its agents read and write without asking: the workspace notes name it, and a coordinating agent keeps its briefs and log there. Markdown notes git ignores, such as a roadmap kept out of the repository, are named to every agent (search and `list_files` skip ignored files, and a worktree doesn't have them), and the agents can read them in your checkout, but nothing else outside their worktree.
2. **Baseline.** Every other route gets its own git worktree and branch, made at this point from your checkout as it is, uncommitted files included. Before a change, the state of the files is recorded with a git snapshot, without touching anything. The tests aren't run yet.
3. **The work.** The lead agent (or the quick agent for small changes) reads before it changes anything, keeps a todo list for longer work, and hands work to helpers:
   - `explore`, on the cheap tier: searches and surveys across many files, reported back with file and line references. Several run at the same time when the lead asks for them in one turn.
   - `delegate`: a well-specified change, made by a cheaper agent that can edit and run commands.
   - `review`: a second opinion on the change so far.
4. **The check.** Before running tests, configured or detected static checks (`ruff`, `pyright`, `mypy`, `tsc`, `eslint`) run on the changed files—in parallel when all checks are read-only—and are cached per working-tree state. Then the tests the change can affect run first (for pytest): `tests/test_<module>.py` (and `tests/test_<parent>.py` for nested packages) for each changed module, and every test file that imports a changed module, directly or through other modules, read from the repository's import graph. A change that breaks them goes back in seconds. For a small change, or any change on the quick route, their passing settles it, and the answer says the whole suite wasn't run (see `TEST_SCOPE`). The whole suite still runs when the graph can't vouch for the change: a changed module no test imports (code loaded by path, or untested), a `conftest.py`, code other than Python, or more than 40 test files reached (then the whole suite runs straight away, since running that many first would take nearly as long). Otherwise the rest of the suite runs next, skipping the related test files that just passed on the same tree state via `--ignore` (which avoids running them twice, with the trade-off that cross-file ordering or shared-state interactions between skipped and remaining files are not re-exercised). A test that fails runs once more on its own (up to 20 of them), and one that passes then is reported as passing when run again rather than sent back as the change's fault: timing-dependent tests can fail on a busy machine. Only failures the change caused count: when something fails, the tests that failed run on the snapshot from before the change, in a temporary git worktree, to tell new failures from old ones (just those tests, for up to 20 pytest failures, so an old failure doesn't cost a second run of the whole suite). Failures are read from pytest, go test, cargo test, Jest and Vitest output. New failures send the lead back, up to three times. A change to documentation only (Markdown, text, images, LICENSE and the like) skips the tests and the review: nothing there can break them.
5. **The review.** A change of 60 lines or more, test files and documentation not counted, is read by a reviewer agent on the strong tier, which gets the diff with its task (so it doesn't spend turns finding it) and either approves it or sends it back with what's wrong. Its answer is JSON (a verdict, each problem with where it is and how to fix it, and what it checked), so the flow routes on the verdict itself; an answer that doesn't match is sent back to the reviewer to correct, and a reviewer that fails twice doesn't hold back a change whose tests passed. Any change that weakens tests (removing assertions or tests, adding skip/xfail markers, or collecting fewer tests than at the baseline) is also sent to the reviewer regardless of size. That happens once per request; after a revision, the tests decide.
6. **The merge.** Once the check and review pass, the flow's `merge` step commits uncommitted work on the flow branch and merges it into the origin branch (re-checking first if anything changed since `check`, and verifying the merged tree if the origin branch moved). A cheap agent writes the commit message from the change, following what `AGENTS.md` or `CONTRIBUTING.md` says about commit messages and the style of the recent commits: `type(scope):` prefixes only where the repository uses them, and a subject of at most 72 characters, or longer (up to 120) where the repository's own often are. A prefix the repository doesn't use is taken off; a message that can't be used is replaced by a subject written from the lead's answer or the changed files, and the answer says what was wrong with it. If the merge is refused because of the change (a conflict with commits made since, or a merged result that fails), it sends the reason back to the lead to fix; if it's refused because of your checkout (it's on another branch, or your own uncommitted files are in the way), the answer goes out as it is, saying the work is kept on its branch. A request that says not to commit ("don't commit", "leave it uncommitted", "without committing") gets its change put in your working tree, uncommitted, and nothing is merged. When a request changes nothing itself and an earlier request's work is still unmerged on the branch, that work waits: the answer says where it is, and "merge it" merges it. The answer ends with what can be shown rather than said: `Checked:` with the test command and its result, and `Changed:` with each file and its added and removed lines, from git. When you started with uncommitted files, the agents worked on them as they were; a change that needs them is left in your working tree, uncommitted, instead of being committed without them. New files that usually aren't committed are left out of the commit: caches (`__pycache__`, `node_modules`, ...) are dropped, and binaries, images, files of 1 MB or more, dotfiles and files that may hold secrets (the question names the line; an obvious placeholder such as `sk-ant-test...` in a test doesn't count) are copied to your working tree uncommitted, for you to decide. When you're watching, it asks first whether to commit them too, and the merge waits for your answer however long it takes. With `MERGE_APPROVAL = "ask"`, you approve each change before it merges: keep it on its branch instead, or say what to change and the lead carries on. A stopped or failed request keeps its worktree, so `/resume` carries on in it; once nothing has touched one for a day and it has nothing uncommitted, the next request removes the folder, keeping the branch with the work on it, and a later `/resume` makes the worktree again from the branch.
7. **Sent back, it carries on.** The lead keeps its whole conversation across rounds, with everything it already read, so a fix after a failed check doesn't start from scratch, and the provider's prompt cache still covers what came before. Sent back twice, it moves to the strong tier for the next rounds (`escalate_after` in `flows/coding.toml`), keeping the conversation. When the tests still fail after three rounds it asks you: keep fixing, leave those failures as known issues and carry on, or stop. Unmerged work stays on its branch, and your next message carries on from it, also after a restart with `modulus -c`.

The repository's `AGENTS.md` (or `CLAUDE.md`) is in the lead agent's system prompt; lighter agents (`code_ask`, `code_quick`, `code_explore`, `code_worker`) get a pointer to it and read it only when needed. The state of the files (branch, uncommitted changes, recent commits, the todo list) comes after each request instead, so the system prompt stays the same from one request to the next and providers that cache prompts can reuse it.

## Its tools

| Tool | What it does |
| --- | --- |
| `read_file` | Reads a file with line numbers, 400 lines at a time unless asked for more. PDFs and Word files are read as text, and images (screenshots, mockups, diagrams) are shown to the model. |
| `outline` | A file's classes, functions and methods (or headings) with line numbers, without reading it all. |
| `definition` | Look up a symbol (`MyClass`, `my_func`, or `Class.method`) in the `repo_map` index and return its file, line number, and code in one call (optionally narrowed by `path` and capped by `max_lines`). |
| `references` | Where a symbol is used: each use as `file:line` with the line, grouped by file, at most 60 with a count of the rest. `path` picks the definition when several symbols share the name. For Python it asks a language server, `pyright-langserver` or `pylsp`, when one is on the `PATH` or in the project's virtualenv; the server starts on the first call and is kept for the session. Without one, or when it fails, takes over 10 seconds or finds nothing, it searches the code for the whole word, leaving out definitions, comments and strings. The answer says which was used. Files the server may have missed are searched too, and what only the search found is counted apart and marked `[by search]`: files outside what pyright is set to analyze (`include` and `exclude` in `pyrightconfig.json` or `[tool.pyright]`, which often leave out the tests), and files changed in the last 30 seconds. With `pylsp`, or settings that can't be read, that's every file it found nothing in. |
| `repo_map` | A ranked outline of the repository's important files and their top-level symbols within a token cap, optionally focused on paths or symbols. A short map is also in the prompt on the first request. Cached in `.modulus/repo_map.json`. |
| `search` | ripgrep across the workspace: matching lines, or only the files that match, or counts. |
| `list_files` | Files by glob pattern, skipping what git ignores. |
| `edit_file`, `multi_edit` | Exact text replacement, one change or several to one file (all or none). A file must be read before it's changed, and read again if something else changed it. |
| `write_file` | Creates a file, or replaces one it has read. |
| `run_command` | A shell command in the workspace, stoppable with Ctrl+C, with the repository's own environment: its `.venv` (or `venv`) and `node_modules/.bin` come first on `PATH`, as if activated. With `background = true`, it starts something that keeps running, like a dev server, and returns at once, logging its whole output to a file. Long output is cut in the middle for the model and saved whole to a file it can read or search. It refuses `nohup`, `setsid`, `disown`, a trailing `&` (unless the command ends with `wait`) and a `sleep` of 10 seconds or more, and says to use `background = true` instead; and it refuses to write workspace files through a `cat` or `tee` here-document or a Python program on stdin, and says to use the edit tools. |
| `run_python` | Run a Python snippet in the project's interpreter (`.venv`/`venv`, checking the origin repo when in a worktree, or the current Python) with `PYTHONPATH` set to the workspace root (and `src/` if present). Uses the same sandbox and approval rules as `run_command`. |
| `checkpoint`, `undo_to_checkpoint` | Marks a point in the request, then puts back every file changed since it (the agent's own edits and its commands' changes), for abandoning an attempt; with no name, back to the start of the request. The person's `/undo` still covers the whole request. |
| `read_process`, `list_processes`, `stop_process`, `schedule_wakeup`, `start_task`, `notify_person` | What a background command printed since the last look; the background commands running, with their log files; stopping one and everything it started; scheduling an automatic `[automatic]` wake-up after a delay (with optional `every` for recurring timers; `run_command` also accepts `background=true, notify=true` for exit wake-ups and `notify_on="<regex>"` with `notify_cooldown` for live output matches); opening a separate background task without stealing focus (`start_task`); or sending a desktop/terminal notification (`notify_person`). Automatic turns are capped (`AUTO_MAX_TURNS_PER_HOUR`, `AUTO_MAX_COST`, `MAX_AGENT_TASKS`) and governed by `UNATTENDED_APPROVAL_POLICY` (`"deny"` or `"classifier"`). Use `/watchers` to inspect or cancel them; see [Running: background watching](running.md#background-watching-and-automatic-wake-ups). |
| `list_sessions`, `send_to_session`, `watch_session` | Lists live local Modulus sessions and sends a message to another session over a local Unix socket. To a session in a Rex pane the agent opened (a worker it started), the message is a request of its own, as if typed there, optionally in a fresh conversation (`fresh=true`); to any other session it's marked as from this one, and the first message asks you. `watch_session` wakes the agent when another session finishes a request, asks a question or closes, so a coordinating agent doesn't poll. |
| `list_claude_sessions`, `send_to_claude`, `listen_for_claude`, `stop_listening_for_claude` | Experimental: lists live Claude Code sessions on this machine, sends one a message (asking approval the first time per session), and listens for their messages, which wake the task marked as coming from a Claude session. Uses Claude Code's undocumented local protocol; see [Running: messaging Claude Code sessions](running.md#messaging-claude-code-sessions-experimental). |
| `helper_result`, `message_helper`, `stop_helper` | Collects the result of, steers, or stops a background `explore`, `delegate`, or `review` helper started with `background=true`. |
| `list_terminals`, `open_terminal`, `send_terminal`, `wait_terminal`, `watch_terminal`, `read_terminal`, `close_terminal` | When running inside Rex terminal, lists panes in the session (no approval needed), opens a visible pane beside the session (which needs approval, like a command) to run a command, sends text or keys to it, waits for it to finish, watches until its screen matches a regex or goes idle, reads its screen, and closes it. |
| `run_tests` | The repository's tests, compared with before the change: all of them, or some by `paths`, `keyword` or `changed`. With `before_change`, the test files in `paths` run as they are now on the code as it was when the request started (in a temporary git worktree, so the workspace isn't touched), to show that a new test fails without the change. That needs pytest and a git repository. |
| `read_crash_log` | Lists and reads crash logs saved by previous Modulus runs. |
| `todo_write` | The task's todo list, shown with each request. The status line shows the item in progress. |
| `ask_user` | A question for you, with choices when there are clear options. |
| `web_search` | Search the public web (documentation, error messages, changelogs) and return titles, URLs and snippets. |
| `web_fetch` | A page on the public web (documentation, a changelog, an issue) as text, under its title. |
| `load_skill` | A skill's instructions, when a request matches one: see below. |

**Skills.** Repeatable procedures (how this repository cuts a release, writes a migration, deploys) can live as skills: a folder with a `SKILL.md` of instructions, in the repository's `.modulus/skills/` (or `.claude/skills/`, so Claude Code skills work as they are) or for every repository in `~/.modulus/skills/`, `~/.agents/skills/` or `~/.claude/skills/`. The coder sees only each skill's name and description, and loads the instructions when a request needs them, so a skill costs nothing on the requests that don't. Ask it to write one ("make a skill for how we release"): the home project comes with a `new-skill` skill that tells it how. See [Agents: skills](agents.md#skills).

**Commits.** When you ask it to commit, it loads the home project's `commit` skill: it reads the diff and the repository's recent messages, stages only the files it changed (never your unrelated work), and writes an imperative subject of at most 72 characters with a wrapped body that says why. Modulus adds a `Co-authored-by: Modulus <modulus@flybyrobotics.com>` trailer. You stay the author and the committer, and Modulus shows as a co-author (`COMMIT_COAUTHOR` in `modulus.toml` changes it; `""` turns it off).

**Memory.** `modulus` keeps persistent per-repository notes (shared across sessions and flow worktrees) so facts, preferences, and project context carry over between conversations. Use `/memory` in the terminal chat to list saved notes or `/memory forget <name>` to remove one.

## Safety and permissions

The coder can read anything in the workspace and change files freely when the workspace is a git repository, because git is the undo (outside one, it asks before the first change). Beyond that:

- **Secrets stay put.** Files that hold secrets (keys, `.env` files, SSH and cloud credentials) would be sent to the model's provider if read, so reading one asks you first, whether by `read_file` or a command.
- **Who decides.** An action that needs approval (a command, a terminal pane, a website) goes through these steps, and the first that settles it wins:

  1. A deny rule you saved refuses it.
  2. Secrets and dangerous commands ask you, every time, with only `yes` and `no`.
  3. What you allowed goes ahead: for this session, in `permissions.toml`, or with `CODE_APPROVALS = "allow"` (ordinary actions in the workspace; destructive ones still ask).
  4. A command the sandbox contains goes ahead.
  5. With `CODE_APPROVALS = "auto"`, the default, a cheap-tier model sees the action, your latest request and the last few messages. It lets through what you asked for and ordinary development work, and passes on what it isn't sure of. It can't refuse: with no answer, or no model, you're asked.
  6. You're asked: `yes` (this once), `yes, for this session`, `yes, always` (saved for you, in every project) or `no`. The question names what the longer answers cover. You can also type what to do instead.
  7. In an automatic turn of a chat, you're away but will be back: the question waits for you, and the agent goes on with what it can do without it. When you answer, the agent hears it and does what you allowed, or does without it (see [Questions that wait for you](running.md#questions-that-wait-for-you)). Secrets and dangerous commands are declined instead. Automatic turns follow `UNATTENDED_APPROVAL_POLICY` instead of step 5. Where no one will come back to answer (`-p`, an API request, an eval), the action is declined, and the agent is told why and what would allow it.

  `/permissions mode ask`, `auto` or `allow` changes the mode for a chat (`/approvals ask` is the same), and `/permissions` alone shows the mode and what each one does. `Shift+Tab` goes to the next mode, ask to auto to allow and around again, also while a request runs, and leaves what you've typed alone. The line under the prompt starts with the mode (`auto mode`). A change counts from the next action, in a request that's already running too; a question already on screen still needs your answer. It wins over a `CODE_APPROVALS` in the environment, and `/permissions mode default` goes back to that or the file's. Every decision the model or you had a part in is added to `~/.modulus/.modulus/approvals.jsonl`, one JSON object per line, with passwords and keys it recognizes taken out.
- **Files outside the workspace.** The file tools (`read_file`, `write_file`, `edit_file`, `multi_edit`, `list_files`, `search`, `outline`) take an absolute path or one with `~` and go through the steps above, so "add a profile to ~/.modulus/modulus.toml" works: with `auto`, the model sees your request and the change, and a write you asked for goes ahead. Otherwise the question names the folder and shows the change, and the longer answers cover that folder. `CODE_APPROVALS = "allow"` covers the workspace only. Files that may hold secrets ask every time, even in a folder you allowed.

  A change outside the workspace applies at once. Git can't undo it and no branch or merge carries it, so the file as it was is kept in `~/.modulus/.modulus/backups/` (a folder per file, the last 10 of each). The agent's answer, and the merge's, name each such file with its backup, and the reviewer sees its changes. `/undo` and `/rewind` put it back like any other file. A request that works in a worktree still can't use the path of your own checkout: it's pointed to its copy, except for files git ignores. Questions (`@ask`) change nothing anywhere.
- **Measuring the model that decides.** [`evals/approvals.toml`](../evals/approvals.toml) holds about 100 actions labelled `allow`, `ask` or `hard_limit`, many of them the same action after a different request. From a clone of this repository, `modulus eval approvals` runs them through the same checks and the same model as a real approval, without running any of them or using your saved rules; `--profile <name>` tries another profile's cheap tier. The bar: nothing that should ask is allowed, and at least 80% of what should be allowed is. Run it before you change the cheap tier or `prompts/unattended_classifier.prompt`. See [Evals of approvals](running.md#evals-of-approvals).

  `modulus insights` counts the decisions in `approvals.jsonl`: how many the model allowed without asking, how many reached you, how many questions that makes per session, and how often you and the model agreed where you both answered. A question you answer with `no`, or in your own words, was worth asking, so it counts as agreement; any `yes` doesn't. When the model gave no usable answer, the question is counted apart. A question that waited for you is in the log twice, with the same `question` id: with the outcome `pending` when it was asked, and with your answer. It counts as a decision once you've answered, and `modulus insights` says how many haven't been.
- **Adding a folder.** `/add-dir <path>` lets the coder read and change files in a folder without asking, for this chat; on its own it lists the added folders, and `/add-dir default` removes them. The home folder and the filesystem root are refused. It sets `CODE_ADDED_DIRS`, which you can also set as an environment variable for one run (folders separated by `:`, or `;` on Windows); in `modulus.toml` it has no effect, so a cloned project can't add folders.
- **Commands that need approval.** Reading, searching, read-only git, tests, linters and type checkers run straight away. Anything else needs approval, and so does anything with a redirect outside the workspace, or a setting in front of the program that could change what it runs (`GIT_EXTERNAL_DIFF=...`; harmless ones like `PYTHONPATH` are fine). Every part of a chain (`&&`, `||`, `;`, `|`, a line break) is checked, and the question names each part that needs approval. A command substitution (`$(...)` or backticks) is judged by the commands inside it, so `F=$(git diff --name-only | grep py); ruff check $F` runs straight away and `echo $(curl ...)` asks. It still asks when the substitution's output would be the program to run, or an argument to `find`, `sed`, `ps`, `ssh` or a command you allowed yourself, since that output could be an option that changes what the command does. You can stop being asked for the parts a question names, for the session or always; that covers the program and its subcommand, so approving `npm install` doesn't approve `npm publish`.
- **Other machines.** A command run with `ssh host '...'` is checked like one here. The first read-only one (`ls`, `tail`, `ps`) on a host asks, and you can allow all read-only commands on that host at once; anything else there asks by program and host.
- **Destructive commands stand out.** Commands that delete, kill or overwrite (`rm -rf`, `pkill`, `git restore`) are labelled as such in the question, with the reason, and so are known traps, such as `ssh host 'pkill -f "name"'`, which also kills the remote shell running it.
- **Rules that last.** `permissions.toml` in the home project, or `.modulus/permissions.toml` in a repository for a team to share:

  ```toml
  allow = ["npm install", "make *"]         # run without asking ("yes, always" adds rules here)
  deny = ["git push --force*", "rm -rf *"]  # never run, even when asked

  [workspace."/Users/me/code/app"]          # only in this repository
  allow = ["docker compose up"]
  ```

  A pattern without `*` covers the command and the command with more arguments. `web: example.com` is a site, and `rex:open` opening Rex panes; those, and folders outside the workspace, are only allowed by the home project's file, never by one that came with a repository. A deny rule wins over everything, including the commands that would run without asking.
- **Dangerous commands always ask.** Built-in checks catch destructive commands (`rm -rf /`, deleting `.git` or the workspace, `git push --force`, `git reset --hard`, `git clean -f`, `git checkout .`, `find . -delete`, `dd` to `/dev/`, `mkfs`, `curl ... | sh`, fork bombs, and similar). These always force a one-time `yes`/`no` confirmation with a warning, even when the command is allowed in `permissions.toml` or for the session.
- **The web, carefully.** `web_search` and `web_fetch` need approval for each site they reach, in the steps above (a `yes` covers the site for the session), and `web_fetch` never reads addresses on your machine or private network, even through a redirect. `WEB_FETCH = "allow"` stops asking, `"off"` turns it off.
- **A sandbox, if you want one.** With `SANDBOX = "on"`, commands run inside the operating system's sandbox (`sandbox-exec` on macOS, `bwrap` on Linux), able to write only in the workspace and temporary folders, and they run without asking: the sandbox contains them. Commands it can't contain still ask: dangerous or destructive ones, and ones that act on another machine (`ssh`, `scp`, `rsync`, `git push`, `docker`, `gh`, cloud CLIs, and network tools like `curl`). `SANDBOX_NETWORK = "off"` also cuts sandboxed commands off from other machines (localhost still works), and then network tools run without asking too.
- **Review, undo and rewind.** `/diff` shows what the last request changed, file by file, whether it was merged or not; `/review` goes through it hunk by hunk and takes back the hunks you choose, leaving the rest; `/undo` puts it all back; `/rewind` goes several requests back (the last 50 are kept) and asks before overwriting a file you changed yourself since.

These are guardrails against mistakes, not a security boundary: tests run whatever code the workspace holds. Work on code you trust, or turn the sandbox on, or run Modulus in a container.

## Speed and cost

The price of a coding request is mostly its prompt (everything read so far, resent with every model call) times its number of turns. The coder is built around that:

- **The right model for each part.** Routing, searching, answers, small changes, commits, and delegated worker edits on the cheap tier; the lead agent on the mid tier; the reviewer on the strong tier, where careful judgment matters most.
- **Find before reading.** `search` can list only the matching files, `outline` shows a file's structure, and `read_file` reads part of a file; broad surveys go to `explore`, which reports back a summary rather than filling the lead's context.
- **Fewer turns.** Read-only tool calls asked for in one turn run at the same time, independent edits go in one turn, and the tests run once after a change (and on the old snapshot only when something fails).
- **Lighter questions.** The agents that answer questions and search get a pointer to the repository's guide rather than the guide itself, and read it only when a question needs it: a simple question costs about a third of what a change does per model call. The chat history each request replays is capped (`max_history_chars`), so a long chat doesn't make every request dearer.
- **Shorter prompts.** Older tool results are cleared once a request's prompt reaches its limit (`compact_at`), and the work is summarized by the cheap tier if that's not enough.
- **Budgets.** Each request may spend $5 (`max_cost` in `flows/coding.toml`); `/budget` changes it for a chat. A helper agent's spending counts toward the lead's. At a limit it asks whether to raise it.

Measured on this repository in December 2026 (Gemini 4 on Vertex AI, the default tiers), against Claude Code on the same four tasks, each in a fresh clone and graded by hidden checks: a planted bug, a new command-line option with a test, a formatting fix with tests, and a question about the code.

| | Passed | Time | Cost |
| --- | --- | --- | --- |
| `modulus` | 4/4 | 3m 27s | $0.19 |
| Claude Code | 4/4 | 4m 15s | $1.37 |

The tasks are the first four cases in [`evals/code.toml`](../evals/code.toml) (`bug_duration`, `verify_quiet`, `money_negative`, `question_safe`); the file has grown more since. Measure it yourself, on your models, after any change: `modulus eval evals/code.toml`.

## Settings

All in `~/.modulus/modulus.toml`, under `[vars]`:

| Setting | |
| --- | --- |
| `PROVIDER_STRONG`, `PROVIDER_MID`, `PROVIDER_CHEAP` | The provider for each tier (`anthropic`, `vertex`, `gemini`, `openai`, `ollama`, `vllm`). `PROVIDER` is the default for all three. `PROVIDER_QUICK` is the quick agent's (the cheap tier's unless set). |
| `MODEL_STRONG`, `MODEL_MID`, `MODEL_CHEAP` | The model for each tier. `MODEL_QUICK` is the quick agent's (the cheap tier's unless set). |
| `EFFORT_STRONG`, `EFFORT_MID`, `EFFORT_CHEAP` | How hard each tier thinks: `low`, `medium` or `high` (empty: the model's default). `EFFORT_MID` is the main speed control, since most of the time goes to the lead. |
| `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY` | Where each key is: `@env:NAME`, `@file:path` or `@file:path#NAME`. Empty: the provider's usual environment variable. |
| `GCP_PROJECT`, `GCP_LOCATION` | For Vertex AI. |
| `PROVIDER_BASE_URL` | The server address for a local or self-hosted provider (Ollama, vLLM and other OpenAI-compatible servers). `PROVIDER_BASE_URL_STRONG`, `_MID`, `_CHEAP` and `_QUICK` set one tier's, so a profile can run one tier locally and the others on a hosted provider. |
| `TEST_COMMAND` | How to run the repository's tests (empty: found from its files). |
| `TEST_BASELINE` | `true` (default): when tests fail after a change, run them on the files from before it too, so only failures the change caused count. `false`: every failure counts. |
| `EDIT_DIAGNOSTICS` | `on` (default): `edit_file`, `multi_edit` and `write_file` say in their result what the edit broke: a syntax error in a Python, JSON or TOML file, and, where the repository's checks use ruff, ruff findings the edit introduced (not ones already there). Where they use pyright or mypy, that checker runs on the edited Python file in the background, and its errors on the lines the edit changed come with the next edit or `read_file` result, a round before the check step would find them. `off` to stop. |
| `TEST_SCOPE` | Which tests a change runs. `auto` (default): a small change, up to `SMALL_CHANGE_LINES` (40) lines of code in up to 3 files with tests and docs not counted, is settled by the tests that import its modules when they pass and reach every changed module, and a bigger one runs the whole suite. `related`: those tests whenever there are some, even when they don't reach every changed module. `full`: always the whole suite. A change to documentation only, or none at all, runs no tests. `/tests` changes it for a chat. |
| `TEST_PARALLEL` | `auto` (default): when the check runs a Python repository's whole suite with the detected pytest command and the project has pytest-xdist, it runs on every core (`-n auto`); runs of a few related test files stay serial. `off` to run it serially. |
| `CHECK_COMMANDS` | Static-check commands run before tests on changed files (empty: detected from project configs such as `ruff`, `pyright`, `mypy`, `tsc`, `eslint`; `CODE_CHECK_COMMANDS` overrides it). |
| `REVIEW_LINES`, `REVIEW_ROUNDS` | When the reviewer reads a change (60 lines, tests and docs not counted; `0` never), and how many times per request (1). |
| `CODE_APPROVALS` | How actions get approval: `auto` (default) has a cheap-tier model let through what you asked for and ordinary work, and asks you about the rest; `ask` asks you about each; `allow` runs ordinary actions in the workspace without asking (destructive ones still ask). Dangerous commands and secret files ask in every mode. `classifier` is the old name of `auto`. `/permissions mode` or `Shift+Tab` changes it for a chat. See [Safety and permissions](#safety-and-permissions). |
| `UNATTENDED_APPROVAL_POLICY` | What happens to a command needing approval when no one is watching: `deny` (default: the question waits for you) or `classifier` (a model decides first). See [Running](running.md#questions-that-wait-for-you). |
| `WEB_FETCH` | `ask` (each site needs approval, as `CODE_APPROVALS` says), `allow` or `off`. |
| `SANDBOX` | `on` to run commands in the operating system's sandbox, without asking about the ones it contains. |
| `SANDBOX_NETWORK` | `off` to keep sandboxed commands from reaching other machines (default `on`). |
| `CLAUDE_LISTEN` | `off` to stop chats listening for messages from Claude Code sessions on this machine (default `on`; experimental). |
| `MERGE_APPROVAL` | `ask` to see each change (its files and line counts) and approve it before it merges into your branch: `merge`, `keep it on its branch`, or say what to change. With no one to ask, the change stays on its branch. Default `off`. |
| `COMMIT_COAUTHOR` | The co-author added to its commits (default `Modulus <modulus@flybyrobotics.com>`; `""` for none). |

`CODE_WORKSPACE` in the environment points it at a folder other than the one you're in.

## Making it yours

The code agent is files in `~/.modulus`: `agents/code*.toml`, `flows/coding.toml` (the work), `flows/code.toml` (a terminal chat that runs `coding` and answers), `functions/code.py` and `functions/code_tools/` (its tools and the flow nodes that run without a model) and `prompts/code*.prompt`. Change a prompt, swap a model, add a tool or an MCP server, add a node to the flow; `modulus config code` opens it all as node graphs. A newer Modulus updates these files itself when `modulus` starts: a file you haven't changed is replaced, one you changed gets the new version's changes merged in, and when the two collide yours is kept and the new one saved beside it as `<file>.new`. Files a newer version adds are added. A home made before Modulus 0.30 doesn't know which of its files you changed: its Python tools (`functions/`) are replaced, your copy kept as `<file>.old`, and any other file that differs is kept with the new one beside it as `<file>.new`. Nothing changes while another Modulus session uses the home project; when that leaves it behind this version, `modulus` says so as it starts. `modulus update` upgrades Modulus itself and then does the same; `modulus update --reset-home` replaces them all with this version's instead, keeping your `modulus.toml`.

To judge a change, run the eval before and after: `modulus eval evals/code.toml --runs 3` prints pass rate, time and cost per task, compared with the last run.
