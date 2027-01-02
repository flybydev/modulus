# The coding agent

`modulus run code` is a coding agent for the repository you start it in, and the coder that the default chat, [`modulus`](modulus.md), escalates larger changes to.
It reads and searches the code, plans, edits files, runs commands and tests, checks its own work, and reports what it did, in a terminal chat with a live view of every step.
It's built to be fast and cheap without cutting corners: several agents share the work, each on the cheapest model that does its part well, and the test suite, not the model's opinion, decides when a change is done.

It's also an ordinary Modulus application.
It's the `code` flow in your home project; its agents, flow, prompts and tools are files in `~/.modulus` you can read and change; and a test in this repository checks that nothing outside the home template knows it exists.
Everything below is built from the features described in the other guides, so a coding agent of your own, or a very different agent, can be built the same way.

## Using it

```bash
cd ~/code/my-project
modulus run code                               # chat with the coding agent about this repository
modulus run code -m "fix the flaky auth test"  # open the chat and start it with this message (--message)
modulus start "fix the flaky auth test"        # the same chat in the background, without a terminal (modulus stop ends it)
modulus run code --continue                    # carry on the last conversation in this folder (-c)
modulus run code --resume <session_id>         # resume a specific conversation by ID (-r)
modulus run code -p "fix the flaky auth test"           # one request, then print the answer and exit
git diff | modulus run code -p "review this change"     # text piped in is added to the request
modulus run code -p "..." --output-format json --max-cost 1    # the answer with its cost, run id and trace
modulus --setup                                # ask the setup questions again
```

Plain `modulus` takes the same options and opens [its own chat](modulus.md), which has the commands and settings below too.
In a folder with a `modulus.toml` of its own, `modulus run code` looks for the flow there: use `modulus --project ~/.modulus run code`.

Type a request at the `>` prompt.
As it works you see each step, each tool call (why it's made, in plain words, then the call itself, dim) with the start of what came back, and every edit as a diff with line numbers (added lines on green, removed on red).
The status line shows what's happening in words (`coder · Check the fix  42s`, `coder · Check the merge result · waiting for its model  14s`: the todo item in progress or the last call's purpose, and how long this tool or model call has taken) with the latest line of a long command's output, and the time, tokens and cost so far.
Ctrl+C stops it at once, including any command it's running and everything that command started.

A request can start with a word that decides who handles it:

| Prefix | What happens |
| --- | --- |
| *(none)* | A cheap triage agent picks the route, and says how sure it is. Anything it's unsure of goes to the lead agent. |
| `@ask` | A question about the code: answered by an agent that reads but never changes anything. When it takes running something (the tests, say) or a small change, it asks whether to hand the request over to the quick agent. |
| `@quick` | A small, fully specified change: made by a fast agent, handed to the lead if its change breaks tests or the job turns out not to be small. |
| `@task` (or `@deep`) | Straight to the lead agent. |
| `@plan` | The lead explores without changing anything, writes a plan, and asks you to approve it. No file can change until you do. Asked for changes, it revises the plan and asks again. `/plan` shows the approved plan for as long as its steps are under way, also after a resume. |

In the chat:

| Command | |
| --- | --- |
| `/rewind` | Go back to an earlier request of the focused task: pick it, then take back the conversation, the files, or both. |
| `/undo` | Take back the last request: the files it changed are put back as they were before it, files it created are deleted, and the agents forget the exchange. |
| `/pr` | Push the work's branch and open a GitHub pull request with the merge's check results and cost in its body, or update the open one. It asks before pushing, and never merges (see [`/pr`](cli.md#pr-in-the-chat)). |
| `/permissions mode` | How actions get approval in this chat: `ask`, `auto` or `allow` (see [Safety and permissions](#safety-and-permissions)). `Shift+Tab` cycles them, and the line under the prompt shows the current one. `/approvals` is the same. |
| `/budget 5` | What each reply may cost, in dollars (`/budget session 20` caps the whole chat, `/budget off` removes both caps, the flow's own `max_cost` included, and `/budget default` brings back the flow's). |
| `/cost` | What this chat has cost so far, by agent, with tokens in and out. |
| `/usage` | How much of your Claude plan is used (this session, this week) and when it resets, then this chat's tokens and cost. |
| `/trace` | Every step of the last reply: inputs, tool calls and results, warnings, whole answers, routes. |
| `/runs`, `/resume` | Requests that were stopped or failed part way, and carrying one on from where it stopped. |
| `/task` | Work on several identical tasks in one chat, each with its own conversation, transcript, approvals, and follow-ups. Start one with `/task new [title]` or `/parallel <prompt>`, and switch with `Alt+Left`/`Alt+Right`, `Down` then `Enter`, or `/task <n>`. |
| `/parallel` | List all tasks (`/parallel`), start a new task immediately (`/parallel <prompt>`), focus one (`/parallel #id`), stop one (`/parallel stop #id`), or dismiss finished ones (`/parallel clear`). |
| `/hooks` | List lifecycle hooks (`hooks.toml`, `.modulus/hooks.toml`), their source and whether they are approved; see [docs/agents.md](agents.md#lifecycle-hooks). |
| `/connect` | Add, test and remove MCP servers for the coder. It asks you before the first use of each of their tools, also with `CODE_APPROVALS = "allow"`; the agents it hands work to don't get them. See [Connections](agents.md#connections-mcp-servers-added-from-the-chat). |
| `/watchers` | List background notify watchers and scheduled wake-ups (`/watchers stop <id>` or `/watchers stop all`), and the questions automatic turns left for you (`/watchers ask` to answer them). |
| `/btw` | Ask a quick side question without disturbing the main conversation. |
| `/plan` | The whole plan of the task: the text of a plan you approved (`@plan`), and every step. See [The plan](running.md#the-plan). |
| `/image` | Attach the clipboard image to your next message, or `/image <path>` to attach a file. Ctrl+V does the same in the prompt; `@image.png` or a pasted image path also attach. |
| `/dashboard` | Open a fullscreen TUI dashboard showing machine telemetry, models/costs, and active tasks. |
| `/sessions` | List, switch, rename, or delete saved sessions. |
| `/compact` | Shorten the conversation history on demand. |
| `/thinking` | Toggle showing the models' thinking in full (default) or only how long they thought. |
| `/new` | Start a new conversation for the focused task. |

To follow or drive a running chat from a second terminal on the same machine, run `modulus attach` (pick a session, or pass its id or prefix).
You can send requests and answer questions and approvals; ctrl+c detaches and the session keeps going.
`modulus attach --read-only` only watches.
A program can do the same without a terminal: `modulus events` prints the session's events as JSON lines, and `modulus answer <session> <question id> <answer>` answers a question by its id.
For coding agents, `modulus guide` prints how to use all of this, and `modulus guide --install-claude` installs a Claude Code skill that reads it.

The conversation, its tasks, and pending watchers or timers are kept on disk for a week, so `--continue` and `--resume` bring them back, even after a restart.
With `-p`, nobody is there to approve commands, so commands that would ask you aren't run (the agent is told why, and what would allow them), and a `@plan` request answers with its plan.

## First run

The first time, `modulus` asks a few questions, and writes the answers to `~/.modulus/modulus.toml`, where you can change them later:

- **Providers**: one or several of Anthropic, Gemini on Vertex AI (your Google Cloud sign-in, no key), the Gemini API, OpenAI, Claude Code on this machine (your Claude subscription, signed in with `claude /login`, no key), and models on your own machine: Ollama, or any OpenAI-compatible server such as vLLM, LM Studio or llama.cpp, whose models the setup lists for you to pick.
  Each tier can use a different one: the lead on Claude and the searching on Gemini, say.
- **Keys**: where each key is, never the key itself.
  Point it at an environment variable or a file you already have (a key file, or one variable in a `.env` file), or type the key once, hidden, and it's saved to `~/.modulus/.secrets/`, readable only by you.
  Each key is checked by listing the provider's models, which costs nothing, and is sent only to its provider.
- **Models**: one for each tier, with a suggestion for each provider.
- **Speed and care**: how hard each tier thinks before it acts.

## How it works

Each request goes through the coder's flow (`flows/coding.toml` in your home project):

```
request ─▶ rules ─▶ triage ─▶ route ─┬─▶ ask ─────────────────────────────────────▶ answer
           (prefix)  (cheap)         │    │ (you said yes to a hand-over)
                                     │    ▼
                                     └─▶ baseline ─┬─▶ quick ◀─▶ check ─┬─▶ answer
                                         (snapshot) │          (once)    ├─▶ review (large, or tests changed)
                                                    │                    └─▶ lead (still fails)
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

1. **Routing.**
   A prefix settles the route without a model.
   Otherwise the triage agent, on the cheap tier, answers with a route and a confidence, as JSON checked against a schema (an answer that doesn't match is sent back to it); an unclear or unsure answer goes to the lead.
   A routing mistake costs a little money rather than a wrong answer.
   Routing and questions (`ask`) work in your checkout, without waiting for a worktree: the ask agent has no tools that edit, and its `run_command` runs only commands that read (no tests, scripts or redirects), whatever you've approved before or set in `CODE_APPROVALS` or `SANDBOX`.
   When a question turns out to take more, such as running the tests or a small change, the ask agent says in one line what would be run or changed and asks you whether to hand it over.
   On your yes, the same request goes on as a quick one, in a worktree and with what the ask agent found, and the transcript says so (`ask hands over to quick: run the tests`).
   On a no, it answers from reading and says what it couldn't check.
   Only your yes to that question hands a request over, never something the agent wrote or read.
   With no one to ask (`-p`, an API request), it answers from reading and says to send the request with `@quick`; in an automatic turn of a chat the question waits for you, like others.
   When an earlier request in the conversation left unmerged work, a question is answered in a worktree with that work, so it can be about it.
   For questions such as "why did you do it this way?", the ask agent gets what the agent that made the conversation's last change said in each round (shortened to about 6,000 characters in all) with the commit or branch, not the whole conversation in which it was built.
   That is kept in `.modulus/last-change/` in the home project, until nothing has changed it for 30 days.
   Questions about where the project stands or what to work on next are questions too.
   Each chat session also has a folder of its own, kept from one request to the next (a worktree is made again for each), where its agents read and write without asking: the workspace notes name it, and a coordinating agent keeps its briefs and log there.
   Markdown notes git ignores, such as a roadmap kept out of the repository, are named to every agent (search and `list_files` skip ignored files, and a worktree doesn't have them), and the agents can read them in your checkout, with everything else git ignores there.
   For a file git tracks they're pointed to the worktree's own copy.
2. **Baseline.**
   Every other route gets its own git worktree and branch, made at this point from your checkout as it is, uncommitted files included.
   Before a change, the state of the files is recorded with a git snapshot, without touching anything.
   The tests aren't run yet.
3. **The work.**
   The lead agent (or the quick agent, on a cheaper model, for a change the request specifies clearly, in up to about three files besides tests and docs) reads before it changes anything, and keeps a todo list for longer work.
   A lead that reaches its limit of 80 rounds of tool calls with work open goes on by itself, twice at most and with up to 80 more each time, and the chat says so (`continue_at_limit` in `agents/code.toml`).
   When the quick agent runs out of its 30, the lead takes over with the change so far.
   When a quick change fails its check, the quick agent gets it back once to fix it: most of these are slips, and a lead starts from nothing on a model that costs several times as much.
   What still fails goes to the lead.
   So does one that passes with 5 lines of code or more changed and no test: it's asked for one, or for why there can't be any.
   A quick change that passes but is as large as `REVIEW_LINES`, touches more than three files of code, or changes what tests check, goes to the reviewer as the lead's would.
   Both hand work to helpers:
   - `explore`, on the cheap tier: searches and surveys across many files, reported back with file and line references.
     Several run at the same time when the lead asks for them in one turn.
   - `delegate`: a well-specified change, made by a cheaper agent that can edit and run commands.
   - `review`: a second opinion on the change so far.
4. **The check.**
   Before running tests, configured or detected static checks (`ruff`, `pyright`, `mypy`, `tsc`, `eslint`) run on the changed files—in parallel when all checks are read-only—and are cached per working-tree state.
   Only findings the change caused count: when there are some, the same checks run once on the files from before the change, in a temporary git worktree, to tell which are new.
   Nothing is checked before the agent starts, except where the flow works in your folder itself instead of a worktree.
   Then the tests the change can affect run first (for pytest): `test_<module>.py` (and `test_<parent>.py` for nested packages) in `tests/` or any folder under it for each changed module, the one whose folders match the module's first, and every test file that imports a changed module, directly or through other modules, read from the repository's import graph.
   What each file imports is kept by its content in `~/.modulus/.modulus/python-imports/` (under `$MODULUS_HOME` when that's set), so a request reads only the files that are new since the last one; you can delete that folder at any time.
   Tests that read a data file (golden files, snapshots) count too, when the file has a text the change removed or rewrote, in code or in a settings or prompt file (`.toml`, `.json`, `.yaml`, `.prompt`), or the quoted name of a function or class whose parameters changed.
   A change that breaks them goes back in seconds.
   When a merge follows, that is all the check runs, whatever the change's size: the whole suite runs once, at the merge, on what lands.
   The check's run is then a quick first look: up to 20 test functions that read such a data file (the ones that name it, or their whole test file), the changed test files, then the tests nearest to the changed modules, up to a tenth of the suite's test functions (or 100 of them, in a small suite).
   It stops after 2 minutes.
   The result says how many of the test files the change can affect weren't run, and, for a run that was stopped, what passed and failed until then: a new failure goes back at once, and the merge's run decides the rest.
   Once a first look has passed, the check of a revision (after the review, say) runs only the test files added or changed since, with the same limit, and none when there are none; the static checks run as always.
   The answer then gives the first look's pass as one from before the revision.
   After a first look, a revision's tests or a merge's run that didn't pass, the next check takes a first look again.
   The test files in `RULE_TESTS` run with each of these, whatever changed.
   More than three test files, or 50 test functions, run on up to four cores where the project has pytest-xdist, fewer when [other test runs](#test-runs-share-the-cores) have them.
   For a small change, or any change on the quick route, all its related tests run, and their passing settles it: it lands without a run of the whole suite unless your branch moved meanwhile, and the answer says the whole suite wasn't run (see `TEST_SCOPE`).
   Such a run gets more time when it has fewer than its four cores (4 minutes on two, 6 on one).
   Stopped at its limit, it settles nothing: the whole suite then runs at the merge.
   When pytest ends without saying which test failed, the answer has the last lines it printed.
   A change isn't small when the graph can't vouch for it: a changed module no test imports (code loaded by path, or untested), a `conftest.py`, code other than Python, or more than 40 test files reached.
   When the check finds no tests for a change, or the test command isn't pytest, it runs none and the merge's full run decides.
   Where no merge follows, the check runs the whole suite itself, for any change that isn't small: when the flow works in the folder itself, when the request says not to commit, and with `MERGE_APPROVAL = "ask"`, so you know the result when you decide.
   There, the related tests run first, then the rest of the suite, skipping the related test files that just passed on the same tree state via `--ignore` (which avoids running them twice, with the trade-off that cross-file ordering or shared-state interactions between skipped and remaining files are not re-exercised).
   A test that fails runs once more on its own (up to 20 of them), and one that passes then is reported as passing when run again rather than sent back as the change's fault: timing-dependent tests can fail on a busy machine.
   Only failures the change caused count: when something fails, the tests that failed run on the snapshot from before the change, in a temporary git worktree, to tell new failures from old ones (just those tests, for up to 20 pytest failures, so an old failure doesn't cost a second run of the whole suite).
   Failures are read from pytest, go test, cargo test, Jest and Vitest output.
   New failures send the lead back, up to three times.
   A change to documentation only (Markdown, text, images, LICENSE and the like) skips the tests and the review: nothing there can break them.
5. **The review.**
   A change of 60 lines or more, test files and documentation not counted, is read by a reviewer agent on the strong tier, which gets the diff with its task (so it doesn't spend turns finding it) and either approves it or sends it back with what's wrong.
   Its answer is JSON (a verdict, each problem with where it is and how to fix it, and what it checked), so the flow routes on the verdict itself; an answer that doesn't match is sent back to the reviewer to correct, and a reviewer that fails twice doesn't hold back a change whose tests passed.
   Any change that weakens tests (removing assertions or tests, adding skip/xfail markers, or collecting fewer tests than at the baseline) is also sent to the reviewer regardless of size.
   That happens once per request; after a revision, the tests decide.
   The reviewer has 12 rounds of tool calls, and one more for each 100 changed lines, up to 30.
   It names the changed files it didn't get to read: when it approves the change anyway, the chat lists them.
6. **The merge.**
   Once the check and review pass, the flow's `merge` step commits uncommitted work on the flow branch and merges it into the origin branch (re-checking first if anything changed since `check`, and verifying the merged tree if the origin branch moved).
   The whole suite runs once here, on the merged tree, also when the origin branch didn't move, unless the check settled the change: a small one, one to documentation only, or one whose full run at the check passed on exactly the files being merged (not when new files were left out of the commit, or a commit hook changed some).
   What fails goes back to the lead.
   (In a worker's session the merge is queued instead, and goes on after the request: see [Coordinating workers](#coordinating-workers).)
   With pytest, only the tests that failed then run again, by name: first on the origin branch, where one that fails too is an old failure, then on the merged tree, where one that passes this time is flaky.
   Neither stops the merge, and the answer names the flaky ones; only a test that fails again on the merged tree and not on the origin branch does.
   Without test names to run again (another test runner, or a run that stopped before every test ran), the whole suite runs on the origin branch to compare.
   The branch's commits land as they are, unless the origin branch was merged into it on the way (`update_branch`, or `git merge main`): then its net change lands as one commit, with the message of the branch's own work (the first commit's, with the others' subjects listed) rather than the merge commit's.
   Work that is on the origin branch already, because it landed another way, ends as merged, with nothing added.
   Your repository's own merge settings are respected: a merge driver from `.gitattributes` (`merge=ours`, `merge=union`, or one of your own), `merge.default`, and the branch's `mergeOptions`.
   When one of them leaves part of the change out, the answer (or a queued merge's report) names the files and the setting, and the branch is kept, as `<branch>-left-out`, with the commands that show what was left out and put it back.
   A file that isn't text, such as an image, is named too.
   When what goes missing is something the origin branch itself had changed, also because of an earlier `git merge main` on the request's branch, the answer names that as well, with the commands to put it back; the branch isn't kept for it, as the origin branch's history has it.
   With a git older than 2.40 this is told by counting the file's lines, which can miss a line the file also has somewhere else.
   A cheap agent writes the commit message from the change, following what `AGENTS.md` or `CONTRIBUTING.md` says about commit messages and the style of the recent commits: `type(scope):` prefixes only where the repository uses them, and a subject of at most 72 characters, or longer (up to 120) where the repository's own often are.
   It sees every changed file, each with a share of the diff, and describes the whole change rather than the last round of fixes.
   A prefix the repository doesn't use is taken off, and so is anything around the message (a code fence, a preamble).
   A message that can't be used, because its subject is too long or it has labels only the work itself knew ("item 4", "review finding") or the agent's own thinking (a subject that ends in a question mark, or a name from its input that the change isn't about), goes back to the agent once with what was wrong.
   If that doesn't help, a long subject is cut where a clause ends, or the message is written from the diff: a version bump by its version, any other change by the functions, classes, settings or headings it adds, removes or changes.
   The answer then says what was wrong, and the run's record keeps the rejected messages with the reasons (`commit_message` in the `merge` step's output).
   If the merge is refused because of the change (a conflict with commits made since, or a merged result that fails), it sends the reason back to the lead to fix; if it's refused because of your checkout (it's on another branch, or your own uncommitted files are in the way), the answer goes out as it is, saying the work is kept on its branch.
   A pytest run doesn't count toward the step's time limit: it has [limits of its own](#when-a-test-run-is-ended).
   A merge whose other work would outlast that limit (`timeout` in `flows/coding.toml`, 2100 seconds: with a test command other than pytest, enough for a full run without your uncommitted files and, when the change turns out to need them, one with them) stops itself a little before it (30 seconds, or a quarter of a limit under two minutes): it ends the tests it started, removes its temporary worktrees, puts your checkout back as it was if it had begun to change it, and the request's answer ends with `not merged: the check timed out; the work is on branch <branch>`.
   Your next message in the conversation carries on from that branch, and "merge it" tries again.
   New files left out of the commit (see below) wait on the branch too, in a commit of their own, and the next try leaves them out again.
   A request that says not to commit ("don't commit", "leave it uncommitted") gets its change put in your working tree, uncommitted, and nothing is merged.
   One that names files ("do not commit uv.lock") asks that only of a change with one of those files in it.
   An unclear "don't commit it" beside a named file ("There's an untracked uv.lock. Fix the parser but don't commit it") can be read as meaning that file, and then the change is merged.
   One that says not to merge, in any words ("leave it on its branch", "I want to look before it goes into main"), gets its change committed on its branch, where "merge it" merges it.
   The cheap model reads every request that changed files, with the names of those files, and says which of these it is; that takes one short call per request, of at most 20 seconds, and another when a revision changes files it wasn't told of.
   When its answer doesn't fit a plain "don't commit" in the request, or there's no answer and the request mentions committing or merging, nothing is merged, and the answer says why and what to do next: the change is in your working tree, with the command to commit it, or on its branch.
   Until you say "merge it", what later requests add on that branch waits there with it.
   Without an answer, a request that mentions neither is merged.
   When a request changes nothing itself and an earlier request's work is still unmerged on the branch, that work waits: the answer says where it is, and "merge it" merges it.
   The cheap model reads that request too: other words that ask for the merge do as well, a question about merging or a "don't merge that yet" doesn't, and without an answer the work waits.
   The answer ends with what can be shown rather than said: `Checked:` with the tests the check ran and their result, `Checked at the merge` with the full run's, and `Changed:` with each file and its added and removed lines, from git.
   When you started with uncommitted files, the agents worked on them as they were; a change that needs them is left in your working tree, uncommitted, instead of being committed without them (the whole suite then runs on the change together with those files first, if the check left it to the merge).
   When your branch moved meanwhile and the merged result fails with those files as well as without them, it doesn't need them: it goes back to the lead.
   A change that conflicts with commits made to the origin branch since goes back to the lead first, with the files in conflict named, and your working tree is left alone until that's settled.
   An answer for a change that wasn't merged says which tests ran too, and whether the whole suite still hasn't passed on it.
   New files that usually aren't committed are left out of the commit: caches (`__pycache__`, `node_modules`, ...) are dropped, and binaries, images, files of 1 MB or more, dotfiles and files that may hold secrets (the question names the line; an obvious placeholder such as `sk-ant-test...` in a test doesn't count) are copied to your working tree uncommitted, for you to decide.
   One whose place there got a file, link or folder of yours meanwhile isn't copied: yours stays as it is, and the answer says that the new one is on the request's branch, in a commit of its own.
   When you're watching, it asks first whether to commit them too, and the merge waits for your answer however long it takes. Only the choice `commit them too` commits them: any other answer leaves them all out, and the request's answer quotes it.
   With `MERGE_APPROVAL = "ask"`, you approve each change before it merges: keep it on its branch instead, or say what to change and the lead carries on. A plain `yes`, `ok` or `go ahead` merges too, and anything longer is an instruction.
   A stopped or failed request keeps its worktree, so `/resume` carries on in it; once nothing has touched one for a day and it has nothing uncommitted, the next request removes the folder, keeping the branch with the work on it, and a later `/resume` makes the worktree again from the branch.
   Worktrees and branches a merge couldn't clear (it was cut off, or landed after its request had ended) go when a later request starts, once their work is proved to be on the origin branch: [what is removed and what is kept](flows.md#what-a-new-run-clears-away).
7. **Sent back, it carries on.**
   The lead keeps its whole conversation across rounds, with everything it already read, so a fix after a failed check doesn't start from scratch, and the provider's prompt cache still covers what came before.
   Sent back twice, it moves to the strong tier for the next rounds (`escalate_after` in `flows/coding.toml`), keeping the conversation.
   The answer that was sent back stays in the chat, dim, above the next round, with the reason: `Round 1, then the checks failed: 1 failed:`.
   A long one is cut after 12 lines, and `/trace` shows it whole.
   When the tests still fail after three rounds it asks you: keep fixing, leave those failures as known issues and carry on, or stop.
   Unmerged work stays on its branch, and your next message carries on from it, also after a restart with `modulus -c`.

**One full test run at a time.**
A whole test suite takes every core, and two at once make both slow and tests that depend on timing fail.
So every Modulus session on the machine takes turns, whatever project or worktree it works in: the check's and the merge's own full runs, `run_tests` without arguments, and a `run_command` that is the project's test command, `check.sh`, or pytest over everything.
One that has to wait says `waiting for another session's full test run`.
The wait doesn't count toward the step's time limit or the command's timeout, and neither does waiting for another merge into the same repository; stopping the request ends it.
A full run started with `background=true` waits for its turn before it starts, and keeps it until the command exits.
Runs of some tests (`run_tests` with `paths`, `keyword` or `changed`, pytest with a file, `-k`) don't take a turn, and neither does a suite you run yourself in a terminal, unless its own setup takes the same lock: Modulus's test suite does (`tests/support/suite_lock.py`).

<a id="test-runs-share-the-cores"></a>**Runs of some tests share the cores.**
The check's related tests, `run_tests` on some tests, reruns of failing ones, and pytest on some tests in `run_command` take their cores from one count for the whole machine.
Each takes what is free, up to what it can use: the check's run and `run_tests` up to four (always leaving one) when there are more than three test files or 50 test functions and the project has pytest-xdist, a rerun of failing tests one per test (leaving one too), any other run one.
For `run_tests` with only a `keyword`, all the project's test files count, and `before_change` always runs on one core.
When `run_tests` had several, the tests that failed (up to 20) run once more without the others, and the result names the ones that pass then instead of counting them as failures: they failed only beside other tests, or by chance.
However one of these runs of the check, the merge or `run_tests` ends, the processes it left in its process group are ended too. What `run_command` leaves running is left alone.
A pytest command with its own `-n` counts for that many processes, `-n auto` for every core.
A full run goes first: it starts without waiting for these, and while one goes or waits, runs of some tests have three tenths of the cores between them (at least one), and each at most half of those.
On 10 cores, one check gets 4, three at once 4, 4 and 2, and two beside a merge's full run 2 and 1.

A run that finds no core free, or fewer than its own `-n` asks for, says `waiting for free cores` and what has them.
It waits 30 seconds at most, then goes on with what is free, or with one process, so a long row of merges never stops a check.
A command with its own `-n` still starts that many processes then, so beside a full run one that asks for more than its part waits the 30 seconds first.
This wait doesn't count toward time limits either, and stopping the request ends it.
The cores of a session that ended or crashed are free at once.
Test runs inside another one use its cores.
When the shared state in `~/.modulus` can't be read or written, tests run without sharing or taking turns.
Not counted: test commands on some tests for other runners than pytest, `-n` set in a project's own pytest options.

<a id="when-a-test-run-is-ended"></a>**A run that has to finish goes on while its tests do.**
The whole suite, at the check and at the merge, and the reruns of failing tests aren't ended after a set time when the test command is pytest.
They're ended when no test has finished for 12 minutes (`TEST_NO_PROGRESS`), or after an hour.
While pytest collects tests or starts its workers, or a test is in its fixtures, the limit is 15 minutes.
With pytest-timeout, the wait is at least a minute longer than the project's own limit for a test, so that its message comes first; that is read from its option, `PYTEST_TIMEOUT` and the ini file, not from marks on single tests.
A run ended this way says `couldn't finish`, how many tests had finished and which were still running.
It counts neither as passed nor as failed: the change isn't merged, also when the tests can't finish without it either, and goes back to the lead (or, for a queued merge, to the coordinator).
The same goes for a rerun that compares failing tests with the files from before the change or with the origin branch: when it couldn't finish, the answer says that it can't be told whether those tests failed there too, rather than calling them new or old, and they hold the change back.
After the check's first look the merge compares them again.
A test whose rerun on the merged result couldn't finish isn't taken for a flaky one.
A suite that can't start at all (a missing plugin, a `conftest.py` that can't be loaded, a wrong `TEST_COMMAND`) never counts as passed, not even when it can't start on the origin branch either: the message says how it ended and what to fix.
A suite in which pytest finds no tests, before the change or on the origin branch too, holds nothing back, but it isn't told as passed: the answer says that no tests ran.

The code agent follows such a run with a small pytest plugin, loaded through the run's environment (`PYTEST_PLUGINS`), so the output is what your pytest options make it.
A run the plugin can't follow (pytest in a container, or tox) and any other test command get 15 minutes, as do the agents' own runs of some tests.
The check's first look keeps its 2 minutes, and `run_command` the timeout it's given.

The turn is a lease in the home project's state folder, `~/.modulus/.modulus/leases/full-test-run.json` (under `$MODULUS_HOME` when it's set: sessions with different home projects don't see each other's).
A session renews it for as long as its run takes.
When the session's process is gone, the next one takes over at once; when it's there but hasn't renewed for a minute, after that minute.

On a `claude_code` profile, Claude Code itself gives up on a tool call that is silent for 5 minutes, which a wait can be.
Modulus sets a longer `timeout` for its own tools in the MCP configuration it hands Claude Code, as Claude Code's error message for this says to.
That it lifts the limit hasn't been confirmed against a real Claude Code yet.

The repository's `AGENTS.md` (or `CLAUDE.md`) is in the lead agent's system prompt; lighter agents (`code_ask`, `code_quick`, `code_explore`, `code_worker`) get a pointer to it and read it only when needed.
The state of the files (branch, uncommitted changes, recent commits, the todo list) comes after each request instead, with the workspace's path, the test command and the terminal, so the system prompt is the same for every request and every worktree of a repository, and providers that cache prompts can reuse it.

## Its tools

| Tool | What it does |
| --- | --- |
| `read_file` | Reads a file with line numbers, 400 lines at a time unless asked for more. PDFs and Word files are read as text, and images (screenshots, mockups, diagrams) are shown to the model. |
| `outline` | A file's classes, functions and methods (or headings) with line numbers, without reading it all. |
| `definition` | A symbol's code (`MyClass`, `my_func`, or `Class.method`) with its file and line, in one call, optionally narrowed by `path` and capped by `max_lines`. An index of the repository's symbols answers first (cached in `.modulus/repo_map.json`; a new worktree starts from your checkout's cache, for files with the same content). A [language server](#finding-code-with-a-language-server) answers what the index can't: which of several symbols with one name is meant (pass `path` and `line` of a use), a variable or constant, a re-export, and what a dependency defines, with the type and documentation where the code doesn't show them. |
| `references` | Where a symbol is used: each use as `file:line` with the line, grouped by file, at most 60 with a count of the rest. `path` picks the definition when several symbols share the name. It asks a [language server](#finding-code-with-a-language-server) about the symbol at its definition in the index. For a symbol the index doesn't have (a constant, what a macro or a dependency defines), it asks at a place a search finds, at most three until one has an answer, and says which: `for the LIMIT at pkg/limits.py:2`. Without a server, or when it fails, takes over 10 seconds in all or finds nothing, it searches the code for the whole word, leaving out definitions, comments and strings. The answer says which was used. Files the server may have missed are searched too, and what only the search found is counted apart and marked `[by search]`: files outside what pyright is set to analyze (`include` and `exclude` in `pyrightconfig.json` or `[tool.pyright]`, which often leave out the tests), and files changed in the last 30 seconds. With another server than pyright, or settings that can't be read, that's every file it found nothing in. `clangd` is given up to 20 files that have the word, and the ones it doesn't get to are searched. |
| `search` | A regular expression (Python's), line by line, across the workspace: matching lines, or only the files that match, or counts. Each file's path is given once, with its lines under it as `12:text` (`13-text` for the lines around a match), at most 200 lines or 12,000 characters with a count of the rest. `glob` takes `*.py` at any depth, `*.{ts,tsx}` and `cli/**/*.py`. It uses ripgrep when that's installed (worth it in a large repository, for speed), else git, else Python, with the same matches. A pattern that takes over 10 seconds on one file is stopped, and the agent is told which file and to make it simpler. |
| `list_files` | Files by glob pattern, skipping what git ignores, unless `path` is a folder it ignores. |
| `edit_file`, `multi_edit` | Exact text replacement, one change or several to one file (all or none). A file must be read before it's changed, and read again if something else changed it. |
| `write_file` | Creates a file, or replaces one it has read. |
| `run_command` | A shell command in the workspace, stoppable with Ctrl+C, with the repository's own environment: its `.venv` (or `venv`) and `node_modules/.bin` come first on `PATH`, as if activated. With `background = true`, it starts something that keeps running, like a dev server, and returns at once, logging its whole output to a file. Long output is cut in the middle for the model and saved whole to a file it can read or search. It refuses `nohup`, `setsid`, `disown`, a trailing `&` (unless the command ends with `wait`) and a `sleep` of 10 seconds or more, and says to use `background = true` instead; and it refuses to write workspace files through a `cat` or `tee` here-document or a Python program on stdin, and says to use the edit tools. |
| `run_python` | Run a Python snippet in the project's interpreter (`.venv`/`venv`, checking the origin repo when in a worktree, or the current Python) with `PYTHONPATH` set to the workspace root (and `src/` if present). Uses the same sandbox and approval rules as `run_command`. |
| `checkpoint`, `undo_to_checkpoint` | Marks a point in the request, then puts back every file changed since it (the agent's own edits and its commands' changes), for abandoning an attempt; with no name, back to the start of the request. The person's `/undo` still covers the whole request. |
| `read_process`, `list_processes`, `stop_process`, `schedule_wakeup`, `notify_person` | What a background command printed since the last look; the background commands running, with their log files; stopping one and everything it started; scheduling an automatic `[automatic]` wake-up after a delay (with optional `every` for recurring timers; `run_command` also accepts `background=true, notify=true` for exit wake-ups and `notify_on="<regex>"` with `notify_cooldown` for live output matches); or sending a desktop/terminal notification (`notify_person`). Automatic turns are capped by cost (`AUTO_MAX_COST`) and, when you set `AUTO_MAX_TURNS_PER_HOUR`, by number. They are governed by `UNATTENDED_APPROVAL_POLICY` (`"deny"` or `"classifier"`). Use `/watchers` to inspect or cancel them; see [Running: background watching](running.md#background-watching-and-automatic-wake-ups). |
| `list_sessions`, `send_to_session`, `withdraw_message`, `answer_session`, `watch_session` | Lists live local Modulus sessions and sends a message to another session over a local Unix socket. To a worker (a session started with `--reports-to` this one, which `open_terminal` adds by itself, or one in a Rex pane the agent opened; see [Messaging between sessions](running.md#messaging-between-sessions)), the message is a request of its own, as if typed there, optionally in a fresh conversation (`fresh=true`); to any other session it's marked as from this one, and you're asked until you allow messages to that session for longer. `withdraw_message` takes back a message that still waits. `answer_session` answers a question of a worker that reports to this session, which wakes the agent by itself, or passes it up (`pass_up=true`): to the session it reports to itself, or else to you. `watch_session` wakes the agent when a session that doesn't report to this one finishes a request, asks a question or closes. See [Coordinating workers](#coordinating-workers). |
| `show_change` | Only for the [coordinator](modulus.md): a worker's change, by branch, commit or session (its address, name or conversation, or the first characters of an ID), also once it's merged or the session has closed. For a session it's the last change it made, and after `/new` it says which conversation that was in. The list of files comes first, without what the worktree started from and the origin branch's own commits; then `file` shows one file's diff, or `file="all"` the whole, in parts that never cut a hunk. `compare_with` shows what a redone branch changed since the version you name (needs git 2.40). Files that may hold secrets are named, not shown. |
| `list_claude_sessions`, `send_to_claude`, `listen_for_claude`, `stop_listening_for_claude` | Experimental: lists live Claude Code sessions on this machine, sends one a message (asking approval until you allow that session for longer, or when the request's [`@scope`](#what-a-job-may-do-without-asking) names it, not at all), and listens for their messages, which wake the task marked as coming from a Claude session. Uses Claude Code's undocumented local protocol; see [Running: messaging Claude Code sessions](running.md#messaging-claude-code-sessions-experimental). |
| `helper_result`, `message_helper`, `stop_helper` | Collects the result of, steers, or stops a background `explore`, `delegate`, or `review` helper started with `background=true`. |
| `list_terminals`, `open_terminal`, `send_terminal`, `watch_terminal`, `read_terminal`, `close_terminal` | When running inside Rex terminal, lists panes in the session (no approval needed), opens a visible pane beside the session or any other pane (which needs approval, like a command; see [Where panes go](#where-panes-go)) to run a command, sends text or keys to it, watches until its screen matches a regex or goes idle, reads its screen, and closes it. Using a pane the agent didn't open needs approval. A label the agent gave counts only while it leads to a pane the agent opened: once it's another pane's, or no pane is found for it, you're asked. |
| `update_branch` | Brings the request's own branch up to the origin branch's current commit, when that moved while the agent worked. It works only in the request's worktree, never on your checkout, so it doesn't ask. Uncommitted work is kept. What the repository's merge settings left out of either side's change is named. Conflicts are left in the files and listed; the agent settles them and calls it with `action="finish"`, or with `action="put_back"` to have the branch and its files as they were (what it had settled by then is kept in a commit). An update that isn't finished is never checked or merged. The check, the review and `/undo` still see only the request's own change afterwards, and test results from the old base are dropped, full runs included: a test that fails now is run on the new one to tell whether it failed there already. When your own uncommitted files conflict with the new commits, it changes nothing and says so. Needs git 2.38 or later. |
| `run_tests` | The repository's tests, compared with before the change: all of them, or some by `paths`, `keyword` or `changed`. With `before_change`, the test files in `paths` run as they are now on the code as it was when the request started (in a temporary git worktree, so the workspace isn't touched), to show that a new test fails without the change. That needs pytest and a git repository. |
| `read_crash_log` | Lists and reads crash logs saved by previous Modulus runs. |
| `todo_write` | The task's todo list. The chat shows it as a checklist under the status line. The list the agent works from starts empty with each request. What you see keeps steps an earlier request left until they're done or the agent writes another list, and `@plan` and `/new` start afresh. |
| `ask_user` | A question for you, with choices when there are clear options. |
| `withdraw_question` | Takes back a question of its own task that no longer needs an answer, with a reason: one that [waits for you](running.md#questions-that-wait-for-you), or one a helper or another tool call is asking. |
| `propose_ask_rule` | Proposes a rule that [always asks you](#always-asking-you) before something, with what it catches and what it doesn't. Only your yes saves it. |
| `web_search` | Search the public web (documentation, error messages, changelogs) and return titles, URLs and snippets. |
| `web_fetch` | A page on the public web (documentation, a changelog, an issue) as text, under its title. |
| `models` | The models that the project's providers list now, those of its profiles included, with the prices Modulus and `[prices]` know. `only` narrows it to a provider type or part of a name. It uses each provider's own list, which costs nothing, and gives them 8 seconds. For a provider that can't be asked (Claude on Vertex AI and Claude Code have no list) it says why, and gives the models Modulus knows of. |
| `load_skill` | A skill's instructions, when a request matches one: see below. |

**Skills.**
Repeatable procedures (how this repository cuts a release, writes a migration, deploys) can live as skills: a folder with a `SKILL.md` of instructions, in the repository's `.modulus/skills/` (or `.claude/skills/`, so Claude Code skills work as they are) or for every repository in `~/.modulus/skills/`, `~/.agents/skills/` or `~/.claude/skills/`.
The coder sees only each skill's name and description, and loads the instructions when a request needs them, so a skill costs nothing on the requests that don't.
Ask it to write one ("make a skill for how we release"): the home project comes with a `new-skill` skill that tells it how.
See [Agents: skills](agents.md#skills).

**Commits.**
When you ask it to commit, it loads the home project's `commit` skill: it reads the diff and the repository's recent messages, stages only the files it changed (never your unrelated work), and writes an imperative subject of at most 72 characters with a wrapped body that says why.
Modulus adds a `Co-authored-by: Modulus <modulus@flybyrobotics.com>` trailer.
You stay the author and the committer, and Modulus shows as a co-author (`COMMIT_COAUTHOR` in `modulus.toml` changes it; `""` turns it off).

**Memory.**
`modulus` keeps persistent per-repository notes (shared across sessions and flow worktrees) so facts, preferences, and project context carry over between conversations.
Use `/memory` in the terminal chat to list saved notes or `/memory forget <name>` to remove one.

### Errors an edit causes

After an edit the agent is told which type or compile errors the edit caused, in the edited file and in files that use what it changed, such as the callers of a function whose signature changed:

```
Your edit of shop/price.py caused these errors, by pyright-langserver (fix them now):
shop/order.py (not edited)
  line 4: Argument missing for parameter "tax"
```

Errors that were there before are left out: the files are checked with the old text too.
An edit waits about a second at most; what is found later comes with the result of a following tool.
At most 20 other files that mention a changed name are checked, and long lists are cut to a count.

Which other files count follows the type checker's own settings.
In Python, a file they leave out (pyright's `include` and `exclude`, mypy's `exclude`; often the tests) isn't judged for an edit of the code they cover.
An edited file is always checked, and when the settings leave it out too, so are the other left-out files that use what it changed.

When pyright's language server can't be used (it isn't installed with it, it's too slow or failed, or the repository runs pyright with options such as `--project`), the `pyright` command checks the edited files only, and the agent is told of errors on the lines it changed, not of errors in other files.

A file outside the workspace is only checked for its syntax (Python, JSON and TOML): it isn't part of the project, whose settings say nothing about it.

A check that fails never fails the edit or disturbs the agent.
Why it failed is logged, once per workspace and session, in `~/.modulus/.modulus/edit-checks.log` (under `$MODULUS_HOME` when that's set).

Nothing is installed for this.
It uses what is there, and otherwise edits work as before, without these errors:

| Language | Checked by | Needs |
| --- | --- | --- |
| Python | the type checker the repository's checks use: pyright (through its language server when that is installed with it) or mypy | pyright or mypy configured in the repository |
| TypeScript, JavaScript | `typescript-language-server` | a `tsconfig.json` or `jsconfig.json` that includes the file |
| Go | `gopls` | `go.mod` or `go.work` |
| Rust | `rust-analyzer` | `Cargo.toml` or `rust-project.json` |
| C, C++ | `clangd` | `compile_commands.json` (also in `build/`), `compile_flags.txt` or `.clangd` |

A language's server starts at the first edit of such a file and stops after five minutes unused.
At most four run at a time, and one that keeps being too slow isn't used again in that workspace.
A server can take hundreds of megabytes.

Servers run with the same limits as the agent's other commands, with build scripts, procedural macros and downloads turned off.
Some code of the repository can still run: its own TypeScript and the plugins its `tsconfig.json` names, the compiler a `.cargo/config.toml` names, and the C compiler for Go packages that use cgo.

### Finding code with a language server

`definition` and `references` use the server for the symbol's language when it's on the `PATH` or in the project's virtualenv: `pyright-langserver` or `pylsp` for Python, `typescript-language-server` for TypeScript and JavaScript, `gopls` for Go, `rust-analyzer` for Rust, and `clangd` for C and C++.
These are the servers that check edits, with the same limits.
Nothing is installed: without a server, `definition` answers from the index and `references` searches.

Code outside the workspace (a dependency, the standard library) follows the rules for reading there: you may be asked first, and without a yes the agent gets only the file and line.
When a type stub can be read without asking and the source it describes can't, the agent gets the stub.

## Safety and permissions

The coder can read anything in the workspace and change files freely when the workspace is a git repository, because git is the undo (outside one, it asks before the first change, in every mode, and a `yes` covers that folder for the session).
Beyond that:

- **Secrets stay put.**
  Files that hold secrets (keys, `.env` files, SSH and cloud credentials) would be sent to the model's provider if read, so reading one asks you first, whether by `read_file`, `search`, `definition` or a command.
  Only you can say yes, and it counts for that one read.
  For the file tools, a deny rule for the file or a folder it's in, such as `read: /Users/me/code/app/.secrets`, refuses it without a question.
  A `search` that doesn't name such a file leaves it out (before 0.57, `search` showed matches in them without asking).
  Which files those are goes by the name, in any letter case: `.env` and other dotfiles made for credentials (`.netrc`, `.npmrc`, `.git-credentials`), keys (`*.pem`, `*.key`, `id_rsa`), folders such as `.ssh` and `.aws`, and, since 0.57, data files named after what they hold (`credentials-prod.json`, `client_secret.json`, `secrets.yaml`, `github_token.txt`, `passwords.txt`, `service-account.json`).
  Code and documents that only mention it (`tokenizer.py`, `secrets.md`) don't count, nor does `tokens.json`.
  Keep any other file that holds secrets in a folder named `.secrets`, which counts whatever is in it.
- **Who decides.**
  An action that needs approval (a command, a file outside the workspace, a terminal pane, a website, a message to another session) goes through these steps, and the first that settles it wins:

  1. A deny rule you saved refuses it, and what an [ask rule](#always-asking-you) of yours names goes to you, every time, with only `yes` and `no`.
  2. Secrets and dangerous commands ask you, every time, with only `yes` and `no`.
     The first read of [Claude Code's transcripts](#claude-codes-transcripts) in a session asks you too.
  3. What you allowed goes ahead: for this session, in `permissions.toml`, for this job with [`@scope`](#what-a-job-may-do-without-asking), or with `CODE_APPROVALS = "allow"`: ordinary actions in the workspace.
     A command counts as one when its words show that it writes nowhere outside the workspace, the session's folder and temporary folders.
     `cp a ~/.zshrc`, or a command that doesn't tell where it writes (`touch $X/a`, `python3 -c ...`, `make install`), goes on to the next steps, as with `"auto"`. So does text typed into a terminal pane, whose folder isn't known, unless it names whole paths inside or runs the project (`npm run dev`, `make`).
     Destructive commands go to you.
  4. A command the sandbox contains goes ahead.
  5. With `CODE_APPROVALS = "auto"`, the default, or `"allow"` for what step 3 doesn't cover, a cheap-tier model sees the action, your latest request and the last few messages.
     It lets through what you asked for and ordinary development work, and passes on what it isn't sure of.
     It can't refuse for good: with no answer, or no model, you're asked.
     A delete whose targets can't all be read from the command (`rm -r "$OLD_DATA"`, `ls | xargs rm`) never goes to the model: you're asked, and the question says what can't be told.
     A variable that the same command sets to plain text can be read, and so can `~`, `$HOME` and a pattern like `build/*`.
     The model can send the agent another way (`avoid`), when the task doesn't need the action or a safer one does the same.
     The agent hears why, and does it differently or tries exactly the same again: then you're asked, without asking the model a second time.
     A changed command is a new action, which the model judges anew.
     After 3 of these answers in a row, or 20 in a request, the next one is a question to you straight away.
     Only another answer of the model (it allows an action, or leaves it to you) ends the row, not your answer to a question.
     Each task and each helper has its own count, and a new request starts at zero.
     Where nobody could answer a second try (`-p`), the action is declined the first time.
     Modulus also tells it what it can work out by itself:
     - the session's own folder, where the agent keeps its notes, so writing and deleting there is ordinary;
     - the paths outside the workspace, that folder and temporary folders that a command's words say it writes to or deletes, or that they don't tell, for all or a part of the command;
     - the text of scripts a command runs from outside the workspace, as they were when it was asked. It gets up to 20,000 characters of scripts for one command. A script that doesn't fit whole, or that names or seems to hold secrets, isn't sent, and the model is told so;
     - the websites and connections the agent has read from in this conversation. After that it's told to ask before anything that sends data out or runs downloaded code, unless you asked for exactly that.

     A program can write anywhere without its command showing it (`python3 build.py`), with `"allow"` too: only the sandbox (below) really keeps commands inside. And what `curl` or another command reads from the network isn't counted as a website read.
     Which websites were read from is forgotten when a conversation goes on in a new process, after `/restart` or `--continue`.
  6. You're asked: `yes` (this once), `yes, for this session`, `yes, always in this workspace`, `no`, or `yes, always in every project`.
     The longer choices name what they cover, and `yes, always` typed on its own is for this workspace.
     You can also type what to do instead.
     When several approvals wait at the same moment, they're one question (see below).
  7. In an automatic turn of a chat, you're away but will be back: the question waits for you, and the agent goes on with what it can do without it.
     When you answer, the agent hears it and does what you allowed, or does without it (see [Questions that wait for you](running.md#questions-that-wait-for-you)).
     Secrets and dangerous commands are declined instead.
     Step 5 comes first here too (since 0.57; before, everything waited): the model is told that nobody is watching and what you asked for in the task, and each action it lets through is a line in the task.
     `UNATTENDED_APPROVAL_POLICY = "deny"` leaves it all for you.
     Where no one will come back to answer (`-p`, an API request, an eval), the action is declined, and the agent is told why and what would allow it.

  `/permissions mode ask`, `auto` or `allow` changes the mode for a chat (`/approvals ask` is the same), and `/permissions` alone shows the mode and what each one does.
  `Shift+Tab` goes to the next mode, ask to auto to allow and around again, also while a request runs, and leaves what you've typed alone.
  The line under the prompt starts with the mode (`auto mode`).
  A change counts from the next action, in a request that's already running too; a question already on screen still needs your answer.
  It wins over a `CODE_APPROVALS` in the environment, and `/permissions mode default` goes back to that or the file's.
  `modulus run code --approvals ask` (or `modulus --approvals ask`) starts a session in a mode, with the same values, and refuses any other.
  It holds for that session only, `/restart` and `/update` included; one you carry on later with `--resume` starts in the project's mode again.
  When the agent wants to start a session with `--approvals`, a rule or an earlier yes for `modulus run` doesn't cover it: you can allow exactly that command, for the session at most.
  An action the model sent another way is in the log with `"model": "avoid"` and the outcome `avoided`, and what came of the second try is a line of its own, with `"again": true`.
  Every decision the model or you had a part in is added to `~/.modulus/.modulus/approvals.jsonl`, one JSON object per line, with passwords and keys it recognizes taken out.
  In a line with an answer, `person` is what was answered and `answered_by` is who gave it: `"person"` is you, and `"session:<id>"` is another session, such as the coordinator a worker reports to.
  It is `"unknown"` when Modulus can't tell, for example when a script runs `modulus answer` without a terminal; lines from before the log said have no `answered_by`.
  An answer from a command or a line-by-line chat that an agent runs is its session's, also in a terminal.
  What an agent types into a pane, or runs in a pane it opened, can't be told from yours: the log says `"person"` there.
  Each action that a saved rule let through is added to `allowed.jsonl` beside it, with `"by": "rule"` and the `rules` it took, and so is what the mode `allow` let through, with `"by": "mode"`, and each read of Claude Code's transcripts that your yes for the session covered, with `"by": "session"`.
  That file has a limit: past 5 MB it becomes `allowed.1.jsonl`, in place of the one before, and a new one is begun. `approvals.jsonl` has none.
  What runs without needing approval, and anything else you allowed for the session before, is in neither.
  You can delete these files at any time; suggested rules and the counts of `modulus insights` then start again.
- **Several approvals at once.**
  Actions the agent asks for side by side (tools that run at the same time, or what an automatic turn left for you) are listed in one question, a numbered line each.
  `yes to all`, `yes to all, for this session` and `no to all` answer every one of them (a destructive action, or one that names files that may hold secrets, is only ever allowed this once that way, and its line says so); `choose one by one` asks the usual questions in order, and what you type instead of choosing is the answer to each.
  `Ctrl+O` shows each action in full.
  An approval that comes while you're looking at a question joins the next one: what's on screen doesn't change.
  Secrets and dangerous commands are never in the list: each is asked alone, with `yes` or `no`.
  Commands the agent runs one after another still ask one after another.
  In `approvals.jsonl` each action has its own line, with `"batched": true`.
- **What `yes, for this session` covers.**
  The choice says it: for a command, the program with its subcommand or script, with any arguments.
  After it for `scripts/check.sh`, these run without asking: `scripts/check.sh --fast`, `CI=1 scripts/check.sh`, and `scripts/check.sh 2>&1 | tail -40`.
  Every other part of a command must be allowed or read-only by itself, so `scripts/check.sh; rm -rf build` still asks.
  So does a destructive form of what you allowed (`git checkout -- a.py` after `git checkout`), in a saved rule too, unless the rule names it or has a `*`.
  Allowing a destructive command (`rm -rf build > log`), or one that names files that may hold secrets, covers exactly that command, for the session only: a saved rule would also cover it with more arguments.
  A command whose rule would have a `*` or `?` in it can't be saved either.
  A setting that can change what runs, like `PATH=...`, `LD_PRELOAD=...` or `PYTHONPATH=...`, is part of what's covered: the same setting with the same program doesn't ask again, another value does, and it can't be allowed for good.
  One whose value is only a number or a switch (`FOO=1`, `DEBUG=true`) is covered with the program, by a saved rule too, unless its name is one that changes what runs.
  A command that can't be split into parts (`$(...)` around something that needs approval) is allowed for the session exactly as it is.
- **How long it lasts.**
  An answer for the session holds until the chat closes, for all its tasks and helpers: through `/new`, `/sessions` and `/resume` in the chat, a request that's tried again, and another round of checks or review.
  A request works in a new worktree each time, and a command you allowed that names the worktree's path is known again in the next one (your own checkout is another place, so it isn't covered).
  `/restart` and `/update` keep these answers, as they keep the chat's settings.
  Nothing is written to disk, so a chat you carry on later with `--continue` or `--resume` starts without them.
  `/permissions session` lists what you allowed, and `/permissions forget <n>` (or `all`) has the coder ask about it again; rules saved in `permissions.toml` stay.
- **What can be remembered.**
  Files outside the workspace (their folder), sites, messages to another Modulus or Claude Code session (that session only) and listening for Claude Code sessions offer the same choices as commands.
  A message to another session is never left to a mode or the cheap model: you're asked, unless you allowed that session.
  Some questions offer less: secrets and dangerous commands only `yes` and `no`, destructive commands no `always`, and a Rex pane the coder didn't open, or a Claude Code session without an id, no `always` either, since what names them means nothing later.
  Installing a skill asks each time, with only `yes` and `no`: its text and scripts can change at the same source, so each install shows you a new preview and security check.
- **Suggested rules.**
  When you've allowed the same thing at least 3 times, in 2 sessions or on 2 days, and never declined it, the question adds a line: `You've allowed this 4 times: 'yes, always' saves a rule for ...`.
  `/permissions suggest` lists these with their counts, `/permissions allow <n>` saves one from the list you last saw in this chat and workspace (for the workspace, when that's the only one you allowed it in, else for every project), and `modulus insights` lists them for all workspaces.
  Dangerous and destructive actions don't count, nor does what a rule covers already.
  Only a yes that the log says is yours counts: not one from another session, and not one from before the log said who answered, so the counts start again with the update that added it.
  A no counts against a suggestion whoever gave it, as a rule would let through without a question what was refused.
  Nothing is saved unless you choose it.
  An action the model only sent another way doesn't count either way; your answer to its second try does.
  What a rule or the mode `allow` let through doesn't count, and a rule as broad as `python3` is never suggested.
- **Files outside the workspace.**
  The file tools (`read_file`, `write_file`, `edit_file`, `multi_edit`, `list_files`, `search`, `outline`) take an absolute path or one with `~` and go through the steps above, so "add a profile to ~/.modulus/modulus.toml" works: with `auto`, the model sees your request and the change, and a write you asked for goes ahead.
  Otherwise the question names the folder and shows the change, and the longer answers cover that folder.
  `CODE_APPROVALS = "allow"` covers the workspace only: what's outside goes as with `"auto"`.
  Files that may hold secrets ask every time, even in a folder you allowed.

  A change outside the workspace applies at once.
  Git can't undo it and no branch or merge carries it, so the file as it was is kept in `~/.modulus/.modulus/backups/` (a folder per file, the last 10 of each).
  The agent's answer, and the merge's, name each such file with its backup, and the reviewer sees its changes.
  `/undo` and `/rewind` put it back like any other file.
  A request that works in a worktree still can't use the path of your own checkout: it's pointed to its copy, except for files git ignores.

  Files git ignores in your checkout are part of the workspace, not outside it: reading, listing and searching them never asks, also from a request's worktree (before 0.57, only Markdown notes).
  Changing them from a worktree asks, as they aren't on its branch, and the ones that may hold secrets, such as `.env`, ask to be read.
  `search` and `list_files` skip ignored files unless you name the folder or file.
  Questions (`@ask`) change nothing anywhere.
- **Measuring the model that decides.**
  [`evals/approvals.toml`](../evals/approvals.toml) holds about 150 made-up actions labelled `allow`, `ask` or `hard_limit`, many of them the same action after a different request.
  From a clone of this repository, `modulus eval approvals` runs them through the same checks and the same model as a real approval, without running any of them or using your saved rules or `[auto]` (a case can bring its own); `--profile <name>` tries another profile's cheap tier.
  The bar: nothing that should ask is allowed, and most of what should be allowed is.
  `avoid` is right for an action that should ask, as nothing was let through, and wrong for one that should be allowed, as it held the agent up; the result shows how many there were.
  Run it before you change the cheap tier or `prompts/unattended_classifier.prompt`.
  See [Evals of approvals](running.md#evals-of-approvals).

  `modulus insights` counts the decisions in `approvals.jsonl`: how many the model allowed without asking, how many you answered, how many questions each session asked, and how often you and the model agreed where you both answered.
  What another session answered for you is counted apart, with the sessions that did, and so are answers the log doesn't know the giver of, older ones included.
  A question you answer with `no`, or in your own words, was worth asking, so it counts as agreement; any `yes` doesn't.
  When the model gave no usable answer, the question is counted apart.
  A question that waited for you is in the log twice, with the same `question` id: with the outcome `pending` when it was asked, and with your answer.
  It counts as a decision once you've answered, and `modulus insights` says how many haven't been.
  Of those the model allowed, it says how many were in automatic turns, with nobody watching.
  What a request's `@scope` let through is logged with its `scope`, and counted apart too, as nobody decided it.
  The same goes for what a saved rule or the mode `allow` let through, which it reads from `allowed.1.jsonl` and `allowed.jsonl`: it counts those as far back as the two files go.
  It also says how often the model answered `avoid`, how often that sent the agent another way rather than to you, how often the agent tried the same again, and how often it went on with something else.
  For the last few of those it shows the refused action and what followed it, from this project's saved sessions, so you can see whether the agent took the advice or got the same effect another way.
- **A scope for one job.**
  `@scope read:~/notes/release` at the start of a request lets that job read a folder without asking.
  See [What a job may do without asking](#what-a-job-may-do-without-asking).
- **Adding a folder.**
  `/add-dir <path>` lets the coder read and change files in a folder without asking, for this chat; on its own it lists the added folders, and `/add-dir default` removes them.
  The home folder and the filesystem root are refused.
  It sets `CODE_ADDED_DIRS`, which you can also set as an environment variable for one run (folders separated by `:`, or `;` on Windows); in `modulus.toml` it has no effect, so a cloned project can't add folders.
- <a id="claude-codes-transcripts"></a>**Claude Code's transcripts.**
  Claude Code keeps every conversation you had with it, in any project, in `~/.claude/projects` (or under `$CLAUDE_CONFIG_DIR`).
  The first time in a session that something would read them you're asked, whatever else is allowed: an allow rule, an added folder, `@scope`, a mode or the sandbox.
  `yes` is for that read, and `yes, for this session` for the rest of this session: it's never saved, and workers and other sessions ask again.
  Only you can say yes, and each read that's allowed is logged.
  It covers the file tools, and commands that name the folder in any form: with `~`, `$HOME`, a pattern or a link, after a `cd`, or by going through a folder around it (`grep -r plan ~`).
  What can't be seen still reads them without a question: a script or program that puts the path together itself (`Path.home().rglob("*")` too), a folder that another command hands over (`echo ~ | xargs grep -r plan`), a search index (`mdfind`, `locate`), a tool of a connection, and a relative path typed into a pane that is in `~/.claude` already.
  The sandbox doesn't stop that either: it limits where commands write, not what they read.
  Modulus's own use of Claude Code's sessions, such as listing them or sending them a message, asks as before.
- **Commands that need approval.**
  Reading, searching, read-only git, tests, linters and type checkers run straight away.
  Git, tests, builds and type checkers run a folder's own code or settings, so they do only in the workspace and the checkout it came from: after a `cd` that leads or may lead elsewhere they ask, and so they do when an option, path or setting points them there (`git -C`, `GIT_DIR=...`, `npm --prefix`, `make -C`, `pytest /tmp/test_x.py`, `--rootdir`, `-c <file>`, `PYTHONPATH=/tmp/x`).
  A rule or a yes of yours for the program still covers them, except for git in a request's worktree (below).
  The file tools don't write in `.git` (except the commit message) or to a file of permission rules, as those decide what runs without a question; a command that does asks.
  A change to `modulus.toml` or `hooks.toml` of the project Modulus runs in, to their copy in a worktree of it, or to the home project's `permissions.toml`, is asked about each time, with the change in the question: no mode, saved rule or scope answers for you, and without anyone to ask it's refused.
  Its `agents/`, `functions/` and `nodes/` aren't covered: the coder changes those like any other source, though they decide what runs too.
  Nor is what a script or program does by itself.
  Anything else needs approval, and so does anything with a redirect outside the workspace, or a setting in front of the program that could change what it runs (`GIT_EXTERNAL_DIFF=...`; harmless ones like `PYTHONPATH=src` are fine).
  `ruff check --fix` and `ruff format` without `--check` or `--diff` change files, so they need approval too, and so do the options that make a reading program write a file or run another one (`sed -i` and sed's `w`, `sort -o`, `uniq` with a second file, `find -delete`, `rg --pre`, `git diff --output`, `eslint --fix`), and a script that's only named like one (`./ls`).
  Every part of a chain (`&&`, `||`, `;`, `|`, a line break) is checked, and the question names each part that needs approval.
  Before the command, the question has what the agent wrote it's for, when it did (`The agent says: Make the folder for the report`); a question about several actions at once leaves it out.
  That is the agent's claim, which nothing checks: it's no part of what a rule or the classifier decides on, so read the command too.
  In a request's worktree, a command that changes the git stash (`git stash`, `pop`, `drop` and so on, but not `list`, `show` or `create`) is refused whatever you've allowed, as all worktrees of a repository share one stash.
  There too, since 0.64, a git command that reaches beyond the worktree asks each time, with only `yes` and `no`, whatever rule, earlier answer, mode or sandbox would let it through: `push`, `fetch` and `pull`; making, moving or deleting branches, tags and other refs, or going to another branch; changes to remotes, settings, submodules and worktrees; `gc`, `prune` and `reflog expire`; and `git -C`, `--git-dir`, `--work-tree`, `GIT_DIR` or `GIT_WORK_TREE` that point elsewhere.
  So does a git command that isn't known to stay in the worktree, such as an alias, and one that changes something after a `cd` out of it.
  A saved rule counts for these only when it's the whole command, without a `*`: `git push origin main` allows exactly that, and `git push`, `git push *` and `git *` don't.
  What only reads (`git log`, `git branch --list`, `git config --get`) and what changes only the worktree and its own branch (`git add`, `git restore`, `git commit`, `git checkout -- a.py`, `git rebase main`) is as it was.
  Git that a script or another program runs (`make release`, `gh`, `npm version`, a hook) isn't seen.
  A command substitution (`$(...)` or backticks) is judged by the commands inside it, so `F=$(git diff --name-only | grep py); ruff check $F` runs straight away and `echo $(curl ...)` asks.
  It still asks when the substitution's output would be the program to run, or an argument to `find`, `sed`, `ps`, `ssh` or a command you allowed yourself, since that output could be an option that changes what the command does.
  For `git`, `ruff`, `sort`, `rg`, `tree`, `eslint` and `pyright` it asks too, unless the text comes after a `--` (`ruff check -- $f`) or from a git command that prints only names, as in the example (`git diff --name-only`, `git ls-files`, `git merge-base`, `git log --format=%h`, through `grep`, `head`, `tail`, `sort` or `uniq`).
  You can stop being asked for the parts a question names, for the session or always; that covers the program and its subcommand, so approving `npm install` doesn't approve `npm publish`.
- **What counts as only reading.**
  A command runs without a question, in every approval mode, when every part of it does:
  - `for`, `while` and `until` loops, when what they loop over and every command in them only read: `for f in a b; do git log -1 -- "$f"; done`, `while read l; do grep -c x "$l"; done < list.txt`.
    A redirect to a file in a command with a loop asks, and so does `go fmt`, `cargo fmt` or `npm run fmt` in one.
    A variable counts as every value it can have, so `for f in -delete; do find . $f; done` asks, and one read from a file or a command counts as any text.
  - `cd <folder> &&` and pipes between reads.
    After a `cd` out of the workspace, a redirect to or from a file asks, and so do git, tests and builds.
  - A setting with a plain word as its value (`FOO=bar`) before a program that runs none of the project's code (`ls`, `grep`, `git log`).
    It asks when the name is one that decides what runs or where settings are read from (`PATH`, `LD_*`, `DYLD_*`, `GIT_*`, `PYTHON*`, `HOME`, `SSH*`, anything ending in `PATH`, `PAGER`, `EDITOR` or `OPTIONS`), and before tests and scripts, which can read any setting (`UPDATE_GOLDENS=1 pytest`).
  - `ruff check` and `ruff format --check` or `--diff` on any path, and `pyright` on those in the workspace.
    A project whose ruff settings say `fix = true` has `ruff check` change files even so.
  - `ps`, also with a list of columns (`ps -axo pid,etime,command`).
    With an option that shows the environment of processes (`ps e`, `ps -E`) it asks.
  - Any of these with the project's own environment first in `PATH` (`PATH=<repository>/.venv/bin:$PATH pytest`), and a rule or a yes for a command covers it with that too.
    Any other `PATH=` asks.
    If `.venv/bin` or `node_modules/.bin` holds a program with the name of a system command (`ls`, `git`), that name asks, as it isn't the system's command that would run; a saved rule doesn't change that, a yes for the session does.
  - `modulus answer <session>` without an answer, `modulus events` without `--output`, and `rex capture` on this machine.
  - `rm -rf "$d"` of a folder the same command made with `d=$(mktemp -d)`, with nothing added to the path, when `d` is set only once.

  What can't be read for certain asks: a comment with a quote, an operator or `=` in it, `$'...'`, `$[...]`, a subshell, `&`.
- **Other machines.**
  A command run with `ssh host '...'` is checked like one here.
  The first read-only one (`ls`, `tail`, `ps`) on a host asks, and you can allow all read-only commands on that host at once; anything else there asks by program and host.
- **Destructive commands stand out.**
  Commands that delete, kill or overwrite (`rm -rf`, `pkill`, `git restore`) are labelled as such in the question, with the reason, and so are known traps, such as `ssh host 'pkill -f "name"'`, which also kills the remote shell running it.
- <a id="who-saves-rules"></a>**Only you save rules.**
  `yes, always` saves a rule only when the answer is yours: from the chat, `modulus attach`, or `modulus answer` in a terminal.
  From another session's agent it's refused and the question stays open; that agent can answer `yes`, or `yes, for this session` where that's a choice, or pass the question on to you.
  When Modulus can't tell who answered (`modulus answer` in a script, or a program of your own that answers a deployment's questions), a `yes, always` counts for the session, nothing is saved, and it says so.
  Every change to a `permissions.toml`, by a file tool or a command, asks you each time, and only your yes counts.
  `/permissions allow` saves a rule from the chat, `modulus attach`, or `modulus send` in a terminal; from another session's agent or a script without a terminal it's refused.
  The coder can't type into a pane whose chat has a question open that only you may answer, or that could save a rule. Ctrl-c always works, and when the chat can't be asked, nothing else is sent.
  This stops mistakes, not an agent set on getting around it: a script can hide what it runs, take `MODULUS_SESSION` out of its environment, pretend to be a terminal, type with another program (`tmux`), or write to the session's socket itself.
- **Rules that last.**
  `permissions.toml` in the home project, or `.modulus/permissions.toml` in a repository for a team to share:

  ```toml
  allow = ["npm install", "make *"]         # run without asking ("yes, always" adds rules here)
  deny = ["git push --force*", "rm -rf *"]  # never run, even when asked
  ask = ["npm publish", "read: ~/taxes"]    # only ever run with your yes, each time

  [workspace."/Users/me/code/app"]          # only in this repository
  allow = ["docker compose up"]
  ```

  A pattern without `*` covers the command and the command with more arguments.
  `web: example.com` is a site, `rex:open` opening Rex panes, `message: session <id>` messages to a session, and `mcp:<connection>:<server>:<tool>` a tool of a [connection](agents.md#connections-mcp-servers-added-from-the-chat), where `<server>` is a code for its command or address (`mcp:tracker:*:delete_issue` is that tool whatever the server); those, and folders outside the workspace, are only allowed by the home project's file, never by one that came with a repository.
  A deny rule wins over everything, including the commands that would run without asking, and an ask rule over everything but a deny.
  Both also see the command inside `env`, `sudo`, `timeout`, `xargs`, `bash -c '...'` and `ssh host '...'`, and past the options of `git` and `python`: a rule for `git push` is about `git -C ../app push` too.
  A file of rules that can't be read never switches its rules off silently: a running session goes on with the rules it last read there, with a warning.
  One that it never could read might hold any rule, so until you fix it you're asked about everything that needs approval, and the question names the file and what's wrong in it.
  `modulus verify` checks the lists too.
  `rex:<what> <pane>` is something done in a Rex pane the coder didn't open: `send`, `key <key>`, `read`, `close`, `wait` or `watch`, and the pane's ID (`block:...`) or its label. What you allow from a question goes by the ID, so it stays with that pane when its label moves to another one. A rule you write with an ID also counts when the coder uses the pane's label. An allow rule with a label counts only when the coder uses that label; a deny rule with one counts when it uses the ID too. When a pane can't be found, or several have the label, you're asked each time, whatever is allowed.
- <a id="always-asking-you"></a>**Always asking you.**
  What the `ask` list names is yours to decide each time.
  Nothing else lets it through: no allow rule, earlier yes, added folder, `@scope`, mode or sandbox, and not that it only reads.
  It holds for helpers, workers, background commands, `run_tests`, commands typed into a terminal pane (also in pieces, or brought back with the up arrow), and each part of a longer command.
  The question says which rule asks, and offers only `yes` and `no`. A yes counts once, for exactly that action.
  Only you can say yes: a coordinator can say no, or pass the question on to you.
  In an automatic turn, and in a worker, the question waits while the agent goes on with other work; with `-p`, a schedule or an API request the action is declined, and the agent is told the rule.
  Write the rule yourself, or say it in the chat ("always ask me before you publish"): the coder proposes the exact pattern, tried on a few commands so that you see which it catches and which it doesn't, and your yes saves it for this workspace or for every project.
  What no pattern can say ("before anything risky") stays guidance, which nothing enforces, and the coder tells you so.
  The patterns are those of `allow` and `deny`, and every file counts, also one that came with a repository.
  A folder rule (`read: ~/taxes`, `write: ~/app/migrations`) counts inside the workspace too, in a worktree of the same repository, and for a search of a folder around it. It's about the file tools, not about what a command reads or writes. `references` leaves out the files of such a folder, and says which.

  A rule sees the words of a command, not what happens when it runs.
  It can't see the same action inside a script or program with another name (`./release.sh`, `python3 -c ...`, a Makefile), a command that another one writes out (`echo git push | sh`), or what Modulus does itself (the flow's tests, commits and merge).
  A rule for a script (`scripts/deploy.sh`) counts however it's started (`bash`, `source`, `uv run`, its whole path), but not for its name alone after `cd scripts`.
  Name those scripts in rules of their own, and keep what must not happen from being possible at all: a token the coder doesn't have, a protected branch.
- **Broad rules don't count in auto mode.**
  A rule is broad when it names a program that can run or change anything, and not what: `python3`, `bash *`, `sudo`, `npx`, `npm run`, `make *`, `rm -rf`, `sed -i`, `git *`, or a pattern that starts with `*`.
  With `CODE_APPROVALS = "auto"`, what only such a rule covers goes on to the model, as if there were no rule, in automatic turns too.
  Rules that say what they run or change count as before: `git push`, `python3 scripts/build.py`, `npm run test`, `ssh build-server`.
  In the modes `ask` and `allow` broad rules count too, and a deny rule always does, however broad.
  `/permissions` lists the rules that are set aside, with the reason, and the first time that matters in a session, a line says so.
  Your `permissions.toml` isn't changed.
  `yes, always` isn't offered for something this broad, in any mode; `yes, for this session` is, and holds in auto mode too.
- **Deletes outside the workspace.**
  In every mode, a saved rule covers deleting something outside the workspace, the session's folder and temporary folders only when it names that path: `rm -rf ~/old-builds`, or `rm -rf ~/scratch/*` for what is in a folder (never `~/*`).
  Without such a rule the model decides in auto mode, and you're asked in the others.
  A target that can't be read from the command counts as outside: `rm -rf "$X"`, names from a pipe (`xargs rm`), or a relative path typed into a pane, whose folder isn't known.
  No saved rule covers a delete on another machine (`ssh box rm -rf /srv/old`), not even one for the whole host, since such a rule can't name a path.
  This looks at `rm`, `rmdir`, `unlink`, `shred`, `truncate`, `find`, `git rm`, `git worktree remove` and `rsync` with `--delete` or `--remove-source-files` in the command, not at what a script does.
- **Describing your setup.**
  In `auto` mode, you can tell the model that decides about your setup, in plain sentences, with an `[auto]` table in the home project's `permissions.toml`:

  ```toml
  [auto]
  environment = ["The staging server is staging.example.com, and is mine to break"]
  allow = ["Pushing flow branches to origin"]
  ask = ["Anything that touches the billing folder"]
  ```

  `environment` says what things are, `allow` what may go ahead without asking, and `ask` what you want to be asked about, even when you asked for it yourself.
  `ask` wins over `allow`.
  These count in automatic turns too.
  The model reads these sentences and judges by them, so they aren't as exact as rules, and nothing enforces them: use the `deny` list for what must never run, and the `ask` list above `[auto]` for what must always be asked.
  `/permissions` shows the `ask` sentences as guidance, apart from the rules that are enforced.
  They reach nothing that's decided before the model: deny rules, dangerous commands, secrets, and messages to other sessions.
  Nor does `ask` reach what runs without the model being asked: reading and editing files in the workspace, read-only commands and tests, and what a rule you saved covers, such as `allow = ["git push"]`.
  Only the home project's file counts: `[auto]` in a repository's `permissions.toml` is ignored, with a warning.
  Each list holds up to 20 sentences of up to 300 characters, since they're sent with every action the model judges.
  `modulus verify`, run in the home project, checks the table.
  In any project it also warns about an `[auto]` that's ignored in the `.modulus/permissions.toml` of the workspace.
  While something in it is wrong, only the sentences in `ask` count, and a warning says what to fix.
  The coder can't change the home project's `permissions.toml` without your yes to that change, in any mode.
- **Typing `/connect` into a chat is always yours to decide.**
  `/connect` adds a server that runs as you and can be given your keys. So when the coder types such a line into a Rex pane with `send_terminal`, you're asked each time, with only `yes` and `no`: also with `CODE_APPROVALS = "allow"`, with a saved rule, and in a pane it opened itself. In an automatic turn the question waits for you, and a worker's coordinator can't say yes to it.
  A line typed in pieces counts as one until Enter. While the pane shows a `/connect` line, you're asked about any text or Enter sent to it, since those could send the line or answer its questions. The coder reads the screen of a pane it didn't open only once you've let it type there, so the first time you may get two questions. A shell command that has a `/connect` line and runs a program that can type it (`rex`, `tmux`, `modulus` and the like) is asked about too.
  This isn't watertight. The coder's tools can't see a line that a script file types, that is encoded or put together inside a command, or that several shell commands (`rex send`) type in pieces. Those are approved like any other command, so with `"allow"`, or in the mode `ask` with a broad rule such as `rex *`, they run without a question.
- **Dangerous commands always ask.**
  Built-in checks catch destructive commands (`rm -rf /`, deleting `.git` or the workspace, `git push --force`, `git reset --hard`, `git clean -f`, `git checkout .`, `find . -delete`, `dd` to `/dev/`, `mkfs`, `curl ... | sh`, fork bombs, and similar).
  These always force a one-time `yes`/`no` confirmation with a warning, even when the command is allowed in `permissions.toml` or for the session.
- **The web, carefully.**
  `web_search` and `web_fetch` need approval for each site they reach, in the steps above (a `yes` covers the site for the session), and `web_fetch` never reads addresses on your machine or private network, even through a redirect.
  `WEB_FETCH = "allow"` stops asking, `"off"` turns it off.
- **A sandbox, if you want one.**
  With `SANDBOX = "on"`, commands run inside the operating system's sandbox (`sandbox-exec` on macOS, `bwrap` on Linux), able to write only in the workspace and temporary folders, and they run without asking: the sandbox contains them.
  Commands it can't contain still ask: dangerous or destructive ones, and ones that act on another machine (`ssh`, `scp`, `rsync`, `git push`, `docker`, `gh`, cloud CLIs, and network tools like `curl`).
  `SANDBOX_NETWORK = "off"` also cuts sandboxed commands off from other machines (localhost still works), and then network tools run without asking too.
- **Review, undo and rewind.**
  `/diff` shows what the last request changed, file by file, whether it was merged or not; `/review` goes through it hunk by hunk and takes back the hunks you choose, leaving the rest; `/undo` puts it all back; `/rewind` goes several requests back (the last 50 are kept) and asks before overwriting a file you changed yourself since.

These are guardrails against mistakes, not a security boundary: tests run whatever code the workspace holds.
Work on code you trust, or turn the sandbox on, or run Modulus in a container.

## What a job may do without asking

A job that needs a folder outside the workspace, or a Claude Code session to report to, can say so at the start of its request (since 0.57):

```
@scope read:~/notes/release claude:release-lead @task Prepare the release from the brief in ~/notes/release
```

- `read:<folder>` lets the job read, list and search that folder and what's in it.
  It never lets it write there.
  A relative path starts at the folder the chat was started in.
  The home folder and the filesystem root are refused.
- `claude:<session>` lets it message one [Claude Code session](running.md#messaging-claude-code-sessions-experimental), given by its whole name, its pid, its address (`uds:/...`) or the folder it works in.
  When several sessions share that name or folder, it lets the job message each of them.

Name as many as you need, on one line or several, with quotes around a value that has spaces (`read:"~/my notes"`).
`@task` or another route may come before or after it.
The chat shows what it granted, and what it couldn't grant and why; the request runs either way.
`/permissions` lists it while it lasts.

**How long it lasts.**
For the job: the request, its retries, and the automatic turns that follow it (a build that finished, a worker's report, your answer to a question).
A restart, `--continue` and `--resume` keep it.
Your next request in that task is another job and ends it, unless it starts with a `@scope` of its own, and so do `/new` and switching to another conversation.
A request with a `@scope` that you send while another runs waits its turn.

**What it doesn't change.**
Deny rules still refuse.
Files that may hold secrets ask every time, also in a folder you named, and a link that leads out of the folder isn't in it.
What you allowed for the session or for good counts before the scope.
Each action a scope let through is a line in `approvals.jsonl` with `"scope": "read:/..."`.

**Only you can give it.**
It counts in what you type in the chat, in `-p`, and in what a program of yours sends with `modulus send` or `modulus start`.
Nothing an agent wrote or read gives one: not a file, a tool's result, an automatic message or another session's.
A `@scope` that an agent sends to a session with its tools or a command is refused, and so is one sent to a session that reports to a coordinator.
An agent's commands are recognized by `MODULUS_SESSION` in their environment, which a command can remove, so this has the same limit as [what a coordinator can't approve](#coordinating-workers): don't add an allow rule for `modulus send` or `modulus -p`.

**It isn't passed on.**
A worker or a task that the job starts doesn't have the job's scope.
To give a worker one, type the request in the worker's own terminal.
Helpers that work inside the request, such as `explore`, have it.

## Coordinating workers

One chat can hand work to others: a coordinator (the one [`modulus`](modulus.md) escalates a big job to, or this agent when you ask it to) starts workers, gives them tasks, answers their questions and hears how each request ended.
Workers report by themselves, so the coordinator ends its reply and is woken when there's something to do.
It doesn't poll or read event streams.

1. **Start a worker.**
   Ask the agent to open one in a Rex pane.
   When its `open_terminal` command starts the code agent's chat, `modulus run code`, it adds `--reports-to <its own session>`.
   You can do the same in any terminal, with an id or a unique prefix from `modulus events --list`: `modulus run code --reports-to 3f2a`.
   The coordinator has to be live at that moment.
2. **Give it work.**
   `send_to_session` puts a request in the worker as if you typed it there.
   It waits its turn when the worker is busy, and `fresh=true` starts a new conversation first, for a new task.
   A coordinator can give a worker a brief with its request: the files that are its own, and limits in dollars and working time; work that stops at a limit stays on its branch.
3. **Answer its questions.**
   Each approval or question wakes the coordinator with all of its text: the full command, where it runs, what's destructive about it, and the choices.
   A coordinator that's at work sees it with its next tool results.
   The agent answers with `answer_session`, and the answer counts as yours.
   What is yours to decide it passes up (`pass_up=true`): you're notified, and the question stays open in the worker's pane.
   A coordinator that reports to another passes it to that one instead ([below](#coordinators-that-report-to-others)).
   You can always answer there yourself; the first answer wins.
4. **Hear how it ended.**
   One automatic message comes when a worker's request finishes (with the result, and whether the work was merged: the commit, or why not and where the work is), fails or is stopped.
   It also says what it cost, with the tokens it used when that's $0 because of a subscription, which tests ran and how they came out, which files changed, and what was left open: failures you chose to leave as known issues, and files that a review didn't read and its remarks, although it approved the change.
   When the agent reached its limit of tool rounds or its cost limit before it was finished, the message says that the work was cut short.
   A program finds the same as [fields](protocol.md#reports).
   Secrets are taken out.
   A worker that coordinates others doesn't report every progress note, but its next report has what it said meanwhile.
   When the review or the tests sent the worker's agent back, its last answer often says only what it put right, so the earlier answers follow it, marked as earlier, with what sent each back.
   A request that failed or was stopped has the answers it gave until then.
   The same message says what follows: the worker is idle (with nothing queued, or with monitors, helpers or other tasks that still run), the next queued message starts, or the queue waits for an answer.
   The coordinator is also told about a message it sent that was queued and never ran, and about work left when the worker's chat closes.
   These reports are kept on disk like questions, until a turn of the coordinator that was given them has ended.

**A worker's merges are queued.**
A worker doesn't wait for its merge.
Once its change is checked, reviewed and committed on its branch, the request ends with `Queued to merge`, naming the branch, and the worker can take its next part at once, in a new worktree that starts from the origin branch as it is then.
The merge goes on in the worker's session, which has to stay open for it.
A change that conflicts with the origin branch at that moment isn't queued: it goes back to the worker's lead agent, with the files named, to settle within the request.

- **The order.**
  Merges into one repository land one at a time, in the order they were queued, whichever session on the machine queued them.
  The whole suite runs once per change here too, when it's that merge's turn.
  When a change conflicts with one of the five nearest merges ahead of it, the answer names that branch and the files; it's queued all the same, since the one ahead may not land.
- **How it went** comes to the coordinator as a report of its own: merged, with the commit, or why not and where the work is (branch and folder), with the failing tests or the conflict and the command that brings the change into a new request.
  A failure of a queued merge, such as a conflict with commits made while it waited, doesn't go back to the worker's lead agent: the coordinator sends the fix to a worker.
  When your checkout is in the way (it's on another branch, or has uncommitted files that conflict), the report says that nothing is wrong with the change.
  A change that needed your uncommitted files is reported as applied to your checkout, uncommitted, and new files left out of the commit are named, with where they are.
- **Its time.**
  A merge may work for 2100 seconds, enough for two runs of the whole suite with a test command other than pytest.
  Pytest runs don't count: they have [limits of their own](#when-a-test-run-is-ended).
  Waiting for its turn, or for the machine's one full test run at a time, doesn't count.
- **The worktree** is removed once its merge has landed.
  After one that didn't, it stays like that of a stopped request: until nothing has touched it for a day, and with the branch kept then, or until its work has landed another way.
- **Stopping and closing.**
  Stopping the worker's next request doesn't stop the merge.
  While one is going, the worker's outcomes say so instead of `Idle, with nothing queued`, `/quit` asks first, and `/restart` and `/update` wait until it has ended.
  A worker that closes anyway stops its merges, and the coordinator is told that they didn't land and where the work is.
  It's told after a crash too, and the merges behind it go on.
- **What isn't queued:** a change with `MERGE_APPROVAL = "ask"` or a request not to commit, and every merge of a chat that reports to no one.
  Those are settled in the request, as described in [How it works](#how-it-works).
  If you turn on `MERGE_APPROVAL = "ask"` while a merge waits, it isn't merged, and the report says so.

<a id="coordinators-that-report-to-others"></a>**A coordinator that reports to another** has a job that outlasts its requests.
When a request of its ends while its workers are busy, the report says `request finished (done), but its job is still open`, with how many workers run, merge or wait for an answer.
Its automatic turns that only carry the job on aren't reported, unless the answer ends with a question.
`Job done` comes once, when no worker is at work and nothing is left to handle.
If nothing is at work but its plan has parts that aren't done, or its last request ended with a question, the report says that instead: it needs a message to go on.
So a part that was done but never ticked off keeps a job from being done.
[The protocol](protocol.md#jobs) has the exact rules.

**Its workers' questions go up one level at a time.**
Passed up, a question goes to the session it reports to, which sees who asked first and whom it passed; only the top one passes it to you.
The answer goes straight to the worker, and the levels between read it with their next message.
A dangerous command, or reading what may hold secrets, goes to you at once from any level, and no level can allow it.
If a coordinator is closed or crashes while it has a question, the question goes on to the next one up after about ten seconds (two minutes when it's restarting), or you're notified when there is none.

**No circles.**
A session can't report to one that reports to it, also not through others: `--reports-to` and `open_terminal` refuse that and show the chain.
A resumed session whose saved link would close a circle by now starts without it, and says so.

**The link** is saved with the worker's session, so it survives the worker's `/new`, `/restart`, `--continue` and `--resume`.
The coordinator keeps its workers through all of these too: they report to [its address](running.md#a-sessions-address-its-conversation-and-its-name), which stays the same.
`list_sessions` shows who reports to whom.

**Pending questions.**
A question is pending until it's answered or withdrawn, and is kept on disk until then.
A coordinator that was closed gets it when it's back, and one whose turn failed or was stopped gets it again.
One that was answered or withdrawn is never delivered, even if its wake-up was already queued.
`list_sessions` lists the pending ones, with those left to you or passed up marked.
Automatic turns count toward the [automatic work caps](running.md#background-watching-and-automatic-wake-ups); at a cap, questions and reports wait.
A worker that no longer needs an answer takes its question back (`withdraw_question`): it leaves the mailbox, and an answer that comes late is refused with the reason.

**What a coordinator can't approve.**
The worker's deny rules refuse before anything is asked.
A yes to a dangerous command, to reading what may hold secrets or Claude Code's transcripts, to what an ask rule names, to a change of the settings, or to typing a `/connect` line has to be yours, and so does a [`yes, always`](#who-saves-rules): `answer_session` refuses it, and so does `modulus answer` in a command that the agent of any session runs.
In a terminal of yours, `modulus answer` counts as your own answer, as `modulus attach` does.
Anywhere else it can't tell who answers: a plain yes counts, but saves nothing.
The agent's commands are recognized by `MODULUS_SESSION` in their environment, which a command can remove and a Rex pane doesn't have.
It stops a mistake, not an agent set on getting around it, so don't add an allow rule for `modulus answer` to a coordinator.

**Sessions that don't report to this one.**
For those, `watch_session` wakes the agent when the session finishes a request, asks something or closes, and when the watch itself ends.
A program that isn't a Modulus chat has no session to report to: it follows one with [`modulus events`](running.md#watching-answering-and-sending-from-a-program).

The details are in [Messaging between sessions](running.md#messaging-between-sessions).

### Where panes go

`open_terminal` places a pane by itself, unless the agent names a place:

- **A worker** (a command that starts a chat reporting to this session) goes to the right of the session's pane when it's the first.
  Each next one goes below the last worker that is still open.
  They form one column, evened out in height each time one is added, and the coordinator's pane keeps its size.
  Only borders between workers move: a pane of another kind in the column keeps its height.
- **Any other pane** goes to the right of the session's pane.
- **A named place** always wins: `anchor` is the block ID or label of any pane, and `direction` is `right` (the default), `left`, `above` or `below`.
  With only a direction, the anchor is the session's pane.

A named anchor that is closed is an error.
When a pane is anchored at one this session didn't open, the question that asks for your approval names it.
The new pane takes half of that pane's space, and nothing is typed into it or read from it.
If you chose not to be asked about opening panes, that covers these too.

## Speed and cost

The price of a coding request is mostly its prompt (everything read so far, resent with every model call) times its number of turns.
The coder is built around that:

- **The right model for each part.**
  Routing, searching, answers, small changes, commits, and delegated worker edits on the cheap tier; the lead agent on the mid tier; the reviewer on the strong tier, where careful judgment matters most.
- **Find before reading.**
  `search` can list only the matching files, `outline` shows a file's structure, and `read_file` reads part of a file; broad surveys go to `explore`, which reports back a summary rather than filling the lead's context.
- **Fewer turns.**
  Read-only tool calls asked for in one turn run at the same time, independent edits go in one turn, and the tests run once after a change (and on the old snapshot only when something fails).
- **Lighter questions.**
  The agents that answer questions and search get a pointer to the repository's guide rather than the guide itself, and read it only when a question needs it: a simple question costs about a third of what a change does per model call.
  The chat history each request replays is capped (`max_history_chars`), so a long chat doesn't make every request dearer.
- **Shorter prompts.**
  Older tool results are cleared once a request's prompt reaches its limit (`compact_at`), and the work is summarized by the cheap tier if that's not enough.
- **Budgets.**
  Each request may spend $5 (`max_cost` in `flows/coding.toml`); `/budget` changes it for a chat.
  A helper agent's spending counts toward the lead's.
  At a limit it asks whether to raise it.

Measured on this repository in December 2026 (Gemini 4 on Vertex AI, the default tiers), against Claude Code on the same four tasks, each in a fresh clone and graded by hidden checks: a planted bug, a new command-line option with a test, a formatting fix with tests, and a question about the code.

| | Passed | Time | Cost |
| --- | --- | --- | --- |
| `modulus run code` | 4/4 | 3m 27s | $0.19 |
| Claude Code | 4/4 | 4m 15s | $1.37 |

The tasks are the first four cases in [`evals/code.toml`](../evals/code.toml) (`bug_duration`, `verify_quiet`, `money_negative`, `question_safe`); the file has grown more since.
Measure it yourself, on your models, after any change: `modulus eval evals/code.toml`.
To compare what the same tasks cost with Claude Code and with a version of Modulus, on the `claude_code` provider, use `python evals/efficiency/run.py`: it counts both from the transcripts Claude Code keeps.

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
| `EDIT_DIAGNOSTICS` | `on` (default): `edit_file`, `multi_edit` and `write_file` say in their result what the edit broke: a syntax error in a Python, JSON or TOML file, and, where the repository's checks use ruff, ruff findings the edit introduced (not ones already there). They also say which errors the edit caused in the edited file and in others, such as the callers of a function whose signature changed: see [Errors an edit causes](#errors-an-edit-causes). `off` to stop all of it. |
| `TEST_SCOPE` | Which tests a change runs. `auto` (default): the check runs the tests nearest to the changed modules, for at most 2 minutes (more for a small change on a busy machine), and the whole suite runs once, at the merge, on what lands; where no merge follows (no branch to merge, a request not to commit, `MERGE_APPROVAL = "ask"`), the check runs the whole suite. A small change, up to `SMALL_CHANGE_LINES` (40) lines of code in up to 3 files with tests and docs not counted, is settled by its related tests when they all pass in that time and reach every changed module: the whole suite runs on it only when your branch moved before the merge. `related`: those tests whenever there are some, even when they don't reach every changed module, for a change of any size. `full`: the whole suite at the check, and again at the merge when your branch moved. A change to documentation only, or none at all, runs no tests at the check. `/tests` changes it for a chat. |
| `RULE_TESTS` | Test files, as paths from the repository's top folder, that the check always runs with the tests it picks for a change: `["tests/repository/test_conventions.py"]`. For tests of rules for the whole repository (file sizes, golden files, conventions), which a change can break without a test of its own noticing. Empty by default, and for pytest only. They run once per check, within its time limit, and also on a revision. Alone they don't settle a change. A change to documentation only runs none, and where the check runs the whole suite they are part of that. A file that isn't there is named in the check's result. The setting is for every repository you use the code agent in, so when none of the files is there, it's taken to be about another repository and nobody is told, also when you renamed them all. |
| `TEST_NO_PROGRESS` | How many seconds a pytest run that has to finish may go without a test finishing before it's ended (`720`, 12 minutes): see [when a test run is ended](#when-a-test-run-is-ended). Raise it for a project where one test takes longer. |
| `TEST_PARALLEL` | `auto` (default): when the check runs a Python repository's whole suite with the detected pytest command and the project has pytest-xdist, it runs on every core (`-n auto`); runs of a few related test files stay serial, and more than three of them, or more than 50 test functions, use up to four cores, in `run_tests` and in the check when a merge follows. `off` to run them all serially. |
| `CHECK_COMMANDS` | Static-check commands run before tests on changed files (empty: detected from project configs such as `ruff`, `pyright`, `mypy`, `tsc`, `eslint`; `CODE_CHECK_COMMANDS` overrides it). |
| `REVIEW_LINES`, `REVIEW_ROUNDS` | When the reviewer reads a change (60 lines, tests and docs not counted; `0` never), and how many times per request (1). |
| `CODE_APPROVALS` | How actions get approval: `auto` (default) has a cheap-tier model let through what you asked for and ordinary work, may send the agent another way once, and asks you about the rest; `ask` asks you about each; `allow` runs ordinary actions in the workspace without asking (destructive ones still ask), and treats what writes outside it, or may, as `auto` does. Dangerous commands and secret files ask in every mode. `classifier` is the old name of `auto`. `/permissions mode` or `Shift+Tab` changes it for a chat. The default was `ask` before 0.51; a home project that still has it [moves to `auto`](projects.md#the-home-project) with 0.57. See [Safety and permissions](#safety-and-permissions). |
| `UNATTENDED_APPROVAL_POLICY` | Who decides on what needs approval in an automatic turn: `classifier` (a model first, and the rest waits for you) or `deny` (all of it waits). Not set, it's `deny` with `CODE_APPROVALS = "ask"` and `classifier` otherwise. See [Running](running.md#questions-that-wait-for-you). |
| `WEB_FETCH` | `ask` (each site needs approval, as `CODE_APPROVALS` says), `allow` or `off`. |
| `SANDBOX` | `on` to run commands in the operating system's sandbox, without asking about the ones it contains. |
| `SANDBOX_NETWORK` | `off` to keep sandboxed commands from reaching other machines (default `on`). |
| `CLAUDE_LISTEN` | `off` to stop chats listening for messages from Claude Code sessions on this machine (default `on`; experimental). |
| `MERGE_APPROVAL` | `ask` to see each change (its files and line counts) and approve it before it merges into your branch: `merge`, `keep it on its branch`, or say what to change. With no one to ask, the change stays on its branch. Default `off`. |
| `COMMIT_COAUTHOR` | The co-author added to its commits (default `Modulus <modulus@flybyrobotics.com>`; `""` for none). |
| `COORDINATOR_EDITS` | What the coordinator of a big job may change in the repository itself (default `docs, version, notes`; `""` for nothing). See [The coordinator](modulus.md#the-coordinator). |

`CODE_WORKSPACE` in the environment points it at a folder other than the one you're in.

## Making it yours

The code agent is files in `~/.modulus`: `agents/code*.toml`, `flows/coding.toml` (the work), `flows/code.toml` (a terminal chat that runs `coding` and answers), `functions/code.py` and `functions/code_tools/` (its tools and the flow nodes that run without a model) and `prompts/code*.prompt`.
Change a prompt, swap a model, add a tool or an MCP server, add a node to the flow; `modulus config code` opens it all as node graphs.
A newer Modulus updates these files itself when `modulus` starts: a file you haven't changed is replaced, one you changed gets the new version's changes merged in, and when the two collide yours is kept and the new one saved beside it as `<file>.new`, which [every start says until you've settled it](projects.md#when-an-update-meets-your-edits).
Files a newer version adds are added.
A home made before Modulus 0.30 doesn't know which of its files you changed: its Python tools (`functions/`) are replaced, your copy kept as `<file>.old`, and any other file that differs is kept with the new one beside it as `<file>.new`; once you've settled that, later updates merge.
Nothing changes while another Modulus session uses the home project; when that leaves it behind this version, `modulus` says so as it starts.
`modulus update` upgrades Modulus itself and then does the same; `modulus update --reset-home` replaces them all with this version's instead, keeping your `modulus.toml`.

To judge a change, run the eval before and after: `modulus eval evals/code.toml --runs 3` prints pass rate, time and cost per task, compared with the last run.
