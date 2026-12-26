# Modulus

Modulus is a declarative framework for building AI agent applications. Agents, flows, prompts, and tools are defined in TOML and Python files rather than boilerplate orchestration code.

## Home Project (`~/.modulus`) vs Local Projects

- **Home project (`~/.modulus`)**: Created automatically the first time a command needs it. Stores your global configuration (`modulus.toml`), built-in workflows (`modulus` for working in a repository, `code` for its coding agent alone, `flow` for building/editing projects), and shared skills. When you run `modulus` outside a project directory, it uses `~/.modulus`.
- **Local project**: Any directory containing a `modulus.toml` file (created with `modulus example <dir>` or by adding `modulus.toml`). Commands run inside a local project use that project's files.

## Project Layout

```text
modulus.toml            # Project config, [vars] (API keys, URLs, models, pricing)
agents/<name>.toml      # Agent definitions: providers, models, system prompts, tools
flows/<name>.toml       # Workflows: [node.*] blocks connecting agents, conditions and loops; trigger
                        # nodes (terminal chat, chat page, HTTP API) bring work in, reply nodes answer
prompts/<name>.prompt   # System prompt templates referenced by agents
functions/<name>.py     # Python tool functions (@function) agents can call
skills/<name>/SKILL.md  # Reusable instruction packs agents can load on demand
```

## Common CLI Commands

- `modulus update` — Refresh the built-in templates in `~/.modulus` (`modulus example <dir>` creates a new example project).
- `modulus flow --setup` — Ask the setup questions again: LLM providers, credentials and models.
- `modulus verify` — Validate project TOML files, references, and provider settings.
- `modulus run [flow]` — Run a flow's triggers (terminal chat, HTTP server), or one request with `-p`.
- `modulus flow` — Launch the built-in Modulus Flow assistant to design or edit Modulus projects.
- `modulus` — Chat about the current git repository: small things are done at once, larger work goes to the coding agent or a coordinator.
- `modulus run code` — Launch the built-in coding agent alone.
- `modulus config [flow]` — Edit a flow and its agents as node graphs.
- `modulus eval` — Run evaluations defined in the project.

## Configuration & Providers

- Settings and secrets live in `modulus.toml` under `[vars]` (or in environment variables).
- Reference variables in agent/provider configs with `@var:NAME` or `@env:NAME`.
- Supported providers are `anthropic`, `anthropic-vertex`, `openai`, `gemini`, `vertex`, `ollama`, and `vllm`.
- `modulus update` updates the built-in `modulus`, `code` and `flow` files in `~/.modulus` while preserving your `modulus.toml` settings.

## Getting Started (For Users & Agents)

1. Run `modulus verify` to check the current setup and any missing credentials.
2. Inspect `modulus.toml` to see configured `[vars]` and model pricing.
3. Browse `agents/` and `flows/` to see how workflows are wired together.
4. Run `modulus run <flow>` to serve a flow with triggers, or `modulus` / `modulus flow` for interactive assistance.
