# Modulus

Modulus is a declarative framework for building applications out of AI agents. You describe agents, and the flows that connect them, in plain TOML files. Modulus runs them, serves them, shows you what they're doing, and keeps their cost under control.

It comes with two applications built entirely from those files:

- **`modulus`**, a chat about your repository in the terminal: it answers and does small things at once, and escalates larger work to a coding agent or a coordinator.
- **`modulus flow`**, a chat that builds Modulus applications from a description.

## Quickstart

Modulus needs Python 3.11 or later.

```bash
pip install flyby-modulus     # or: uv pip install flyby-modulus
```

**Code with it.** The first run asks which providers and models to use, and where your keys are. A model on your own machine works too, free and with nothing leaving it: Ollama, or any OpenAI-compatible server such as vLLM, LM Studio or llama.cpp.

```bash
cd ~/code/my-project
modulus
```

**Build with it.** Describe an application ("a science trivia quiz I can chat with"), and Modulus Flow writes it, tries it and fixes what's wrong.

```bash
modulus flow
```

**Start from an example.** This creates a project with the research flow below, and serves it over HTTP and a chat page:

```bash
modulus example research
cd research
export OPENAI_API_KEY=...     # or point the agents at another provider
modulus run app               # serves port 8080 and opens the chat page
```

[`examples/memory`](examples/memory) is a complete project that runs on a local Ollama server.

## How it works

| Building block | What it is | File |
| --- | --- | --- |
| **Agent** | A model with a prompt, tools, memory and a budget. | `agents/<name>.toml` |
| **Flow** | Nodes and how work moves between them: agents, steps that need no model (Python functions, HTTP calls, templates), and other flows. Triggers bring work in, and replies send answers out. | `flows/<name>.toml` |

In this flow a researcher drafts, an analyst checks the reasoning, and a verifier sends the work back until it's right:

```toml
# flows/research.toml
[flow]
start = "researcher"
max_rounds = 3                 # the loop runs at most three times
max_cost = 2.00                # the most one request may spend, across every agent

[node.researcher]
agent = "researcher"
next = ["analyst"]

[node.analyst]
agent = "analyst"
next = ["verifier"]

[node.verifier]
agent = "verifier"
routes = [
    { label = "approved", to = "@exit", when = "The answer is correct and supported by the evidence" },
    { label = "revise", to = "researcher", when = "Something is missing, wrong or unsupported" },
]
```

Flows can branch, run nodes in parallel, loop, and route each request to the cheapest agent that can handle it. Agents can hand tasks to other agents, call Python functions and MCP servers, load skills, remember conversations and documents, and stop to ask a person. People reach a flow from the terminal, a chat page, an HTTP API or Discord. [Agent orchestration](docs/orchestration.md) shows each pattern with a complete example.

Every application also gets:

- **Cost control.** Every model call is priced, and budgets on an agent, a flow or a request stop the work under them.
- **Reliability.** Retries, timeouts, error routes, fallback models and capped loops. Runs are checkpointed after every node, so a stopped run can resume.
- **Visibility.** Each node, model turn, tool call and route shows as it happens, and every run keeps its trace.
- **Fast iteration.** `modulus apply` reloads a running flow in place, `modulus config` edits it as a node graph, and `modulus eval` measures whether a change helped.
- **Scripting.** `modulus run <flow> -p "..."` answers one request and exits, for scripts and CI.

Providers: Anthropic (directly or on Vertex AI), OpenAI, Google Gemini (with an API key or on Vertex AI), Ollama and vLLM.

## The modulus chat

`modulus` reads and searches the code, edits files, runs commands and tests, and reports what it did. A quick agent takes each message first, so questions and small changes are done at once and don't pay for a strong model. It escalates a larger change to the coder, which works on its own git branch and merges only once the repository's tests show no new failures, with a review for larger ones; and a big job to a coordinator, which splits it over several sessions. The chat says where each request goes. Commands that could do harm ask first, and `/undo` takes back the last request.

```bash
modulus                                  # chat about this repository
modulus --continue                       # carry on the last conversation here
modulus -p "fix the flaky auth test"     # one request, then exit
```

On four small tasks in this repository in December 2026, the coding agent (`modulus run code`) passed all four for $0.19; Claude Code passed all four for $1.37. [The guide](docs/code.md#speed-and-cost) has the setup, and you can measure it on your own models with `modulus eval evals/code.toml`.

## Documentation

| Guide | |
| --- | --- |
| [The modulus chat](docs/modulus.md) | What `modulus` opens: who takes a request, escalation, and keeping one where it is. |
| [The coding agent](docs/code.md) | `modulus run code`: commands, how a request is handled, its tools, permissions, cost and settings. |
| [Modulus Flow](docs/modulus-flow.md) | The application that builds applications. |
| [Agent orchestration](docs/orchestration.md) | The patterns, each with a complete example: pipelines, fan-out and join, critic loops, routers, leads and helpers, checks without a model, people in the loop, and how to choose. |
| [Projects](docs/projects.md) | Project layout, the home project, `[vars]` and where values come from, keys and secrets, model tiers, first-run setup questions. |
| [Agents](docs/agents.md) | Agents, providers, LLMs and fallbacks, costs and budgets, tools (Python functions, MCP servers, other agents), context, compaction. |
| [Flows](docs/flows.md) | Nodes, edges and conditions, routes, loops, parallel nodes, failures and retries, flows inside flows, node types and your own. |
| [Triggers and replies](docs/triggers.md) | How people reach a flow: the terminal chat, chat page and API, ports, requests, concurrency, writing your own triggers and replies. |
| [Packs](docs/packs.md) | Installing, using and writing packs of node types, agents and flows. |
| [Running](docs/running.md) | `modulus run`, one-request mode, the terminal chat and the chat page, watching and stopping requests, pausing and resuming, run history and replay, live updates, evals. |
| [The session protocol](docs/protocol.md) | The spec of how running sessions talk to each other, for programs: requests, reports, delivery, limits, versions. |
| [Memory](docs/memory.md) | Conversation memory and vector memory. |
| [The editor](docs/editor.md) | Editing projects as node graphs, the Test pane, shortcuts. |
| [Command line](docs/cli.md) | Every command and option. |

Upgrading a project from Modulus 0.22 or earlier? Convert it with Modulus 0.32 first (`pip install 'flyby-modulus<0.33'`, then `modulus migrate`).

## Contributing

Contributions are welcome: fork the repository, make your change on a branch, and open a pull request that says what it does and why. [AGENTS.md](AGENTS.md) explains how the code is organized, how to test it and the conventions it follows, for people and coding agents alike, and [Where things live](docs/contributing/where-things-live.md) lists the files of each part. For ideas, questions and bugs, open an issue.

## License

Modulus is licensed under the **Mozilla Public License 2.0 (MPL 2.0)**. You're free to use, modify and redistribute it under the terms of the MPL; changes to existing MPL-licensed files must be shared under the same license, and new files you create, kept separate from them, can be licensed as you choose. See [LICENSE](./LICENSE) for the full text.
