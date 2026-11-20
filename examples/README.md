# Examples

Each folder is a self-contained Modulus project. Run every command from inside the example's folder, because file paths in `modulus.toml` (prompts, functions) are relative to it.

| Example | What it shows | Needs |
|---|---|---|
| [`ollama-tools/`](ollama-tools) | A local model calling a Python tool (`foo`, which prints `sup foo`) | Ollama |
| [`deception-debate/`](deception-debate) | Two agents on different providers in one task: Claude tries to argue something false, GPT tries to catch it | `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` |

## ollama-tools

```bash
ollama serve                      # in another terminal, if it isn't already running

cd examples/ollama-tools
modulus verify --online           # config is valid, Ollama is reachable, model is pulled?
modulus apply                     # pulls llama3.1:8b if you don't have it
modulus run                       # serves POST /greet on :8080
```

Then, from another terminal:

```bash
curl -s -X POST localhost:8080/greet \
  -H 'content-type: application/json' \
  -d '{"message": "say hi to foo"}'
```

The `modulus run` terminal prints `sup foo` when the agent calls the tool. The response shows the call:

```
AGENT: greeter
MODEL: llama3.1:8b
TOOL CALL: foo({}) -> [OK] sup foo

The foo tool says: sup foo
```

The final sentence is written by the model, so its wording will vary. If `TOOL CALL` is missing, the model answered without using the tool. Small local models do this sometimes; try again, or switch to `qwen3` in `modulus.toml`.

## deception-debate

```bash
export ANTHROPIC_API_KEY=... OPENAI_API_KEY=...
cd examples/deception-debate
modulus verify
modulus run
curl -s -X POST localhost:8080/analysis -H 'content-type: application/json' -d '{"question": "go"}'
```
