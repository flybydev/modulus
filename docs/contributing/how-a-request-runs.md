# How a request runs

What happens between a project's files and an answer, for people and coding agents who are about to change Modulus. [AGENTS.md](../../AGENTS.md) has the short version, the conventions and how to test, and [Where things live](where-things-live.md) the files of each part. Paths here are relative to `modulus/`.

## From files to a running flow

1. **Parse.** `load_project` (`core/project.py`) reads every file with `TomlParser` (`core/parser.py`)
   into the dataclasses in `core/models/`. A file that can't be parsed is recorded in `project.errors`
   rather than stopping the load. `@var:` and `@env:` in a provider's `type` and an LLM's or embedding's
   `model` are resolved here, so everything after sees real values.
2. **Check.** `core/verify/` holds every config check. `modulus verify` (`cli/commands/verify.py`),
   `modulus run`, the editor's issues badge and Modulus Flow all use it. `modulus run` checks once as it
   starts: the first build takes the project it checked, unless a file changed since (`LoadedProject` in
   `core/serving/live.py`). Every reload loads and checks again.
3. **Build.** `core/build.py` turns configs into runtime objects. `core/resources/registry.py` maps a
   provider `type` to its Provider, LLM and EmbeddingModel classes, by name: importing them imports the
   provider's SDK, so that waits until one is built, and in `modulus run` with a terminal chat until its
   prompt is up (`LazySDK` in `core/lazy.py`, `sdks_later` in `registry.py`, `LiveDeployment.load_sdks`).
   `tests/core/test_startup.py` checks this, and that starting Modulus loads no SDK, web stack or numpy.
4. **Serve.** `modulus run` (`cli/commands/run.py`) picks the flow, and `cli/serve.py` serves it. With `-p`,
   `cli/headless.py` answers one request instead and exits. `Project.flow_service` turns a flow's triggers
   into an internal service config: one copy of the flow per trigger, without the triggers.
   `LiveDeployment` (`core/serving/live.py`) keeps it running and reloads it in place (`modulus apply`, the
   editor's Apply).

## From a message to an answer

5. **Take the request.** HTTP triggers come in through `core/serving/fastapi_runtime.py`, and what a person
   types through the terminal chat (`RequestMixin.run_request` in `terminal/tasks/request.py`). Schedules and
   polls have nobody asking: `core/serving/sweeper.py` starts their runs. All of them go through
   `Deployment.push` (`core/serving/deployment.py`), one request from start to end: it records the run
   (`core/runs.py`), calls the trigger's conversation hooks, and runs the flow.
6. **Run the flow.** `Flow.run` (`core/resources/flow/engine.py`) goes from batch to batch of ready steps:
   `batch.py` beside it runs one, `steps.py` runs a step with its retries and time limit, and `delivery.py`
   passes on its answer along edges and routes, or its error to `on_error`. Loops are capped by `max_rounds`.
   `FlowRun` (`run.py`) is what the run has done so far. It's checkpointed after every node, so a stopped run
   can resume. Reply nodes run like any other node, and send the answer out (`core/reply.py`).
7. **Run an agent.** `Agent.message` (`core/resources/agent/agent.py`) recalls memories, prepares the request
   and saves the exchange. In between, `loop.py` asks the model, runs the tools it calls and asks again, until
   it answers. Each step of that loop is in a module of its own: the limit of rounds (`rounds.py`), the
   call to the model (`model_call.py`), tool calls (`tool_calls.py`), shortening at `compact_at`
   (`compaction.py`) and saving the work so far (`checkpoint.py`). `stopping.py` and `watchdog.py` have what
   can end a request from outside. Each call's cost is charged to a chain of budgets (`budget.py`), the
   agent's inside the flow's, and a helper's inside its caller's, and the work stops at `max_cost`. An agent can be
   another one's tool (`AgentTool` in `subagent.py`): its events show nested under the caller's.
8. **Call the model.** The LLM adapters in `core/resources/llm/` only translate the neutral types in
   `messages.py` there to and from their provider's format.

Each step reports what it does as progress events. The terminal chat, the chat page and traces all show the same ones.

## A flow that changes code

A flow with `isolation = "worktree"`, like the code agent's (`flows/coding.toml` in `templates/home/`), works in a git worktree on a branch of its own:

- `open_flow_worktree` (`core/git/flow_worktree.py`) makes the worktree when the flow starts, or finds the one of a run that resumes. While the flow runs, `WORKSPACE_OVERRIDE` and the `ORIGIN_*` variables (`core/resources/agent/workspace.py`) tell tools where to work and where the work came from.
- The flow's own steps check the change, commit it and merge it. For the code agent they are in `templates/home/functions/code_tools/`, in `checks/` and `git/`.
- `merge_flow_branch` (`core/git/merging.py`) brings the branch into the person's checkout, and puts aside and back what they haven't committed. Merges of several sessions wait for each other in `core/git/merge_queue.py`.
- A worktree with work that didn't land is kept, or its branch is. `core/git/tidying.py` clears away what has landed when a later flow starts.

## Several sessions

Each terminal chat listens on a local socket (`core/sessions/server.py`), where other sessions, `modulus attach` and `modulus send` reach it (`core/sessions/bus.py`). What must not get lost waits on disk until it's handled: messages to a session (`messages.py` there), and a worker's questions and results for its coordinator (`reports.py`). The chat's side of this is in `terminal/sessions/`.
