# Modulus

Modulus is a declarative framework for orchestrating AI infrastructure. It provides a simple, modular way to define, run, and deploy LLMs, agents, tools, and memory using a single `modulus.toml` configuration file.

Inspired by infrastructure-as-code tools like Terraform, Modulus brings the same declarative control to the world of large language models and intelligent systems.

## Overview

Modulus aims to answer the question: _What if defining and running LLM-based systems was as simple and composable as cloud infrastructure?_ With Modulus, you can:

- Define your LLMs, agents, tasks, and tools in TOML
- Compose flows using tasks powered by one or more agents
- Expose your agents and flows as web APIs using FastAPI
- Extend behavior by loading Python functions as tools
- (Coming soon) Store and query vector-based memory

Modulus is ideal for developers who want fine-grained, declarative control over LLM applications without having to write glue code for every new configuration.

## Installation

Modulus is a Python package and can be installed in editable mode during development:

```bash
git clone https://github.com/yourusername/modulus.git
cd modulus
uv pip install -e .
```

You can also use `pip` if you don't use `uv`.

## Quickstart

1. `modulus init` to initialize the working directory. This will create a `modulus.toml` config file, a prompts folder, and a functions folder.
2. Modify the `modulus.toml` file to either add an OpenAI API key, or change the config to pull the API key from the environment.
3. `modulus run` to deploy your configuration  This will start a FastAPI server at `http://localhost:8000` with the QA task available as an endpoint.
4. Run a curl command to test out the flow: 

```
curl -X POST http://0.0.0.0:8080/qa \
     -H "Content-Type: application/json" \
     -d '{"question": "Teach me something cool about string theory"}'
```


## Core Concepts

### Providers

Providers manage access to APIs like OpenAI. They are defined once and referenced by LLMs and embedding models.

Supported provider types are `openai`, `anthropic` (LLMs only), and `ollama` for local models. Ollama doesn't need an API key:

```toml
[provider.local]
type = "ollama"
base_url = "http://localhost:11434"  # optional, this is the default

[llm.llama]
provider = "local"
model = "llama3.1:8b"
max_tokens = 512   # sent to Ollama as num_predict
num_ctx = 8192     # other Ollama options (top_k, seed, stop, ...) pass straight through
keep_alive = "10m"
think = false      # reasoning models (qwen3, deepseek-r1): skip the slow hidden reasoning step

[embedding.nomic]
provider = "local"
model = "nomic-embed-text"
```

`modulus apply` pulls any Ollama models the config uses that aren't on the server yet, and `modulus verify --online` checks that the server is reachable and the models are present.

### LLMs

LLMs are defined by a provider, a model, and parameters like temperature and max tokens. These configurations are reusable across agents.

### Agents

An agent is a pairing of a prompt and an LLM. It is responsible for generating responses given a prompt and input. Agents can use tools and memory to behave more autonomously.

### Tasks

A task is a flow of one or more agents. Tasks define an input and output schema and are used as deployable units.

### Deployments

Deployments expose tasks via a runtime like FastAPI. They control how and where your intelligent system runs.

### Tools

Modulus allows you to register your own Python functions as tools, glue together API calls, or provide any outside functionality to agents. Tools can be invoked by agents or other logic in your flows.

Example:

```toml
[tool.get_weather]
type = "function"
function = "functions/weather.get_weather"
description = "Optional: overrides the description from the decorator/docstring"

[agent.assistant]
prompt = "You help people plan their day."
llm = "claude-opus-4-1"
tools = ["get_weather"]
max_tool_iterations = 5   # optional, default 5
```

```python
# functions/weather.py
from enum import Enum
from typing import Annotated
from modulus.core.resources.tool import function

class Unit(Enum):
    C = "celsius"
    F = "fahrenheit"

@function("Get the current weather for a city")
def get_weather(city: Annotated[str, "City name, e.g. Paris"], unit: Unit = Unit.C, days: int = 1) -> dict:
    """
    Args:
        days: How many days to forecast
    """
    return {"city": city, "unit": unit.value, "forecast": ["sunny"] * days}
```

Modulus generates a JSON Schema from the function's type hints, `Annotated[...]` descriptions, defaults, and Google-style docstring, and describes the tool to the model in the provider-neutral shape OpenAI, Anthropic, and Ollama all use:

```json
{
  "name": "get_weather",
  "description": "Get the current weather for a city",
  "parameters": {
    "type": "object",
    "properties": {
      "city": {"type": "string", "description": "City name, e.g. Paris"},
      "unit": {"enum": ["celsius", "fahrenheit"], "type": "string", "default": "celsius"},
      "days": {"type": "integer", "description": "How many days to forecast", "default": 1}
    },
    "required": ["city"],
    "additionalProperties": false
  }
}
```

Supported types: `str`, `int`, `float`, `bool`, `list[T]`, `dict[str, T]`, `Optional[T]`, `Literal[...]`, and `Enum`. Tool names must match `^[a-zA-Z0-9_-]{1,64}$`.

When an agent runs, the model can call any of its tools. Modulus validates the arguments against the schema, runs the function, and sends the result back (non-string results are JSON-encoded). Invalid arguments, unknown tools, and exceptions are returned to the model as errors so it can correct itself rather than crashing the task. This repeats until the model answers, up to `max_tool_iterations` rounds. With `output_intermediate = true`, each tool call and its result appear in the task output.

## Visual Editor

`modulus config` opens `modulus.toml` as a node graph in your browser (served locally at `http://localhost:4815`; pass `--port` to change it or `--no-open` to skip launching a browser).

Every block in the file is a node, and every reference between blocks is a wire: an LLM's `provider`, an agent's `llm`, `tools` and `memory`, a task's `flow`, and a deployment's `expose`. Drag from a node's output port to another node's input to add a reference, drag a wire off an input to remove it, or drop a wire on empty canvas to create the block it should connect to. Selecting a node opens its fields in a side panel.

Saving writes only what changed: comments, blank lines and key order in the rest of the file stay as they are. Press `T` to see the exact TOML the graph will write, with changed lines highlighted, and the issues badge runs the same checks as `modulus verify`. Edits made to the file in another editor are picked up automatically.

Node positions are stored next to the config in `.modulus.layout.json`.

**Run** starts the deployment from the editor (saving first if there are unsaved changes) and streams its output into a console drawer. It runs `modulus apply` first, so Ollama models you've added in the editor are pulled before `modulus run` starts. The button shows **Pulling models** while a download runs, with progress in the console. If a model can't be pulled, the deployment isn't started and the console says why. To pull models without starting anything, use **Pull models** in the ⌘K palette. It serves `deployment.default`, like `modulus run` does in a terminal. If you save changes while it's running, a **Restart** button appears. Stopping the editor also stops the deployment.

**Chat** opens a chat window for the running deployment. Pick an endpoint (one per task in `deployment.default`'s `expose` list) and each message is sent as a real `POST /<task>` request, the same one the curl example above makes. The message fills the first string field of the task's `input_schema`, and any other fields get their own inputs. With `output_intermediate = true`, each agent's tool calls and output are shown step by step. Every reply can show or copy the equivalent curl command. Tasks don't keep history unless an agent in the flow has conversation memory: then the chat sends a `session_id` with each message, and the trash button starts a new session. With `output_intermediate = true`, what each agent recalled from and saved to memory appears alongside its tool calls.

Selecting a memory node while the deployment is running shows what's in it. For a vector memory, you can search by meaning (with the similarity scores, so you can see why a note is or isn't recalled), add notes and delete them. For a conversation memory, it shows the live sessions and their turns.

| Shortcut | Action |
| --- | --- |
| `⌘S` | Save |
| `⌘K` | Add a block, jump to one, or run a command |
| Double-click / `A` | Add a block |
| `Backspace` | Delete the selected nodes or wire |
| `⌘Z` / `⇧⌘Z` | Undo / redo |
| `⌘D` | Duplicate |
| `F` | Fit to screen (or to the selection) |
| `T` | Toggle the TOML preview |
| `⌘↵` | Run / stop the deployment |
| `C` | Toggle the chat |
| `` ` `` | Toggle the console |
| Shift-drag | Box select |

## Memory

Agents can remember two kinds of things. Give an agent one memory or a list of them with `memory = "name"` or `memory = ["a", "b"]`.

**Conversation memory** keeps the recent turns of a session, so follow-ups like "now a bit more" or "go back to where you were" make sense:

```toml
[memory.session]
type = "conversation"
max_turns = 20      # turns of history the agent sees (default 20)
ttl_minutes = 60    # sessions idle this long are forgotten (default 60)
```

A session is whatever `session_id` the request includes. Requests without one behave as before, with no history:

```bash
curl -X POST http://localhost:8080/control -H "Content-Type: application/json" \
     -d '{"message": "Point 30 degrees left", "session_id": "operator-1"}'
```

`session_id` is taken out of the request before the agents see it. Each agent sees its own earlier turns in the session, including a short summary of the tools it called and what they returned. Conversation memory lives in the deployment's RAM and is lost when it restarts.

**Vector memory** stores notes and finds them by meaning, using an embedding model:

```toml
[embedding.nomic]
provider = "ollama-local"
model = "nomic-embed-text"     # `modulus apply` pulls it

[memory.notes]
type = "local"                 # numpy, no extra services
embedding = "nomic"
top_k = 4                      # notes recalled per request (default 4)
min_score = 0.3                # skip notes less similar than this, 0 to 1 (default 0.3)
sources = ["docs/*.md"]        # optional: files loaded at startup
```

Before answering, the agent searches each of its vector memories for the request and adds the closest notes to its system prompt. After answering, it saves the exchange (the request, its tool calls and its reply), so later conversations can recall it. It doesn't save exchanges where a tool failed, so an error like "the gimbal didn't respond" isn't recalled later as a fact. Set `remember = "none"` on an agent to turn saving off.

| Option | Default | |
| --- | --- | --- |
| `persist` | `true` | Save to disk so notes survive restarts. `false` keeps them in RAM. |
| `path` | `.modulus/memory/<name>` | Where to save, relative to `modulus.toml`. |
| `namespace` | | A subfolder of `path`, to keep separate stores side by side. |
| `sources` | | Files or globs to load at startup, split into chunks at Markdown headings and paragraphs. Unchanged files are skipped on the next start, and deleted files are removed. |
| `read_only` | `false` | Agents recall from it but don't save into it, e.g. for a knowledge base loaded from `sources`. |
| `max_items` | `5000` | The oldest saved notes are dropped beyond this. Chunks from `sources` are kept. |

Similarity scores depend on the embedding model. With `nomic-embed-text`, related text scores above about 0.5 and unrelated text 0.3 to 0.5. Searching a memory in the editor shows the scores, so you can tune `min_score`. A store remembers which embedding model built it and refuses to load with a different one, because vectors from different models can't be compared.

Two tool types give the model direct access to a vector memory, for when it should decide what to look up or keep:

```toml
[tool.search_notes]
type = "vector_lookup"     # search(query, k)
memory = "notes"

[tool.save_note]
type = "memory_write"      # save(text)
memory = "notes"
```

With `output_intermediate = true`, the task output shows what each agent recalled and saved:

```
AGENT: assistant
MODEL: qwen3:8b
MEMORY: session -> 2 earlier turns
MEMORY: guide -> 1 recalled (0.67)
TOOL CALL: save_note({"text": "Spare props are in the blue case."}) -> [OK] {"saved": "e6d30bd52b67"}
MEMORY: session <- saved turn
MEMORY: notes <- saved exchange
```

`examples/memory` uses all of these together: a field assistant with conversation memory, a read-only field guide loaded from `docs/`, and notes kept between conversations.

In Docker, mount a volume at the memory folder (for the ieee example, `-v modulus-memory:/app/examples/ieee/.modulus`) or saved notes are lost when the container is removed.

## Directory Layout

A typical Modulus project might look like this:

```
.
├── modulus.toml
├── prompts/
│   └── qa.txt
├── functions/
│   └── tools.py
└── .modulus/
    └── memory/           (saved vector memories)
```

You can keep your logic, prompts, and configuration all in a clean, modular structure.

## Design Philosophy

- **Declarative**: Define what your system should do, not how it should do it.
- **Composable**: Combine building blocks like LLMs, agents, and tools into flexible pipelines.
- **Transparent**: No hidden behavior. What you configure is exactly what runs.
- **Source-first**: You own your code and your infrastructure.

## Roadmap

- [x] LLM and provider abstraction
- [x] Agent and task flows
- [x] FastAPI-based deployments
- [x] Custom tool loading with type and description extraction
- [x] Vector and conversation memory
- [x] Tool integration into agent workflow
- [ ] UI (web and CLI) for user input 
- [ ] Streaming message support
- [ ] Remote deployments and environments

## License

Modulus is licensed under the **Mozilla Public License 2.0 (MPL 2.0)**.

This means:

- You are free to use, modify, and redistribute Modulus under the terms of the MPL.
- Any changes made to existing MPL-licensed files must be shared under the same license.
- You are free to license new files you create, as long as they are separate from MPL-covered files.

See [LICENSE](./LICENSE) for the full license text.

## Contributing

Modulus is in active development. If you’re interested in contributing:

- Fork the repo
- Create a branch for your feature or fix
- Submit a pull request with context and reasoning

Contributions to documentation, examples, and testing are also very welcome.

## Inspiration

Modulus is inspired by Terraform (for declarative IaC) and LangChain (for tool and agent orchestration).

## Get Involved

Modulus is still in its early stages, and your feedback is extremely valuable. If you're building intelligent systems and want more control over how you define and deploy them, we’d love for you to try Modulus and share your thoughts.

```bash
git clone https://github.com/yourusername/modulus.git
cd modulus
modulus run
```

Follow the repo for updates, join discussions, or open issues with ideas and feature requests.

Modulus is your declarative AI infrastructure toolkit. Build with precision. Deploy with confidence.
