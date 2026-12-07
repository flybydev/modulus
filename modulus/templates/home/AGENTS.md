# Modulus

Modulus is a declarative framework for building AI agent applications. Agents, flows, deployments, prompts, and tools are defined in TOML and Python files rather than boilerplate orchestration code.

## Home Project (`~/.modulus`) vs Local Projects

- **Home project (`~/.modulus`)**: Created by `modulus init`. Stores your global configuration (`modulus.toml`), built-in workflows (`flow` for building/editing projects, `coder` for coding in a repository), and shared skills. When you run `modulus` outside a project directory, it uses `~/.modulus`.
- **Local project**: Any directory containing a `modulus.toml` file (created with `modulus init <dir>` or by adding `modulus.toml`). Commands run inside a local project use that project's files.

## Project Layout

```text
modulus.toml            # Project config, [vars] (API keys, URLs, models, pricing)
agents/<name>.toml      # Agent definitions: providers, models, system prompts, tools
flows/<name>.toml       # Multi-step workflows connecting agents, conditions, and loops
deployments/<name>.toml # Entrypoints: terminal chat, HTTP/SSE server, or one-shot run
prompts/<name>.prompt   # System prompt templates referenced by agents
functions/<name>.py     # Python tool functions (@function) agents can call
skills/<name>/SKILL.md  # Reusable instruction packs agents can load on demand
```

## Common CLI Commands

- `modulus init` — Initialize `~/.modulus` (or `modulus init <dir>` for a new project; `--update` refreshes built-in templates).
- `modulus setup` — Interactive wizard to configure LLM providers and credentials.
- `modulus verify` — Validate project TOML files, references, and provider settings.
- `modulus run [deployment]` — Run a deployment (terminal chat, HTTP server, or one-shot).
- `modulus flow` — Launch the built-in Modulus Flow assistant to design or edit Modulus projects.
- `modulus code` — Launch the built-in coding agent in the current git repository.
- `modulus config [name]` — Inspect or edit configuration and deployment settings.
- `modulus eval` — Run evaluations defined in the project.
- `modulus doctor` — Diagnose environment, provider credentials, and setup issues.

## Configuration & Providers

- Settings and secrets live in `modulus.toml` under `[vars]` (or in environment variables).
- Reference variables in agent/provider configs with `@var:NAME` or `@env:NAME`.
- Supported providers include `anthropic`, `openai`, `gemini`, `ollama`, `grok`, and `vertexai`.
- `modulus init --update` updates built-in `flow` and `coder` files in `~/.modulus` while preserving your `modulus.toml` settings.

## Getting Started (For Users & Agents)

1. Run `modulus doctor` or `modulus verify` to check the current setup and any missing credentials.
2. Inspect `modulus.toml` to see configured `[vars]` and model pricing.
3. Browse `agents/`, `flows/`, and `deployments/` to see how workflows are wired together.
4. Run `modulus run <deployment>` to start a deployment, or `modulus code` / `modulus flow` for interactive assistance.
