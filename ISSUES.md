# Issues

Problems found while working on Modulus. Update an entry when it's fixed or changes.

## Critical issues

- **Unhandled `_SteerNow` on the final forced-answer turn (`modulus/core/resources/agent.py:744`).** Inside the main tool loop, `chat()` is wrapped in `try ... except _SteerNow:`, but the final forced-answer `chat()` call after the loop exits (on stuck, budget exhausted, or `max_iter` reached) is not. If `steer_requested()` becomes true while streaming that final turn, `on_delta` raises `_SteerNow` and crashes the agent and flow.
- **Unsynchronized `Budget.charge()` and `Budget.exceeded()` across parallel sub-agents (`modulus/core/resources/agent.py:126-140`, `687-691`).** Parallel `read_only` or `worktree` `AgentTool` calls share `caller.budget` across `ThreadPoolExecutor` threads and mutate `budget.spent += dollars` without a lock, risking lost cost updates or missed budget limits.
- **Unsynchronized `stdin.write()` in MCP `_Stdio.send()` (`modulus/core/resources/mcp.py:74-78`).** `self.process.stdin.write(...)` and `flush()` run outside `self.lock`. Concurrent `read_only` `MCPTool` calls against the same server can interleave writes and corrupt JSON-RPC framing.
- **Shared `Agent.adopt()` race in parallel flow steps (`modulus/core/resources/flow.py:746`, `839-843`).** Parallel steps in `Flow._run_impl()` call `agent.adopt(ran)` without synchronization; if two parallel steps share an `Agent` instance, they concurrently mutate its `last_*` attributes.
- **Unprotected concurrent access to `LocalMemory` (`modulus/core/resources/memory/local.py:36-165`).** Unlike `LocalConversationMemory`, `LocalMemory` has no lock around `_items`, `_vectors`, or `_save()`. Concurrent `add()`, `delete()`, `search()`, or `sync_sources()` calls can desynchronize in-memory state or corrupt `items.jsonl` and `vectors.npy`.
- **Unsynchronized `Deployment.runs` dictionary (`modulus/core/resources/deployment.py:172, 203, 208`; `modulus/core/live.py:220`).** Concurrent request threads and `stop()` / `summary()` mutate and iterate `runs` without a lock.
- **Unauthenticated stop and memory endpoints on `0.0.0.0` (`modulus/core/resources/runtime/fastapi_runtime.py:203-209, 333-385, 403`).** `POST /_modulus/deployments/{name}/stop` (and `/{run_id}`) and the `/_modulus/memory/...` routes do not check `TOKEN_HEADER`, unlike reload/test/start routes. Because `FastAPIServer` binds to `0.0.0.0` by default, any unauthenticated network client can stop active runs or read, modify, and delete agent memories.
- **Unchecked `Content-Length` and JSON parsing in editor server (`modulus/editor/server.py:430-432`).** `_body()` parses `Content-Length` with `int(...)` and `json.loads(...)` with no size cap and no `ValueError`/`JSONDecodeError` handling, allowing unhandled 500s on malformed input or memory exhaustion on oversized payloads.

## Warnings

- **Publishing to PyPI relies on the `pypi` environment's required reviewer.** The environment has
  no deployment branch or tag policy, and `.github/workflows/publish.yml` also runs on
  `workflow_dispatch`, which skips the tag and version check. Anyone with write access could
  dispatch it from a branch. Removing the reviewer without restricting the environment to `v*`
  tags (which only admins can create) would let them publish.
- **Run traces leave out cache writes.** Each turn in a trace records `input_tokens`,
  `cached_input_tokens` and `output_tokens`, but not `cache_write_tokens`
  (`modulus/core/resources/agent.py`, around line 615). The turn's `cost` does include cache writes,
  but a token breakdown built from traces can't be checked against a Claude bill.
- **Hardcoded per-tool-call budget cap ($0.75) and limited budget customization.** Some tool calls
  max out at $0.75 even when the session and run budgets are set much higher. Budget limits need
  more robust handling and customization options exposed through Modulus code rather than relying on
  hardcoded per-call caps.
- **`Flow._run_node()` ignores `cancel` while waiting on `step.timeout` (`modulus/core/resources/flow.py:1000`).** Unlike `_run_subflow()`, which polls `cancel.is_set()`, `_run_node()` blocks on `worker.join(step.timeout)` directly, so a cancelled request waits until the full timeout expires.
- **`Agent._compact()` and `_summarize()` ignore `cancel` and `deadline` (`modulus/core/resources/agent.py:455-458, 480`).** Compaction LLM calls are made without `timeout` or `cancel` propagation, so a cancelled or near-deadline request can hang during compaction.
- **`AgentTool._run_in_worktree()` silently falls back to the main workspace (`modulus/core/resources/agent.py:839-842`).** If `git rev-parse --show-toplevel` fails, it runs the sub-agent in the main workspace instead of raising an error, bypassing `isolation = "worktree"`.
- **Partial batch loss when a parallel flow step fails (`modulus/core/resources/flow.py:844-847`).** When `finish(done)` raises `FlowError` for one step in a parallel batch, remaining completed steps in that batch are not appended to `trace` or `final`, and their memories are not saved.
- **Unbounded caches and concurrent file writes in deployment and flow (`modulus/core/resources/deployment.py:70-75, 253-258`; `modulus/core/resources/flow.py:96-105`).** `SessionLocks._locks` and `_functions` never evict old entries (`_functions` is also unsynchronized), and `Deployment._receive()` writes to `file` nodes without a lock so concurrent requests can interleave or overwrite each other.
- **Fixed `.tmp` path in `RunRecord.save()` (`modulus/core/runs.py:68-70`).** Using `self.path.with_suffix(".tmp")` instead of a unique temp file can collide under concurrent saves to the same run record.
- **Ollama client socket leaks (`modulus/core/resources/provider/ollama_provider.py:46`; `modulus/core/resources/llm/ollama_llm.py:91, 104-105`).** `list_models()` allocates a new `ollama.Client` without closing it, and `OllamaLLM.chat()` leaks a newly allocated client when `timeout` is set without `cancel`.
- **`OpenAIProvider` passes empty string `api_key` (`modulus/core/resources/provider/openai_provider.py:20`).** Unlike `AnthropicProvider` (`self.api_key or None`), `OpenAIProvider` passes `""` directly to `OpenAI(...)` when an env var is empty.
- **`embed_batch([])` sends empty requests (`modulus/core/resources/embedding/openai_embedding.py:24-29`, `gemini_embedding.py:20-25`, `ollama_embedding.py:20-25`).** Empty text lists are not short-circuited and are sent to providers, which reject them with 400 errors.
- **Unbounded `threading.Timer` spawning in `TerminalReports.status()` (`modulus/core/resources/runtime/terminal_protocols.py:124-127`).** Repeated status updates within `MIN_INTERVAL` spawn a new timer thread on every call without cancelling the previous timer.
- **Unhandled malformed JSON/input in runtime and editor routes (`modulus/core/resources/runtime/fastapi_runtime.py:373`; `modulus/editor/server.py:314-317, 371`; `modulus/editor/document.py:184-185`).** `add_to_memory` raises 500 on invalid or non-object JSON; `Project.rename()` does not check if the source exists; `Project.create(..., copy=...)` does not validate `copy` or check existence; `to_item()` does not catch `tomlkit` `ParseError` on invalid `$toml` values.
- **Dynamic tool loading and shared memory scoping (`modulus/core/build.py:174, 192-193, 295-298`).** `load_function()` reuses the same module name `"_modulus_dynamic_module"` and does not check `spec is None`; `_shared_conversations` is a process-global dict not scoped by project root.
- **Document reading edge cases (`modulus/core/documents.py:53, 78-82`).** `read_pages()` reads files with `path.read_bytes()` without a size limit, and `_pdf_pages()` on macOS does not convert `TimeoutExpired` or `JSONDecodeError` into `DocumentError`.
- **Tool validation and schema edge cases (`modulus/core/resources/tool.py:132-136, 263-268`).** `_validate()` does not retry `"3.14"` as `float` when `allowed` is `["integer", "number"]`, and `type_to_schema` for `tuple[T1, T2]` only inspects `args[0]`.

## Missing features

- **`/sessions delete all` has no confirmation.** Deleting sessions also clears their conversation
  memory, so a mistyped command cannot be taken back.
- **Finished runs can't be deleted from the chat.** `/runs delete` only reaches unfinished runs, the
  ones `/runs` lists. Finished ones need `modulus runs <deployment> --delete --all`.
- **No streaming, `temperature`, `timeout`, or `max_retries` support in `OpenAILLM` / `OpenAIProvider` (`modulus/core/resources/llm/openai_llm.py:68-80`; `modulus/core/resources/provider/openai_provider.py:20`).** `on_delta` is accepted but never called, `temperature` is commented out, and `timeout`/`max_retries` from provider params are not forwarded to the OpenAI client.
- **No LSP (Language Server Protocol) integration.** OpenCode connects to language servers so the
  agent receives real-time diagnostics, type errors, and symbol definitions/references without
  needing to run a full build or test suite.
- **No IDE extensions (VS Code, JetBrains, Cursor).** Claude Code, Gemini CLI, and Codex CLI
  integrate directly into IDEs for inline diffs, active-selection context, and side-by-side review,
  whereas Modulus only offers a terminal TUI and a browser-based flow editor.
- **No lifecycle hooks for tool calls.** Claude Code supports deterministic user hooks
  (`PreToolUse`, `PostToolUse`, etc.) to run linters, formatters, or policy checks around tool
  execution without modifying the agent or flow definitions.
- **No streaming JSON output in `-p` mode.** Claude Code's `--output-format stream-json` emits
  newline-delimited JSON events as the agent works, whereas Modulus's `--output-format json`
  only outputs the result after the run finishes.
- **Parallel task history has no size cap.** Completed and unfinished `/parallel` tasks are now
  persisted and restored across session resumes, but each task's in-memory `history` list still has
  no line or size cap, so very long tasks grow it unbounded.
