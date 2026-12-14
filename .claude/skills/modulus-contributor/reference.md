# Modulus reference: where things live, and the test files

AGENTS.md keeps a one-line pointer to this file.

## Skills a change needs

- **Python 3.11+** with dataclasses, type hints and `typing`. Threads (not asyncio) run flows and agents. The FastAPI server is the only async code.
- **TOML** and how `tomlkit` keeps formatting: needed for the parser and anything in `editor/document.py`.
- **LLM APIs**: tool calling, streaming, prompt caching and stop reasons in the OpenAI Responses API, the Anthropic Messages API, Ollama's chat API and Google's `google-genai` SDK (Gemini API and Vertex AI). Read the provider's current docs rather than relying on memory: these APIs change often, and new models arrive every few weeks. For example, the Anthropic API rejects sampling parameters, current Claude models reject edited history under their thinking blocks (so compaction drops `Message.raw` and rebuilds turns), and Gemini 3 and later reject tool calls sent back without their thought signatures.
- **Cost and model choice**: the price of a request is mostly its prompt tokens times its turns, so caching, compaction and handing work to cheaper agents matter more than shaving output.
- **JSON Schema**: tools describe their parameters with schemas generated from Python type hints in `core/resources/tool.py`.
- **Graph scheduling**: the flow engine's DAG-plus-loops model (described in `flow.py`'s docstring) before touching how steps run.
- **Embeddings and vector search** with numpy, for `core/resources/memory/local.py`.
- **Plain DOM JavaScript and CSS** for the editor and chat page, with no framework.
- **FastAPI and HTTP streaming** (newline-delimited JSON) for the deployment server and chat page.
- **Docker and Ollama** for the container, including NVIDIA Jetson GPUs (see the `Dockerfile` header).

## Where things live

| Area | Files |
| --- | --- |
| CLI entry and commands | `modulus/cli/main.py`, `modulus/cli/commands/*.py`, `modulus/cli/pick.py` |
| `modulus run` for one request (`-p`), `--continue`, `--resume`, a project's first-run setup (`[setup]`: providers, keys, models); `modulus` (default alias for `modulus run code`) | `modulus/cli/commands/run.py`, `modulus/core/sessions.py`, `modulus/cli/setup.py`, `modulus/core/setup_detect.py`, `modulus/cli/commands/code.py` |
| Config dataclasses and parsing | `modulus/core/models/`, `modulus/core/parser.py`, `modulus/core/project.py` |
| Config checks | `modulus/core/verify/` (`resources.py`, `agents.py`, `flows.py`), thin CLI wrapper `modulus/cli/commands/verify.py` |
| Building runtime objects | `modulus/core/build.py`, `modulus/core/resources/registry.py` |
| Shared worktree and process helpers | `modulus/core/worktree.py`, `modulus/core/process.py` |
| Providers, LLMs, embeddings | `modulus/core/resources/{provider,llm,embedding}/` |
| Agent loop, agent tools, budgets, compaction | `modulus/core/resources/agent/` (`budget.py`, `loop.py`, `subagent.py`) |
| Prices and cost | `modulus/core/resources/llm/prices.py` (built-in prices; `[prices]` in modulus.toml) |
| Asking the person running a request | `modulus/core/resources/human.py` (`ask_user`; the terminal chat answers) |
| Lifecycle hooks (`[[hook]]` shell commands around requests and tool calls, workspace approval) | `modulus/core/hooks.py` (`HookSet`), `Agent._run_hooks` in `modulus/core/resources/agent/loop.py` |
| Images (`/image`, clipboard paste, attachments to a message) | `modulus/core/resources/attachments.py` |
| Attaching to a running session (`modulus attach`, interactive or `--read-only`) | `modulus/core/session_bus.py`, `modulus/core/resources/runtime/terminal/attach_app.py` |
| Automatic wake-ups and agent-started tasks | `modulus/core/resources/inbox.py` (`TaskInbox`, `with_inbox`, `with_spawner`; interactive terminal chat) |
| Tools from Python functions (JSON Schema from type hints) | `modulus/core/resources/tool.py` |
| Tools from MCP servers (a small JSON-RPC client, stdio and streamable HTTP) | `modulus/core/resources/mcp.py` |
| Skills (SKILL.md folders, auditing, registry, `load_skill` tool) | `modulus/core/skills/` (`loader.py`, `audit.py`, `registry.py`) |
| Memory (conversation, numpy vector store, persistent notes, memory tools) | `modulus/core/resources/memory/` (`notes.py`) |
| Flow engine | `modulus/core/resources/flow/` (`graph.py`, `routing.py`, `engine.py`) |
| Node types (manifest loading, templates) and built-ins | `modulus/core/nodes/__init__.py`, `modulus/core/nodes/text.py`, `modulus/core/nodes/builtin/<type>/` |
| Deployment graph, HTTP server, chat page, terminal chat | `modulus/core/resources/deployment.py`, `modulus/core/resources/runtime/`, `modulus/core/resources/runtime/terminal/` (`chat.py`, `task.py`, `task_runner.py`, `textual_app.py`) |
| Fullscreen TUI dashboard (`/dashboard`: machine telemetry, models/costs, tasks) | `modulus/core/resources/runtime/dashboard/` (`telemetry.py`, `inspector.py`, `view.py`, `loop.py`) |
| Terminal status and restart (OSC 7501, OSC 7577) for terminals like Rex | `modulus/core/resources/runtime/terminal_protocols.py` |
| Crash log recording, secret scrubbing, and crash handlers | `modulus/core/crash.py` |
| Live reload, pause and resume, run history (`modulus runs`, `replay`) | `modulus/core/live.py`, `modulus/core/runs.py`, `modulus/cli/commands/runs.py` |
| Document reading and PDF writing (no libraries for PDF output) | `modulus/core/documents.py`, `modulus/core/pdf/` (`writer.py`, `layout.py`, `charts.py`) |
| Node editor server (file API, comment-preserving TOML patching, Test pane proxy) | `modulus/editor/server.py`, `modulus/editor/document.py`, `modulus/core/testing.py` |
| Node editor UI | `modulus/editor/static/kinds.js` (field schemas per block), `state.js` (state, `h()` helper, schema helpers), `graph.js` (graph model, history, copy and paste), `api.js` (load and save), `canvas.js` (layout, viewport, rendering), `inspector.js` (inspector, prompt and file editors), `interaction.js` (menus, pointer, keyboard, boot), `library.js` (sidebar, file cache, wiring of buttons) |
| Home project template: the code agent and Modulus Flow | `modulus/templates/home/` (`functions/code.py`, `functions/code_tools/` (`repomap.py`: the `repo_map` tool and the prompt's map; `rewind.py`: `/undo` and `/rewind`; `git_flow.py`: flow branches and `merge_to_origin`), `functions/flow.py`, `agents/code*.toml`, `agents/flow*.toml`, `flows/code.toml`, `flows/build.toml`, `prompts/`) |
| Evals (`modulus eval`) and the code agent's benchmark tasks | `modulus/core/evals.py`, `modulus/cli/commands/eval.py`, `evals/code.toml` |
| Example project | `examples/memory/` (see `examples/README.md`) |
| Container | `Dockerfile`, `docker/entrypoint.sh`, `docker/flyby-service/` |
| Running an example natively on a Mac | `scripts/run-local.sh` |

## Test files, one per area

`test_flow.py`, `test_flow_properties.py`, `test_faults.py`, `test_resume_properties.py`, `test_replays.py` (with `tests/replay.py` and `tests/replays/`), `test_llm_golden.py` (with `tests/golden/`), `test_nodes.py`, `test_subflows.py`, `test_editor.py`, `test_memory.py`, `test_live.py`, `test_runs.py`, `test_home.py` (home project and Flow), `test_code.py`, `test_agent_tools.py`, `test_cost.py`, `test_context.py`, `test_human.py`, `test_wakeups.py`, `test_vars.py`, `test_setup.py`, `test_speed.py`, `test_terminal_protocols.py`, `test_terminal_input.py`, `test_terminal_commands.py`, `test_terminal_parallel.py`, `test_terminal_tasks.py`, `test_terminal_btw.py`, `test_dashboard.py` (with shared helpers in `tests/tui_helpers.py`), `test_textual_ui.py`, `test_ui_contract.py` (with `tests/golden/ui/`), `test_watchdog.py`, `test_critical_fixes.py`, `test_crash.py`, `test_documents.py`, `test_pdf.py`, `test_evals.py`, `test_mcp.py`, `test_skills.py`, `test_gemini.py`, `test_anthropic.py`, `test_repo_map.py`, `test_hooks.py`, `test_rewind.py`, `test_step_checkpoints.py`, `test_images.py`, `test_attach_app.py`, `test_merge_origin.py`, `test_conventions.py`.
