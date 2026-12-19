# Examples

An example is a self-contained Modulus project: `modulus.toml`, plus `agents/`, `flows/` and `deployments/`. Run every command from inside the example's folder, because file paths in the project (prompts, functions, docs) are relative to it.

| Example | What it shows | Needs |
|---|---|---|
| [`memory/`](memory) | A field assistant with conversation memory, a read-only field guide, and notes it keeps between conversations | Ollama |
| [`supply-chain/`](supply-chain) | Reads a purchase order PDF dropped on the chat page and ships its lithium batteries as dangerous goods through FedEx, with an approval card before any label | An OpenAI-compatible model server, FedEx API keys |

`modulus run` serves the example's deployment and opens its chat page in your browser. `modulus config` opens the node editor to change its agent, flow and deployment.

For more starting points, `modulus example research` creates a project with three agents in a loop (see the [Quickstart](../README.md#quickstart)), and `modulus flow` builds an application from a description.

## memory

```bash
ollama serve                      # in another terminal, if it isn't already running

cd examples/memory
modulus verify --online           # project is valid, Ollama is reachable, models are pulled?
modulus run                       # pulls qwen3:8b and nomic-embed-text, serves :8091
```

Then, from another terminal:

```bash
curl -s -X POST localhost:8091/ask -H 'content-type: application/json' \
  -d '{"message": "Where do we land?", "session_id": "demo"}'
```

The chat page at http://localhost:8091/chat sends a `session_id` for you, and has a panel showing what's in each memory.

The assistant (`agents/assistant.toml`) has three memories:

- `session`: the recent turns of each session, so follow-up questions make sense. It lives in RAM.
- `guide`: the field guide in `docs/`, loaded at startup and searched by meaning. It's read-only.
- `notes`: what the assistant learns, saved to `.modulus/memory/assistant/notes`. It saves each exchange automatically, and a fact on purpose when it calls the `save_note` tool.

Edit `docs/field-guide.md` and restart to change what it knows. Only changed files are read again. The API node has `trace = true`, so each response lists what every memory recalled and saved. See [Memory](../docs/memory.md) for every option.

To use a model on another machine, set `base_url` on `[provider.ollama-local]` in `agents/assistant.toml` (for example `base_url = "http://192.168.1.50:11434"`). To run it without Ollama, point the agent at a hosted provider (see [Providers](../docs/agents.md#providers)) and the embedding model at one that has embeddings (`openai`, `gemini` or `vertex`).
