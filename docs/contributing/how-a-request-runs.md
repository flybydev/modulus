# How a request runs

What happens between a project's files and an answer, for people and coding agents who are about to change Modulus. [AGENTS.md](../../AGENTS.md) has the short version, the conventions and how to test, and [Where things live](where-things-live.md) the files of each part.

1. **Parse.** `core/project.py` (`load_project`) reads every file with `core/parser.py`
   (`TomlParser`) into the dataclasses in `core/models/`. A file that can't be parsed is recorded
   in `project.errors` rather than stopping the load. `@var:` and `@env:` in a provider's `type`
   and an LLM's or embedding's `model` are resolved here, so everything after sees real values.
2. **Check.** `core/verify/` holds every config check (with a thin CLI wrapper in
   `cli/commands/verify.py`). `modulus verify`, `modulus run`, the editor's issues badge and Modulus
   Flow all use it. `modulus run` checks once as it starts: the first build takes the project it checked,
   unless a file changed since (`LoadedProject` in `core/serving/live.py`). Every reload loads and checks again.
3. **Build.** `core/build.py` turns configs into runtime objects. `registry.py` maps a provider
   `type` to its Provider, LLM and EmbeddingModel classes, by name: importing them imports the
   provider's SDK, so that waits until one is built, and in `modulus run` with a terminal chat until its
   prompt is up (`LazySDK` in `core/lazy.py`, `sdks_later` in `registry.py`, `LiveDeployment.load_sdks`;
   `tests/core/test_startup.py` checks this, and that starting Modulus loads no SDK, web stack or numpy).
4. **Serve.** A flow with triggers is served: `Project.flow_service` (`core/project.py`) turns its
   triggers into an internal service config (one copy of the flow per trigger, without the
   triggers), `core/serving/live.py` keeps it running and reloads it in place (`modulus apply`, the editor's
   Apply), and `core/serving/deployment.py` (the internal runtime, kept from before 0.23) starts
   runs, records them, resumes them, and calls the trigger's conversation hooks.
   `core/serving/fastapi_runtime.py` serves HTTP triggers on their ports, and `terminal/` is the
   terminal chat. Reply nodes run inside the flow like any node (`core/reply.py`).
5. **Run a flow.** `core/resources/flow/` schedules nodes: joins, conditions, routes, loops capped
   by `max_rounds`, retries, `on_error`, and subflows. `Flow.run` (`engine.py`) goes from batch to batch
   of ready steps: `batch.py` runs one, `steps.py` runs a step, and `delivery.py` passes on its answer.
   `FlowRun` (`run.py`) is what one run has done so far; it's checkpointed (`core/runs.py`) after every
   node, so a stopped run can resume.
6. **Run an agent.** `core/resources/agent/` runs the tool loop: recall memories, call the LLM,
   run tools, save the exchange, emit progress events. `Agent.message` (`agent.py`) prepares the request
   and saves the exchange, and `loop.py` has the steps in between in order, each in a module of its own. It charges each call's cost to a `Budget`
   chain (agent inside the flow, sub-agent inside its caller) and stops at `max_cost`, shortens long
   requests at `compact_at`, and runs agent tools (`AgentTool`: another agent as a tool, its events
   nested under the caller's). LLM adapters only translate the neutral types in
   `core/resources/llm/messages.py` to and from their provider's format.
