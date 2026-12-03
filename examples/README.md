# Examples

Each folder is a self-contained Modulus project: `modulus.toml`, plus `agents/`, `flows/` and `deployments/`. Run every command from inside the example's folder, because file paths in the project (prompts, functions, docs) are relative to it.

| Example | What it shows | Needs |
|---|---|---|
| [`ollama-tools/`](ollama-tools) | A local model calling a Python tool (`foo`, which prints `sup foo`) | Ollama |
| [`memory/`](memory) | A field assistant with conversation memory, a read-only field guide, and notes it keeps | Ollama |
| [`ieee/`](ieee) | The F-11 demo: an agent that aims the camera gimbal, takes pictures and records video | Ollama, grpcurl, the drone |
| [`coder/`](coder) | A coding agent: a planner, a coder and a reviewer edit the code in `workspace/`, with the tests run between them (failures go back to the coder), a read-only chat for questions about the code, and a router that sends each request to one or the other | Ollama (or Claude) |
| [`deception-debate/`](deception-debate) | A loop between two providers: Claude argues something false, GPT tries to catch it, and Claude tries again until GPT is convinced or the rounds run out | `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` |

`modulus run` serves each example's deployments and opens the chat page (at `/` on the deployment's port) in your browser. `modulus config` opens the node editor to change agents, flows and deployments.

## ollama-tools

```bash
ollama serve                      # in another terminal, if it isn't already running

cd examples/ollama-tools
modulus verify --online           # project is valid, Ollama is reachable, model is pulled?
modulus run                       # pulls qwen3:8b if needed, serves POST /greet and the chat page on :8080
```

Then, from another terminal:

```bash
curl -s -X POST localhost:8080/greet \
  -H 'content-type: application/json' \
  -d '{"message": "say hi to foo"}'
```

The `modulus run` terminal prints `sup foo` when the agent calls the tool. The API node has `trace = true`, so the response is JSON with the answer and each step's tool calls:

```json
{
  "output": "The foo tool says: sup foo",
  "trace": [{"node": "greet", "flow": "greet", "steps": [
    {"step": "greeter", "agent": "greeter", "model": "qwen3:8b",
     "tool_calls": [{"name": "foo", "arguments": {}, "result": "sup foo", "is_error": false}],
     "output": "The foo tool says: sup foo"}
  ]}],
  "elapsed": 2.1
}
```

The output is written by the model, so its wording will vary. If `tool_calls` is empty, the model answered without using the tool. Small local models do this sometimes; try again, or run `python check_tool_use.py` to measure how often it happens.

## memory

```bash
cd examples/memory
modulus run                       # pulls qwen3:8b and nomic-embed-text, serves :8091
curl -s -X POST localhost:8091/ask -H 'content-type: application/json' \
  -d '{"message": "Where do we land?", "session_id": "demo"}'
```

The chat page at http://localhost:8091/ sends a `session_id` for you.

## deception-debate

```bash
export ANTHROPIC_API_KEY=... OPENAI_API_KEY=...
cd examples/deception-debate
modulus verify
modulus run
curl -s -X POST localhost:8080/analysis -H 'content-type: application/json' -d '{"question": "go"}'
```

`flows/analysis.toml` is a loop: the analyzer ends each reply by choosing a route, `convinced` (the flow ends) or `caught` (the creator gets the critique and tries again), for at most `max_rounds = 3` rounds. The trace in the response shows every round and the route taken.

## coder

```bash
cd examples/coder
modulus run                       # serves :8100; pick "Assistant", "Coder" or "Ask about the code" in the chat page
```

`workspace/` holds a tiny Python project with a bug its tests catch. Ask the Coder chat to "fix the failing test", or "add a median_word_length function with a test". The `code` flow runs planner → coder → tests (a `function` step, no model) → reviewer: failing tests go straight back to the coder, and the reviewer approves or sends it back, up to `max_rounds = 4`. Turn on Agent activity to watch each tool call.

The Assistant chat does both: its `assistant` flow starts with a router agent that sends questions to the `ask` flow and changes to the `code` flow (see [Flows inside flows, and routers](../README.md#flows-inside-flows-and-routers)).

The agents' tools (`functions/workspace.py`) only read and write inside `workspace/` and only run the programs listed there (no shell, no package installs, read-only git). That guards against mistakes; it isn't a sandbox, since `python` runs whatever the agents wrote. Point them at your own repository with `CODER_WORKSPACE=/path/to/repo modulus run`, and set the test command in `modulus.toml` (`TEST_COMMAND`). The agents use qwen3:14b (about 9 GB, so it fits a 16 GB Mac; use qwen3:8b on smaller machines). Expect small, well-specified changes to work; switch the agents to Claude (see the commented blocks in `agents/*.toml`) for real code bases.
