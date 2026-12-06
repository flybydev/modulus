# Modulus

Modulus is a declarative framework for orchestrating AI infrastructure. It provides a simple, modular way to define, run, and deploy LLMs, agents, tools, and memory using plain TOML files: one per agent, one per flow, and one per deployment.

Inspired by infrastructure-as-code tools like Terraform, Modulus brings the same declarative control to the world of large language models and intelligent systems.

## Overview

Modulus aims to answer the question: _What if defining and running LLM-based systems was as simple and composable as cloud infrastructure?_ A Modulus project is built from three kinds of files:

- **Agents**: a fully capable agent in one file, with its provider, model, prompt, tools, embedding model and memory.
- **Flows**: agents and how they hand work to each other. A flow can be a straight line, branch and join, or loop until a condition is met (for example researcher → analyst → verifier, until the verifier approves).
- **Deployments**: flows wired to the outside world: API endpoints, a chat page, static text inputs, and outputs that print or write files.

Every file can be edited as a node graph (`modulus config`), and `modulus run` serves a deployment.

## Installation

Modulus is a Python package and can be installed in editable mode during development:

```bash
git clone https://github.com/yourusername/modulus.git
cd modulus
uv pip install -e .
```

You can also use `pip` if you don't use `uv`.

## Quickstart

1. `modulus code`, from inside a repository, opens a coding agent for it in the terminal (see [The coder](#the-coder)). The first time, it creates your home project, `~/.modulus`, and asks which providers to use (Anthropic, Gemini on Vertex AI, the Gemini API, OpenAI), where each one's key is, and which model each tier runs.
2. `modulus init` creates the home project without starting anything: the coder, and the flow builder.
3. `modulus run builder` opens a chat with the builder. Describe an application ("a science trivia quiz I can chat with"), and it writes the agents, flows and deployment into `~/.modulus`, tries them, and fixes what's wrong.
4. `modulus run` asks which deployment to run, and runs it. `modulus config` asks which one to edit, and opens it as node graphs in the browser.
5. To build one by hand instead, `modulus new <name>` creates an empty deployment, and `modulus config <name>` opens it (it offers to create one that doesn't exist yet).

`modulus init --update` brings the coder's and the builder's files up to date with your version of Modulus. It keeps your `modulus.toml`, adding only settings it doesn't have yet.

Or start from an example: `modulus init research` creates a project in `research/`, with three agents (researcher, analyst, verifier) in a loop and a deployment that serves it. Then `cd research`, `export OPENAI_API_KEY=...` (or point the agents at another provider, see [Providers](#providers)), and `modulus run` serves it on port 8080 and opens the chat page at `http://localhost:8080/`. Or call the API:

```bash
curl -X POST http://localhost:8080/research \
     -H "Content-Type: application/json" \
     -d '{"question": "Why is the sky blue?"}'
```

The repository's [`examples/`](examples) folder has a complete project to run as is: a field assistant with conversation memory, a field guide it searches, and notes it keeps, all on a local Ollama server.

## Project layout

```
.
├── modulus.toml            [vars]: values for @var:NAME references
├── agents/
│   ├── researcher.toml     each agent's own providers, LLMs, tools and memories
│   ├── analyst.toml
│   └── verifier.toml
├── flows/
│   └── research.toml       which agents run, and how their answers flow between them
├── deployments/
│   └── default.toml        endpoints, chat pages, inputs and outputs, wired to flows
├── prompts/
├── functions/              Python functions used as tools, function steps and conditions
├── nodes/                  your own node types (optional), one folder each
└── .modulus/
    └── memory/             saved vector memories, one folder per agent
```

File names are the names agents, flows and deployments are referred to by. Paths inside the files (prompts, functions, memory folders) are relative to the project directory, where `modulus.toml` is, and every command runs from there.

### Your home project

Commands work on the project in the current directory when it has a `modulus.toml`, and otherwise on your home project: `~/.modulus`, or the folder `$MODULUS_HOME` names. `--project <folder>` (`-p`) picks one explicitly. Keeping everything in the home project means any application can use any agent or flow, wherever you run `modulus` from.

A project usually holds several applications (deployments), so `modulus run` and `modulus config` work on one at a time: name it (`modulus run builder`), or choose it from the list they show. `--all` runs every deployment, or shows every file in the editor.

Provider settings can come from `[vars]` or the environment like API keys can, so one line in `modulus.toml` sets the Ollama server for every agent:

```toml
# modulus.toml
[vars]
OLLAMA_URL = "http://192.168.1.114:11434"

# agents/<name>.toml
[provider.ollama]
type = "ollama"
base_url = "@var:OLLAMA_URL"
```

A provider's `type` and an LLM's `model` can come from `[vars]` too, so one line switches every agent that uses them, and a var can point at another (`PROVIDER_STRONG = "@var:PROVIDER"`). Keys can also be read from a file: `"@file:path"` (a file holding only the key) or `"@file:path#NAME"` (NAME in a `.env` file). A provider without an `api_key` uses `<TYPE>_API_KEY` from `[vars]` if it's set (`ANTHROPIC_API_KEY = "@file:~/.modulus/.secrets/anthropic.key"`), else its SDK's environment variable. The home project's agents work this way, with three tiers of model:

```toml
# modulus.toml
[vars]
PROVIDER = "vertex"
MODEL_CHEAP = "gemini-4-hydrogen"
MODEL_MID = "gemini-4-neon"
MODEL_STRONG = "gemini-4-carbon"

# agents/<name>.toml
[provider.main]
type = "@var:PROVIDER"

[llm.default]
provider = "main"
model = "@var:MODEL_STRONG"
```

### The coder

`modulus code` is a coding agent for the repository you start it in (or `CODER_WORKSPACE`), in the terminal, in the style of Claude Code. It's the home project's `coder` deployment, so `modulus run coder` starts it too, and `modulus config coder` opens it in the editor.

The first time, `modulus code` asks a few questions, and `modulus code --setup` asks them again:

- **Providers**: one or several of Anthropic, Gemini on Vertex AI (your Google Cloud sign-in), the Gemini API and OpenAI. Each tier can use a different one, say the lead on Claude and the searching on Gemini.
- **Keys**: where each key is. `modulus.toml` records only that, never the key: an environment variable you already have, a file you already have (one holding only the key, or a variable in a `.env` file), or a key you type once, hidden, which is saved to `~/.modulus/.secrets/`, readable only by you. Each key is checked by listing the provider's models, which costs nothing, and goes only to its provider.
- **Models**: the model for each tier (strong, mid and cheap), with a suggestion for each provider.

The answers are ordinary settings in `~/.modulus/modulus.toml` (`PROVIDER_STRONG`, `MODEL_STRONG`, `ANTHROPIC_API_KEY = "@file:..."`, ...), so they can be changed there too.

The conversation is kept on disk for a week: `modulus code --continue` (`-c`) carries on the last one in the folder you're in. `modulus code -p "fix the flaky auth test"` runs one request without a chat and prints the answer, for scripts and CI: text piped in is added to the request (`git diff | modulus code -p "review this"`), `--output-format json` prints the answer with its cost, session and trace, and `--max-cost` limits what it may spend. With no one there to approve them, commands that would ask aren't run. It reads and searches the code, edits files, runs commands and tests, and keeps a todo list for longer work. Several agents share the work, each on the cheapest model that does its part well:

1. A leading `@ask`, `@quick` or `@task` picks the route outright. Otherwise a cheap triage agent answers with a route and how sure it is. A route it isn't sure of, or an answer that can't be read, goes to the lead agent: a routing mistake costs a little money rather than a wrong answer.
2. Questions go to an agent that reads the code but doesn't change it.
3. Small, fully specified changes go to an agent on the mid tier. When its change makes tests fail, or it finds the job isn't small, the lead agent takes over.
4. Everything else goes to the lead agent, on the mid tier (fast enough to keep turns short; the strong tier reviews its larger changes). It hands searches, mechanical changes and second opinions to cheaper agents, as tools ([agents handing work to agents](#agents-handing-work-to-agents)).
5. The tests run after the change, and only failures the change caused count: they send the lead back, up to three times. A change of `REVIEW_LINES` lines or more (60 by default) is read by a reviewer agent first, which gets the diff with its task and can send it back too. Sent back, the lead carries on its own conversation, with what it already read, rather than starting over.

Its tools: `read_file`, `outline`, `list_files`, `search`, `edit_file` and `multi_edit` (several changes to a file, all or none), `write_file`, `run_command`, `run_tests`, `todo_write` and `ask_user`. Ctrl+C stops a running command and everything it started right away. It can read anything in the workspace and change files freely when the workspace is a git repository (git is the undo; outside one, it asks first), except files that hold secrets (keys, `.env` files, SSH and cloud credentials): reading one would send it to the model's provider, so it asks you first, whether by `read_file` or a command. Reading, searching, read-only git, tests and linters run straight away; any other command asks you, with the option to stop asking for that command (the program and its subcommand: `npm install`, not every `npm` command). The repository's `AGENTS.md` (or `CLAUDE.md`), its branch and its uncommitted changes are in the agents' prompts on every request. `TEST_COMMAND` in `modulus.toml` sets how to run the tests (otherwise it's found from the repository's files). Each request has a $5 budget (`max_cost` in `flows/code.toml`; `/budget` changes it for a chat, and `/budget session 20` caps the whole chat), and the terminal shows what each step and each reply cost, with `/cost` for the chat so far.

Most of its time goes to the lead's model thinking before each step, so `EFFORT_MID` (and `EFFORT_STRONG`, `EFFORT_CHEAP`) in `modulus.toml` is the main speed control: `low`, `medium` or `high`. It finds before it reads, because everything it reads is sent again with each later step: `search` (ripgrep) can list just the files that match or count matches, `outline` shows a file's functions and classes with line numbers, and `read_file` reads 400 lines at a time unless asked for more. Older tool results are cleared once a request's prompt reaches 60K tokens (`compact_at`). It also works to keep turns few: read-only tool calls asked for in the same turn run at the same time, and the tests run once after a change, and on a snapshot of the files from before it (in a temporary git worktree) only when something fails, to tell new failures from old ones.

The pieces are ordinary files (`agents/coder*.toml`, `flows/code.toml`, `functions/code.py`, `prompts/coder*.prompt`), so the coder can be changed like any application, or used as the starting point for another.

### The flow builder

`modulus run builder` chats with an application that builds applications. Its `build` flow:

1. notes the problems the project already has (`functions/builder.py`),
2. runs the builder agent (on the strongest tier), which lists what the project has, plans, and writes the application. `create_agent`, `create_flow` and `create_deployment` write whole files from a few arguments (the model never types the boilerplate): `create_agent` picks a model tier (`cheap`, `mid`, `strong`, or `local` for Ollama), other agents it can hand work to, and a budget. `write_file` and `edit_file` are for Python functions, flows with loops, routes or checks, and changes. Each file is checked as it's written, and the builder hears what's wrong, told apart into mistakes in that file and files it refers to that aren't written yet. `try_tool` runs a tool on example arguments, and `try_flow` runs a flow on an example message (with real models, at most $0.50 a run) and shows what each step did,
3. checks the project like `modulus verify`, and that every tool it wrote was tried since its last change, and sends the builder back if not,
4. has a reviewer agent read the application against the request (and try it), which approves it or sends the builder back, up to three rounds in all.

The builder's prompt covers how to choose tiers, split work between agents, route reliably, check work without a model, and build a coding agent on the coder's design. When an app needs code a model can't stand in for (real randomness, exact dates or arithmetic, an API with a fixed recipe), the builder writes a tool in `functions/`, loaded the way a running agent would load it, so a missing import or an unsupported type hint is caught when it's written. Agents that need live data get `functions/web.http_get`, with a public API's URLs written into their instructions. The builder's and the coder's files can't be changed through its tools: a new coding agent is built beside the coder, under new names. Follow-ups build on what it made ("now give it a chat page too"), and what it wrote is ordinary files, to edit in `modulus config` like any other.

## Agents

An agent file holds everything the agent needs: an `[agent]` table, and the blocks it uses. Block names are local to the file, so every agent can call its model `default`.

```toml
# agents/researcher.toml
[agent]
description = "Finds evidence and drafts an answer"   # shown in the editor's library
prompt = "@file:prompts/researcher.prompt"            # optional; or the prompt inline
llm = "default"
tools = ["search"]
memory = ["session", "notes"]
max_tool_iterations = 5
today = true                # tell the model today's date (the default); it doesn't know it otherwise

[provider.openai]
type = "openai"
api_key = "@env:OPENAI_API_KEY"

[llm.default]
provider = "openai"
model = "gpt-4o"
temperature = 0.7

[tool.search]
type = "function"
function = "functions/search.search"

[memory.session]
type = "conversation"
```

| `[agent]` setting | |
| --- | --- |
| `max_tool_iterations` | Rounds of tool calls before it must answer (default 5). |
| `max_cost` | The most one request may cost, in dollars, with the agents it hands work to. When it's spent, its tools are switched off and it answers with what it has. |
| `compact_at` | Once a model call's prompt has this many tokens, older work in the request is shortened: old tool results are cleared first, then the work so far is summarized, keeping the last few rounds as they were. |
| `context` | A function (`"functions/<file>.<fn>"`) whose text joins the prompt on every request, like the coder's workspace, git status and repository guide. |
| `compact_llm` | An `[llm.<name>]` block in the agent's file that writes the summaries `compact_at` asks for, so a cheaper model does it. |
| `remember` | `"exchanges"` (the default) saves each request and answer to its vector memories; `"none"` doesn't. |

### Agents handing work to agents

An agent tool hands a task to another agent and returns its answer:

```toml
# agents/lead.toml
[tool.explore]
type = "agent"
agent = "explorer"     # agents/explorer.toml
description = "Hand a search to a fast, cheap agent and get a short report back"
```

The other agent starts from the task alone, with its own model, prompt and tools, so a lead on a strong model can hand reading-heavy or well-specified work to agents on cheaper ones and keep its own context for the decisions. Its activity shows nested under the lead in the terminal and the chat page, and what it spends counts toward the lead's `max_cost`. `modulus verify` checks that the agent exists and that agent tools never lead back to an agent that's waiting on them. Flows build the agents that tools hand work to, however deep.

### Providers

Providers manage access to model APIs. Supported provider types are `openai`, `anthropic` (LLMs only), `gemini`, `vertex`, and `ollama` for local models. A provider without an `api_key` uses its SDK's own environment variable (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`).

Anthropic requests use prompt caching (each request in a tool loop reads the ones before it from the cache), adaptive thinking (streamed as a summary when a chat is watching; `thinking = "off"` for models that don't take it), `effort` (`"low"` to `"max"`), and on the current Opus and Sonnet models, server-side fallbacks: a request the model declines is retried on the model Anthropic recommends for that kind of refusal (`fallbacks = "off"` turns it off). Sampling parameters (`temperature`, `top_p`, `top_k`) aren't sent: the API rejects them.

Gemini takes a key from Google AI Studio, and its LLMs also accept `top_k`, `seed`, `stop`, `thinking_level` and `thinking_budget`:

```toml
[provider.google]
type = "gemini"
api_key = "@env:GEMINI_API_KEY"

[llm.gemini]
provider = "google"
model = "gemini-4-neon"

[embedding.gemini]
provider = "google"
model = "gemini-embedding-001"
```

To reach Gemini through Vertex AI with Application Default Credentials (`gcloud auth application-default login` or a service account) instead of a key, use type `vertex`. It takes the same LLMs and embeddings:

```toml
[provider.google]
type = "vertex"
project = "my-gcp-project"   # optional, defaults to GOOGLE_CLOUD_PROJECT
location = "global"          # optional, defaults to GOOGLE_CLOUD_LOCATION
```

Ollama doesn't need an API key:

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

`modulus run` (and `modulus apply`) pull any Ollama models the agents use that aren't on the server yet, and `modulus verify --online` checks that the server is reachable and the models are present.

### LLMs

LLMs are defined by a provider, a model, and parameters like `max_tokens` (and `temperature`, for providers that take it). `effort` (`low`, `medium`, `high`) sets how hard a thinking model thinks before it answers: Anthropic takes it as is, and Gemini as its thinking level. Like `model`, it can come from `[vars]` (`effort = "@var:EFFORT_STRONG"`).

### What it costs

`modulus run` shows what each step and each reply cost, and traces record each agent step's `cost`, for models whose price it knows. Claude's prices are built in. Others come from `[prices]` in `modulus.toml`, in dollars per million tokens (the home project lists Gemini's), or from `price_input` and `price_output` on an `[llm]` block:

```toml
# modulus.toml
[prices]
"gemini-4-neon" = { input = 3.00, output = 15.00, cached_input = 0.15 }
```

Input read from a provider's prompt cache counts at `cached_input`, and input written to it at `cache_write`. `max_cost` limits what a request may spend: on an agent (with the agents it hands work to) or under `[flow]` (every agent in one run).

### Tools

Modulus allows you to register your own Python functions as tools, glue together API calls, or provide any outside functionality to agents. Tools can be invoked by agents or other logic in your flows.

Example:

```toml
# agents/assistant.toml
[agent]
prompt = "You help people plan their day."
llm = "default"
tools = ["get_weather"]

[tool.get_weather]
type = "function"
function = "functions/weather.get_weather"
description = "Optional: overrides the description from the decorator/docstring"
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

Modulus generates a JSON Schema from the function's type hints, `Annotated[...]` descriptions, defaults, and Google-style docstring, and describes the tool to the model in a provider-neutral shape that each provider's adapter translates:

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

When an agent runs, the model can call any of its tools. Modulus validates the arguments against the schema, runs the function, and sends the result back (non-string results are JSON-encoded). Invalid arguments, unknown tools, and exceptions are returned to the model as errors so it can correct itself rather than crashing the task. This repeats until the model answers, up to `max_tool_iterations` rounds. The chat page, and API nodes with `trace = true`, show each tool call and its result. If the model makes exactly the same call with exactly the same result three times, the result it gets back says so; after five, its tools are switched off and it has to answer with what it has.

`@function(..., read_only=True)` marks a tool that only looks (reads a file, searches): when the model asks for several such calls in one turn, they run at the same time. Tools from the same file share its module, loaded once and again only when the file changes, so module-level state (what one tool read, for another to check) carries over between calls. A tool can ask the person running the request a question and wait for the answer, to approve an action or settle something only they know:

```python
from modulus.core.resources.human import ask_user

@function("Delete a branch")
def delete_branch(name: str) -> str:
    if ask_user(f"Delete branch {name}?", ["yes", "no"]) != "yes":
        return "The user said no"
    ...
```

The terminal chat pauses its status line and asks. A request from somewhere no one can answer (an API call, a text node) raises `NoOneToAsk`, which the agent sees as a tool error.

## Flows

A flow is a graph of steps. Each step runs an agent, a [node](#nodes) (an HTTP call, a Python function, a template, ...) or [another flow](#flows-inside-flows-and-routers), and its answer goes to the steps it leads to. The flow has one input and one output: the input goes to the start steps, and the flow's output is the answer of the step where it ends.

```toml
# flows/research.toml
[flow]
description = "Research a question until the verifier approves the answer"
start = "researcher"
max_rounds = 3
max_cost = 2.00     # optional: the most one run may cost, in dollars, across every agent

[step.researcher]
agent = "researcher"
next = ["analyst"]

[step.analyst]
agent = "analyst"
next = ["verifier"]

[step.verifier]
agent = "verifier"
routes = [
    { label = "approved", to = "@exit", when = "The answer is correct, complete and supported by the evidence" },
    { label = "revise", to = "researcher", when = "Something is missing, wrong or unsupported" },
]
```

- **`next`** passes the step's answer to every step listed. Listing several runs them all (a fan-out). A step that several steps lead to waits until all of them that will run have answered, then gets all their answers (a join). Entries can have [conditions](#conditional-edges).
- **`routes`** chooses exactly one path. A route leads to a step, or to `@exit` to end the flow there. Each route is chosen, in this order:
  1. by **`contains`** (a phrase, case-insensitive) or **`regex`**: the first route whose condition matches the answer is taken, with no judgement needed from the model.
  2. by the **agent**: routes with a `when` description are listed in the agent's instructions, and it ends its reply with `ROUTE: <label>`. That line is removed from the answer.
  3. otherwise, the first route without a `contains`/`regex`.
- **Loops**: a `next` or route that leads back to an earlier step makes a loop. Each loop runs at most `max_rounds` times (default 3). When a loop is cut off, the flow ends with the answer of the step that wanted to go round again.
- **`start`**: the steps that get the flow's input. It defaults to every step nothing leads to. A flow that is all loop (like the one above) needs it.
- A step with neither `next` nor `routes` ends the flow. If parallel branches end in different steps, the output has a section per step.

What each agent is sent: the first step gets the request as it is. Every other step gets the request, the answers that led to it (`## From analyst`), and on later rounds of a loop its own previous answer, so a researcher sent back by a verifier sees both its draft and the critique. For a loop that hands the agent new work each round (the next part of a document), `previous_answer = false` leaves its previous answer out, so it doesn't repeat it. When a loop runs an agent several times, only its final answer is saved to its memory.

The same agent can be placed in a flow more than once (`[step.second_opinion] agent = "analyst"`), and in any number of flows.

### Conditional edges

An entry of `next` can be a step name (always taken), or a table with a condition:

```toml
[step.analyst]
agent = "analyst"
next = [
    "logger",                                                          # always
    { to = "verifier", if = { contains = "CLAIM" } },                  # when the answer contains CLAIM
    { to = "alert", if = { json = "risk", op = ">", value = 0.8 } },   # when its JSON says risk > 0.8
    { to = "writer", else = true },                                    # when no `if` above was taken
]
```

Every edge whose condition holds is taken, so a condition can start several branches at once. A join only waits for branches that were taken. A condition (`if`) holds when every test in it passes:

| Test | Passes when |
| --- | --- |
| `contains = "text"` | the answer contains the text (any case) |
| `regex = "^yes\\b"` | the answer matches the regular expression (any case) |
| `json = "path", op = "...", value = ...` | a field of the answer, read as JSON, compares as asked. The path is dotted (`items.0.score`). `op` is one of `==` (the default with a `value`), `!=`, `>`, `>=`, `<`, `<=`, `contains`, `in`, `exists` (the default without one). JSON inside a ```` ```json ```` block or surrounded by prose is found too. |
| `function = "functions/checks.urgent"` | a Python function, given the answer, returns something truthy |
| `not = true` | flips the result |

Routes take the same `if` table (`{ label = "approved", to = "@exit", if = { json = "verdict", value = "approved" } }`), as an alternative to `contains` and `regex`. In the editor, click a wire to set its condition: conditional wires are dotted and labeled with their test.

### Steps that go round a loop

In a loop, an agent step sees its previous answer next to what came back (`previous_answer = false` turns that off, for steps where each round is new work). With `keep_context = true` it carries on its whole conversation instead: what it read and did in the last round stays, and it's sent only what came back since, with the same system prompt, so the provider's prompt cache still covers the rest. The coder's lead and the builder work this way.

### When a step fails

A step fails when its model or service can't be reached, its function raises, an HTTP call returns an error status, or it takes longer than its `timeout`. Each step can say what happens then:

```toml
[step.fetch]
type = "http"
url = "https://api.example.com/weather?city={input|url}"
timeout = 10          # seconds the step may take (default: no limit, 30s for an HTTP request)
retries = 2           # run it again up to twice...
retry_delay = 1       # ...waiting 1s, then 2s (doubling each time)
on_error = "apology"  # then send the error to this step, or "@exit" to answer with the error
next = ["analyst"]
```

Without `on_error`, a failed step fails the request: an api node responds with HTTP 500 and `{"error", "flow", "step"}` (plus the trace of what ran, with `trace = true`), and the chat page shows the error with the trace. With `on_error`, the step it names gets `Step 'fetch' failed: ...` as its input (an agent sees it under `## Error from fetch`), and the flow carries on from there. Errors that retrying can't fix, like an HTTP 404 or a missing file, aren't retried. In the editor, every step has an **on error** port: drag from it to the step that handles the error.

### Flows inside flows, and routers

A step with `flow = "<name>"` runs another flow of the project as one step: it gets what an agent step would (the request, and the answers that led to it), and the flow's answer is its answer. Retries, `timeout`, `on_error`, `next` and `routes` work as for any step, and the chat's activity view and the trace show the steps of the inner flow under it.

Together with routes, that makes a router: an agent that reads the request and picks the flow that handles it.

```toml
# flows/assistant.toml
[step.router]
agent = "router"     # a cheap model, no tools; its prompt says to reply with the ROUTE line only
routes = [
    { label = "ask", to = "ask", when = "A question about the code" },
    { label = "code", to = "code", when = "A request to change the code" },
]

[step.ask]
flow = "ask"

[step.code]
flow = "code"
input = "{request}"  # optional: what the flow gets, as a template (see Nodes below)
```

A router that answers with the ROUTE line alone adds nothing, so the flow it picks gets the request exactly as it was sent; if it writes a note before it, the note goes along under `## From router`. If it doesn't name a route, the first route without a condition is taken, so put the safe choice first. Give the router a `conversation` memory so follow-ups ("now add a test for it") are read in context. A deployment runs the flows its flows run without listing them, and `modulus verify` catches flows that run each other in a circle.

### Nodes

A step with a `type` runs a node instead of an agent: no model call, just the node's job. Its settings sit in the step's block, next to `next`, `retries` and the rest:

| Type | What it does | Settings |
| --- | --- | --- |
| `http` | Calls a URL. Its output is the response, or one field of it (`json_path`). With `output = "input"` it passes its input on unchanged, for pushing data out (webhooks, Slack, another service). | `url`, `method`, `headers`, `body` or `json`, `json_path`, `output` |
| `function` | Runs a Python function on the input: `fn(text)`, or `fn(text, ctx)` to see earlier steps, the session and `[vars]`. What it returns is the output (non-text values become JSON). | `function = "functions/clean.strip_html"` |
| `template` | Builds text from the input and earlier steps: combine answers, pull a field out of JSON, wrap text in instructions. | `template` |
| `read_file` | Reads a file: text, a PDF or a Word file (.docx), whose text is the output (a PDF's pages marked `[Page N]`). A path written as it is can be anywhere (`~/Documents/report.pdf`); one built from `{placeholders}` must stay inside the project. | `path`, `missing = "error" \| "empty"` |
| `write_file` | Writes its input to a file in the project, then passes the input on. | `path`, `append` |

```toml
[step.brief]
type = "template"
template = """Write a briefing for a pilot about {input.city}.
Research notes:
{from.researcher}"""
next = ["writer"]
```

Text settings marked as templates (`url`, `headers`, `body`, `json`, `template`, `path`) fill in placeholders before the node runs: `{input}`, `{request}` (the flow's input), `{from.<step>}` (a step's latest answer in this run), `{vars.NAME}`, `{env.NAME}` and `{session_id}`. `input`, `request` and `from.<step>` take a JSON path (`{input.items.0.title}`), and a filter encodes the value: `{input|url}` in URLs, `{input|json}` inside JSON text. `{{` and `}}` are literal braces. File paths can't point outside the project. Any setting can also be `@env:NAME` or `@var:NAME`, as elsewhere in a project.

Routes on a node step can only be chosen by a condition, since there's no agent to choose.

#### Your own node types

A node type is a folder in `nodes/`, with a manifest and the code:

```toml
# nodes/translate/node.toml
[node]
name = "translate"                # the folder's name; steps use it as their type
label = "Translate"
version = "0.1.0"
description = "Translates the input with DeepL"
requires = ["deepl>=1.16"]        # pip packages it needs (for sharing it; not installed for you)

[[field]]
key = "to"
kind = "enum"                     # string, text, number, bool, enum, list or dict
options = ["DE", "FR", "ES"]
required = true

[[field]]
key = "api_key"
kind = "string"
default = "@env:DEEPL_KEY"
```

```python
# nodes/translate/node.py
import deepl
from modulus.core.nodes import NodeError

def run(input, config, ctx):
    """input: the text that arrived. config: the step's settings. ctx: the flow, earlier steps, a logger."""
    key = config["api_key"]          # "@env:" and "@var:" values arrive resolved
    if not key:
        raise NodeError("set DEEPL_KEY", retry=False)
    ctx.log(f"translating to {config['to']}")
    return deepl.Translator(key).translate_text(input, target_lang=config["to"]).text

def check(config):   # optional: extra checks for `modulus verify`
    return []
```

The editor builds the step's form from the manifest, and `modulus verify` checks each step's settings against it. `run` returns text (anything else is sent on as JSON), and raises to fail the step: `NodeError` for errors that explain themselves (`retry=False` when trying again can't help), anything else is shown with its traceback in the terminal. `ctx` has `step`, `flow`, `request`, `inputs` (`(step, text)` pairs), `outputs` (each step's latest answer), `session_id`, `vars`, `timeout`, `render(template)`, `path(relative)` (a path inside the project) and `log(text)` (shown in the chat's activity view). The built-in types live in `modulus/core/nodes/builtin/` in the same format, so they double as examples. `modulus apply` picks up changes to a node's code without a restart.

## Deployments

A deployment wires flows to inputs and outputs. Each node names the node its `input` comes from.

```toml
# deployments/default.toml
[deployment]
port = 8080

[api.ask]                     # POST /research: the request goes out to the flow,
path = "/research"            # and what comes back into `input` is the response
input = "research"
input_schema = { question = "string" }
trace = false                 # true: respond {"output": ..., "trace": [what every step did]}

[web.chat]                    # chat with the flow in the chat page `modulus run` opens
path = "/chat"
input = "research"
title = "Research"

[flow.research]
flow = "research"             # flows/research.toml (defaults to the node's name)
input = ["ask", "chat"]       # each request from either runs the flow; the answer goes back to whichever sent it
```

| Node | Output | Input |
| --- | --- | --- |
| `api` | each request's body | the response |
| `web` (`title`, `path`) | each message typed in the chat page | the reply |
| `terminal` (`title`) | each message typed in the terminal | the reply |
| `flow` | the flow's answer | runs the flow on what arrives |
| `text` (`text = "Why is the sky blue?"`) | its text, once, when the deployment starts | |
| `console` | | prints what arrives |
| `file` (`path`, `append`) | without an input: its file's text, once, when the deployment starts (a PDF's or Word file's too) | writes what arrives to a file |

A `web` node is a chat page in the browser, and a `terminal` node is a chat in the terminal `modulus run` runs in. Both are wired the same way (`[terminal.chat]` with `input = "<flow node>"`, and the flow node's `input = "chat"`); only `web` needs a port. Files written before `web` was called that say `[chat.<name>]`, which still works. See [Chatting in the terminal](#chatting-in-the-terminal).

Flows can be chained (`text → flow A → flow B → console`). A request body is turned into the flow's input like this: a plain-text body is used as it is, a JSON body with one string field becomes that string, and any other JSON body is passed on as JSON. A `session_id` field is taken out first and selects the conversation for agents with conversation memory.

### Documents

Agents can work with PDFs, Word files (.docx) and text files three ways:

- **Ask about a file you name in the chat**: give the agent the tools `functions/documents.read_document` and `functions/documents.find_documents` (in the home project). `modulus run documents` in `~/.modulus` is such an app: "read ~/Downloads/report.pdf and tell me the main points", then ask follow-ups.
- **The same file every time**: a `read_file` step before the agent (`path = "~/Documents/handbook.pdf"`, or `"@var:DOCUMENT"` to set it in `modulus.toml`), so every question arrives with the document's text.
- **Many or long documents**: a vector memory with `sources = ["~/Documents/manuals/*.pdf"]`, so the agent is given the parts that match each question.

PDFs are read with pypdf, or on macOS with the system's PDF reader when pypdf isn't installed. A scanned PDF has no text to read.

## Running

`modulus run <deployment>` runs one deployment; without a name it asks which (or runs the only one). `--all` runs every deployment in `deployments/`:

1. It checks the deployment. With `--all`, one with problems is skipped, with the reasons, and the others still start.
2. It pulls any missing Ollama models its agents use.
3. A deployment with `api` or `web` nodes is served on its `port`, so its API endpoints are where its file says. Two deployments can't share a port, and `modulus verify` flags it if they do.
4. It opens the chat page in your browser (`--no-open` to skip that).
5. It sends each `text` node's text through its deployment once.
6. With a `terminal` node, it chats in the terminal, while any `api` and `web` nodes are served in the background. Leaving the chat stops the deployment.

If the deployment has no `api`, `web` or `terminal` nodes, it exits once the text has been processed, which makes deployments like `text → flow → file` batch jobs.

### Chatting in the terminal

A deployment with a `terminal` node chats in the terminal, in the style of Claude Code. Type a message at the `>` prompt, and as the flows work you see each step (`⏺ planner`), each tool its agent calls and the start of what came back (`⏺ read_file(textstats.py)`, `⎿ ...`), how long it thought (`✻ Thought for 4s`), and where its answer went (`⎿ approved → done`). Steps of a flow that a flow step runs are indented under it. A status line below shows what's running, for how long, the tokens written and the cost so far. The reply is rendered as Markdown.

Ctrl+C stops a reply (twice at the prompt to leave; Ctrl+D leaves too). Before each message, files you've changed are reloaded, so edits take effect without a restart.

In terminals that support them, such as [Rex](https://www.superlogical.com/rex), the chat also reports its status and how to restart it:

- **Status** ([OSC 7501](https://www.superlogical.com/rex/docs/build/program-status)): `working` while a reply is on its way, with what's running ("coder is calling run_tests"), `blocked` while a tool waits for your approval or answer, then `done` with the reply's first line, or `error`. The terminal can show it on the tab and notify you, so a chat in a background tab says when it needs you or has finished.
- **Restart** ([OSC 7577](https://www.superlogical.com/rex/docs/build/program-resume)): the command that opens the chat again, in the folder it was started in, so a terminal that restarts (after a reboot or an update) can bring it back. Quitting the chat clears it. Rex asks before running a restart command unless a trust rule in its configuration allows it.

Other terminals ignore these sequences, and they're only written to an interactive terminal. `MODULUS_TERMINAL_STATUS=0` turns them off.

| Command | |
| --- | --- |
| `/trace` | every step of the last reply: its tool calls and results, warnings, output and route |
| `/thinking` | show the models' thinking in full, or only how long they thought |
| `/budget` | what a reply may cost: `/budget 5` (dollars per reply, in place of the flow's `max_cost`), `/budget session 20` (for this chat: when it's spent, new messages wait until you raise it), `/budget off` |
| `/cost` | what this chat has cost so far, with tokens in and out, by agent |
| `/new` | a new conversation: agents with conversation memory forget this one |
| `/help`, `/quit` | |

### The chat page

There's one chat page, at the root of any running deployment's port (`http://localhost:8080/`). The dropdown at its top left switches between the running deployments' web nodes. A deployment with several web nodes lists each one, and deployments without one are shown but can't be selected. Each deployment keeps its own list of chats, and the page remembers the last one you used. A web node's own path (`/chat`, `/chat_2`, ...) still opens the page with that chat selected, and still answers `POST` requests like an api node.

### Seeing what a flow is doing

While a reply is on its way, the chat page shows which step is working, and for an agent, its model calls so far against its limit and how full its model's context is (`coder is calling run_command… turn 7/16 · context 41%`), with its last few tool calls: each one's arguments and the first line of its result. Turn on **Agent activity** for every step, with the full timeline of the working one. "quiet for 40s" appears when a step has shown no sign of life (no token, tool call or model call) for a while.

What a model writes next to its tool calls ("the test fails because the average divides by the text's length") is kept: models that don't think out loud explain themselves there, so you get the reasoning without a thinking model.

Warnings point out a flow that's going round in circles:
- an agent called the same tool with the same arguments, and got the same result, three times in one step;
- a step in a loop gave the same answer as on its previous round (for example, tests failing the same way after the coder "fixed" them);
- a model's request filled 80% or more of its context (`num_ctx` for Ollama), after which it tends to lose track of the start of the conversation. Raise `num_ctx`, or lower `max_tool_iterations`.

The trace (under each reply, and in api responses with `trace = true`) has the same details per step: `turns` (each model call's time, tokens, what it wrote and which tools it called), `tokens` (`input`, `output`, `context_used`, `context`) and `warnings`.

### Stopping a request

While a reply is on its way, the send button becomes **Stop** (or press Esc). The flow stops at once, inside the step it's on: an agent's model request is cut off mid-reply (or while it waits for its turn on the Ollama server), and the reply shows what ran before. A request also stops when whoever sent it goes away (a closed or reloaded chat page, a cancelled `curl`), so a refresh never leaves the deployment busy with an answer nobody will read. Requests the deployment is running for someone else (another tab, the API) show as **running elsewhere** at the top of the chat page; click it to stop them.

From scripts:

```bash
curl localhost:8080/_modulus/deployments                         # each deployment's "runs": id, node, step, query
curl -X POST localhost:8080/_modulus/deployments/default/stop    # stop every request of deployment default
curl -X POST localhost:8080/_modulus/deployments/default/stop/<id>
```

A stopped api request answers with HTTP 409 and `{"error", "stopped": true, "step"}`. A node that loops or waits can check `ctx.stopped()` to return early. OpenAI model requests aren't streamed yet, so they stop when the current request returns rather than mid-reply.

### Pausing and resuming

Every request is saved as it runs: after each step, its progress goes to `.modulus/runs/<deployment>/<id>.json` (which steps are waiting and with what, every step's latest answer, loop counts, and the trace so far; a flow step's flow is saved under it). So a run that stops part way can carry on later instead of starting over:

- **Paused**: stopped with Ctrl+C in the terminal chat, the chat page's Stop, or the stop API.
- **Failed**: a step failed with nothing to handle its error. Fix the cause (a model server that was down, a function's bug), then resume: the failed step runs again.
- **Interrupted**: the process ended mid-run (killed, a crash, a closed terminal).

Resuming carries on from the step that was running, which runs again from its start; steps that had finished aren't run again, flows that had finished give their saved answer, and loops keep their round counts.

| Where | List | Resume |
| --- | --- | --- |
| Terminal chat | `/runs` | `/resume` (the latest), `/resume 2`, `/resume <id>` |
| Command line | `modulus runs [deployment]` | `modulus resume <deployment> [number or id]` |

A run that finishes removes its file; unfinished ones are kept for 14 days (the newest 50 per deployment). A node with side effects outside the flow (a function that advances a counter in a file, an HTTP call that posts something) does them again if it was the step that was running when the run stopped.

### Updating a running deployment

You don't need to restart `modulus run` after changing a graph or a prompt. Save your changes, then either:

- press **Apply** in `modulus config` (`⌘↵`). It saves every file with unsaved changes first, and a green dot on the button shows a deployment is running.
- or run `modulus apply` in a terminal (`modulus apply <deployment>` for just one).

The running deployment re-reads its files and runs the same checks as at startup. It also pulls any new Ollama models, then switches to the new version:

- Requests already in progress finish on the old version.
- Conversation memory and vector memories whose settings didn't change carry over, so open chats continue.
- If the new files have problems, nothing changes and you get the problems back.

An open chat page notices within a couple of seconds, without a refresh. It shows an "updated" note in its top bar, hovering it lists the changed files, and the next message uses the new version.

Changing the `port` or `host` still needs a restart. Text nodes aren't re-run by an update.

`modulus run` finds out about Apply through `.modulus/run/<deployment>.json`, which holds its port and a secret token. Only your user account can read it, and the reload route rejects requests without the token. With no deployment running, `modulus apply` just pulls the models the agents use.

The chat page shows each reply with a trace of the flow: every step's agent, model and round, its tool calls and memory events, and which route it took and why. Agents whose model thinks before answering (Ollama models like qwen3 with `think = true`) show their thinking live, in gray, as it's written. Once the step answers, the thinking folds into a "Thought for 12s" line you can open, and the reply shows only the answer. With `think = true`, thinking counts against `max_tokens`. Give the model room (for example `max_tokens = 4096`) or it can run out before it answers, which the trace points out. Turn on **Agent activity** to watch the flow while you wait: which agent is thinking or calling a tool, and where each one hands off, including loops back (`verifier → revise → researcher`). Under the hood, the chat page sends `"stream": true` and the chat endpoint answers with one JSON object per line as the flow runs (`flow`, `step`, `tool`, `step_done`, then `done` with the output and trace). Any client can do the same. A sidebar lists your chats, like ChatGPT or Claude: start a new one, go back to an earlier one, or delete it. Chats are kept in your browser. Each chat has its own `session_id`, so agents with conversation memory pick up where it left off (until the deployment restarts or the session expires).

## Visual Editor

`modulus config [deployment]` opens a deployment in your browser as node graphs (served locally at `http://localhost:4815`; pass `--port` to change it or `--no-open` to skip launching a browser). It only edits files: run what you build with `modulus run`, and press **Apply** to update the running deployment with your changes (see [Updating a running deployment](#updating-a-running-deployment)).

The sidebar lists the deployment, the flows it runs and their agents; the rest of the project is folded under **Everything else**, and files you create stay listed. `modulus config --all` lists every file. Each opens as its own graph:

- **Agent**: the agent and its providers, LLMs, embedding models, memories and tools, wired by reference. Prompts are kept in files. The agent's side panel previews its prompt; click it to edit it in a full-size editor (or **Write prompt** when it has none). Saving (`⌘S`) writes the agent's prompt file. For an agent without a prompt, that creates `prompts/<agent>.prompt` and points the agent at it. Prompts are optional, and duplicating an agent copies its prompt file. A function tool shows the Python file its `function` names, with an **Open file** link that opens it in a code editor (Tab indents, `⌘S` saves). A file that doesn't exist yet starts with a stub of the function and is created when you save. Function steps in flows have the same link.
- **Flow**: agent steps. Double-click the canvas to place an agent from the library. Drag from a step's `next` port, or one of its route ports, to the step it passes its answer to. Loops are drawn dashed, with each route's label on its wire. Select nothing to see the flow's settings.
- **Deployment**: flows from the library, plus `api`, `web`, `terminal`, `text`, `console` and `file` nodes.

Double-click a step (or a deployment's flow node), or press `↵`, to open the agent (or flow) behind it. The breadcrumbs at the top lead back. Each file you've opened keeps its unsaved changes and undo history while you work on another, and the sidebar marks the ones with unsaved changes. Renaming an agent updates the flows that use it, and renaming a flow updates the deployments that run it.

Pasted nodes get new names where needed, and their wires to each other follow the copies. A wire to a node that wasn't copied is kept if the file you paste into has a node by that name; otherwise it's dropped, and a route that loses its step ends the flow instead. Saving writes only what changed: comments, blank lines and key order in the rest of the file stay as they are. Press `T` to see the exact TOML the graph will write, with changed lines highlighted. The issues badge runs the same checks as `modulus verify`. Edits made to the files in another editor are picked up automatically. Node positions are stored in `.modulus.layout.json`.

| Shortcut | Action |
| --- | --- |
| `⌘S` | Save |
| `⌘↵` | Apply: save everything and update the running deployment |
| `⌘K` | Open a file, add a node, jump to one, or run a command |
| Double-click / `A` | Add a node (in a flow: place an agent) |
| `↵` / double-click a node | Open the agent or flow behind a step or flow node |
| `Backspace` | Delete the selected nodes or wire |
| `⌘Z` / `⇧⌘Z` | Undo / redo |
| `⌘C` / `⌘X` / `⌘V` | Copy, cut and paste the selected nodes, into the same file or another file of the same kind (agent to agent, flow to flow, deployment to deployment) |
| `⌘D` | Duplicate |
| `F` | Fit to screen (or to the selection) |
| `T` | Toggle the TOML preview |
| Drag the canvas | Box select (Shift adds to the selection) |
| Space-drag, middle-drag, scroll | Pan |

## Memory

Agents can remember two kinds of things. Memories are defined in the agent's file; give the agent one or a list of them with `memory = "name"` or `memory = ["a", "b"]`.

**Conversation memory** keeps the recent turns of a session, so follow-ups like "now a bit more" or "go back to where you were" make sense:

```toml
[memory.session]
type = "conversation"
max_turns = 20      # turns of history the agent sees (default 20)
ttl_minutes = 60    # sessions idle this long are forgotten (default 60)
tool_result_chars = 300   # how much of each tool result a turn keeps for later requests (default 300)
persist = true      # optional: keep each session in a file under .modulus/memory/conversations/, so it survives a restart
shared = "myapp"    # optional: every agent whose memory has this name sees one history of the session
```

Each agent keeps its own history within a session, unless the memory is `shared`: then agents that take turns answering the same person (a quick agent and a lead, say) all see the whole conversation. Give each of them the same block.

A session is whatever `session_id` the request includes. Requests without one behave as before, with no history:

```bash
curl -X POST http://localhost:8091/ask -H "Content-Type: application/json" \
     -d '{"message": "Where do we land?", "session_id": "operator-1"}'
```

`session_id` is taken out of the request before the agents see it, and the chat page sends one for each chat. Each agent sees its own earlier turns in the session, including a short summary of the tools it called and what they returned. Conversation memory lives in the deployment's RAM and is lost when it restarts, unless it has `persist = true`.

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
| `path` | `.modulus/memory/<agent>/<name>` | Where to save, relative to the project directory. |
| `namespace` | | A subfolder of `path`, to keep separate stores side by side. |
| `sources` | | Files or globs to load at startup, split into chunks at Markdown headings and paragraphs. Unchanged files are skipped on the next start, and deleted files are removed. |
| `read_only` | `false` | Agents recall from it but don't save into it, e.g. for a knowledge base loaded from `sources`. |
| `max_items` | `5000` | The oldest saved notes are dropped beyond this. Chunks from `sources` are kept. |

Similarity scores depend on the embedding model. With `nomic-embed-text`, related text scores above about 0.5 and unrelated text 0.3 to 0.5. To see the scores and tune `min_score`, search a memory over HTTP while the deployment runs: `GET /_modulus/memory/<agent>/<memory>?q=your+text` (`GET /_modulus/memory` lists them; `POST` `{"text": ...}` adds a note, `DELETE .../<id>` removes one). A store remembers which embedding model built it and refuses to load with a different one, because vectors from different models can't be compared.

Two tool types give the model direct access to a vector memory, for when it should decide what to look up or keep:

```toml
[tool.search_notes]
type = "vector_lookup"     # search(query, k)
memory = "notes"

[tool.save_note]
type = "memory_write"      # save(text)
memory = "notes"
```

The chat page, and API nodes with `trace = true`, show what each agent recalled and saved. In the trace, each step has a `memory` list:

```json
[
  {"memory": "session", "direction": "recall", "detail": "2 earlier turns", "is_error": false},
  {"memory": "guide", "direction": "recall", "detail": "1 recalled (0.67)", "is_error": false},
  {"memory": "session", "direction": "save", "detail": "saved turn", "is_error": false},
  {"memory": "notes", "direction": "save", "detail": "saved exchange", "is_error": false}
]
```

[`examples/memory`](examples/memory) uses all of these together: a field assistant with conversation memory, a read-only field guide loaded from `docs/`, and notes kept between conversations.

In Docker, mount a volume at the memory folder (for the memory example, `-v modulus-memory:/app/examples/memory/.modulus`) or saved notes are lost when the container is removed.

## Design Philosophy

- **Declarative**: Define what your system should do, not how it should do it.
- **Composable**: Combine building blocks like LLMs, agents, and tools into flexible pipelines.
- **Transparent**: No hidden behavior. What you configure is exactly what runs.
- **Source-first**: You own your code and your infrastructure.

## Roadmap

- [x] LLM and provider abstraction
- [x] Agents, flows (with branches and loops) and deployments as separate files
- [x] FastAPI-based deployments, with a chat page
- [x] Custom tool loading with type and description extraction
- [x] Vector and conversation memory
- [x] Visual editor for agents, flows and deployments
- [ ] Testing agents and flows from the editor
- [x] Conditional edges, retries, timeouts and error handling in flows
- [x] Node steps in flows (HTTP, functions, templates, files) and project node types
- [x] Agents handing work to agents, with model tiers set from one place
- [x] Costs per step and request, and budgets that stop a runaway request
- [x] A coding agent (`modulus run coder`) and a builder that can build more
- [x] Streaming replies (Ollama, Gemini and Anthropic)
- [ ] Parallel branches in flows
- [ ] A repository of nodes and flows to download
- [ ] Run history and replay
- [ ] Deployment nodes that pull and push data outside Modulus (schedules, webhooks, MQTT)

See [ROADMAP.md](ROADMAP.md) for the details of each item, with design sketches and where to start in the code.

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

Contributions to documentation, examples, and testing are also very welcome. [AGENTS.md](AGENTS.md) explains how the code is organized, how to test it and the conventions it follows, for people and coding agents alike.

## Inspiration

Modulus is inspired by Terraform (for declarative IaC) and LangChain (for tool and agent orchestration).

## Get Involved

Modulus is still in its early stages, and your feedback is extremely valuable. If you're building intelligent systems and want more control over how you define and deploy them, we’d love for you to try Modulus and share your thoughts.

```bash
git clone https://github.com/yourusername/modulus.git
cd modulus
modulus init my-project && cd my-project
modulus run
```

Follow the repo for updates, join discussions, or open issues with ideas and feature requests.

Modulus is your declarative AI infrastructure toolkit. Build with precision. Deploy with confidence.
