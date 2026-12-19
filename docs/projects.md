# Projects

A Modulus project is a folder of TOML files. File names are the names things are referred to by, and paths inside the files (prompts, functions, memory folders) are relative to the project folder, where `modulus.toml` is. Every command runs from there.

## Layout

```
.
├── modulus.toml            [vars] for @var:NAME references, [prices], [setup]
├── agents/
│   ├── researcher.toml     each agent's own providers, LLMs, tools and memories
│   └── verifier.toml
├── flows/
│   └── research.toml       which steps run, and how answers move between them
├── deployments/
│   └── default.toml        API endpoints, chat pages, terminal chat, inputs and outputs, wired to flows
├── prompts/                prompt files (prompt = "@file:prompts/researcher.prompt")
├── functions/              Python functions used as tools, function steps and conditions
├── nodes/                  your own node types, one folder each (optional)
├── skills/                 skills the project's agents can load, one folder each with a SKILL.md (optional)
├── evals/                  eval files for `modulus eval` (optional)
├── permissions.toml        the coder's command rules (home project, optional)
└── .modulus/               runtime state: memories, run history, eval results, sessions (git-ignored)
```

A rule in `permissions.toml` names a program by its last path part, so `check.sh` also covers `scripts/check.sh --fast` and any other `check.sh`; write a path (`scripts/check.sh`) to match only that path.

`modulus example <folder>` creates a project with a working example (a researcher, analyst and verifier in a loop). `modulus new <name>` adds an empty deployment to the current project. `modulus verify` checks everything without running it, and `modulus show` lists what's there.

## The home project

Commands work on the project in the current folder when it has a `modulus.toml`, and otherwise on your home project: `~/.modulus`, or the folder `$MODULUS_HOME` names. `--project <folder>` picks one explicitly.

The home project holds the applications that come with Modulus (Modulus code and Modulus Flow) and whatever Flow makes for you. Keeping everything there means any application can use any agent or flow, wherever you run `modulus` from. Any command that needs it creates it the first time it runs, and `modulus update` brings their files up to date with a newer Modulus, keeping your `modulus.toml` and adding only settings it doesn't have yet.

A project usually holds several applications (deployments), so `modulus run` and `modulus config` work on one at a time: name it (`modulus run <deployment>`), or choose from the list they show. `--all` runs every deployment, or shows every file in the editor.

The folder a command was started in is kept as `MODULUS_CWD`, so applications that work on files where you are (like the coder, in your repository) know where that is, even though the command runs from the project.

## Values from elsewhere: `@var:`, `@env:`, `@secret:`, `@file:`

Most values in agent files can come from somewhere else, so secrets and shared settings stay out of the files:

| Reference | Value |
| --- | --- |
| `"@var:NAME"` | `NAME` under `[vars]` in `modulus.toml`. A var can point at another (`PROVIDER_STRONG = "@var:PROVIDER"`). |
| `"@env:NAME"` | The environment variable. |
| `"@secret:NAME"` | The project's secret store (see below). |
| `"@file:path"` | The contents of a file holding only the value (a key file). `~` is your home folder. |
| `"@file:path#NAME"` | `NAME` in a `.env` file. |

```toml
# modulus.toml
[vars]
OLLAMA_URL = "http://192.168.1.114:11434"

# agents/assistant.toml
[provider.local]
type = "ollama"
base_url = "@var:OLLAMA_URL"     # one line in modulus.toml moves every agent to another server
```

A provider's `type` and an LLM's `model` can come from `[vars]` too, so one line switches every agent that uses them.

### The secret store

A secret is a named value kept in its own file, `.modulus/secrets/NAME`, which only you can read and which the project's git ignore leaves out. Reference it as `@secret:NAME` anywhere `@env:NAME` works, so one key serves every agent, provider and node that names it:

```toml
[provider.main]
type = "openai"
api_key = "@secret:OPENAI_API_KEY"
```

In `modulus config`, a provider's `api_key` and any node setting of kind `secret` is a masked field. Pick a secret you've saved, or choose "New secret", name it and paste the value: the editor sends the value to its server once, which keeps it in the store, and writes only `@secret:NAME` into the file. Nothing in the editor can read a value back (it lists names only), and the editor's file API refuses the `.modulus/` folder. `modulus verify` reports a `@secret:` key that isn't in the store, and crash logs have stored values scrubbed out. Names start with a letter and use letters, digits and underscores. A secret is local to the project folder, so copy it to another machine yourself, and share a project by sharing its files without `.modulus/`.

## Keys

A provider without an `api_key` uses `<TYPE>_API_KEY` from `[vars]` if it's set, and otherwise its SDK's own environment variable (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`). Settings record where a key is, never the key:

```toml
[vars]
ANTHROPIC_API_KEY = "@file:~/.modulus/.secrets/anthropic.key"
OPENAI_API_KEY = "@env:WORK_OPENAI_KEY"
```

Keys are never printed or logged, and error messages that could contain one are scrubbed.

## Model tiers

The home project's agents don't name models. They name tiers, set once in `modulus.toml`:

```toml
# modulus.toml
[vars]
PROVIDER = "anthropic"
PROVIDER_CHEAP = "@var:PROVIDER"
MODEL_CHEAP = "claude-haiku-5-5"
MODEL_MID = "claude-sonnet-5-5"
MODEL_STRONG = "claude-opus-5-5"
EFFORT_MID = "low"

# agents/<name>.toml
[provider.main]
type = "@var:PROVIDER_MID"

[llm.default]
provider = "main"
model = "@var:MODEL_MID"
effort = "@var:EFFORT_MID"
```

Changing a tier moves every agent on it. Your own projects can use the same convention, or any other names.

## Profiles

A `[profile.<name>]` table in `modulus.toml` defines a named set of `[vars]` overrides, so you can switch providers, models or other settings together:

```toml
[profile.gemini]
PROVIDER = "gemini"
PROVIDER_CHEAP = "gemini"
PROVIDER_MID = "gemini"
PROVIDER_STRONG = "gemini"
MODEL_CHEAP = "gemini-4-hydrogen"
MODEL_MID = "gemini-4-neon"
MODEL_STRONG = "gemini-4-carbon"

[profile.mix]
PROVIDER_STRONG = "anthropic"
MODEL_STRONG = "claude-opus-5-5"
PROVIDER_MID = "vertex"
MODEL_MID = "gemini-4-neon"
```

Pass `--profile <name>` to `modulus run` or `modulus` to start with a profile, or switch mid-session in a terminal chat with `/profile <name>` (`/profile` lists available profiles; `/profile default` resets to `[vars]`).

The home project's agents take their server address from `PROVIDER_BASE_URL_CHEAP`, `PROVIDER_BASE_URL_MID` and `PROVIDER_BASE_URL_STRONG`, which default to `PROVIDER_BASE_URL`. Set one tier's address to run that tier on your own server while the others stay on a hosted provider; setting `PROVIDER_BASE_URL` itself moves every tier, so a hosted provider would be sent to your server too:

```toml
[profile.local_cheap]
PROVIDER_CHEAP = "vllm"
MODEL_CHEAP = "qwen3.6-35b-a3b"
PROVIDER_BASE_URL_CHEAP = "http://gpu-box:8000/v1"
VLLM_API_KEY = "@file:~/.modulus/.secrets/vllm.key"
```

## First-run setup questions

A project can ask questions the first time it runs: a `[setup]` table in `modulus.toml` makes `modulus run` ask which providers to use, where each key is, which model each tier runs and how hard the models think, and write the answers to `[vars]`. `modulus run --setup` asks again.

```toml
[setup]
title = "the helpdesk"
done = "HELPDESK_SETUP"            # the var set once it's answered; empty means "ask"
command = "modulus run helpdesk --setup"
tiers = [
    { name = "STRONG", job = "answers that need care" },
    { name = "FAST", like = "CHEAP", job = "routing" },   # like: start from a provider's cheap model
]
efforts = [
    { label = "Balanced (recommended)", values = { EFFORT_STRONG = "", EFFORT_FAST = "low" } },
    { label = "Fast", values = { EFFORT_STRONG = "low", EFFORT_FAST = "low" } },
]
```

The answers become `PROVIDER_<TIER>` and `MODEL_<TIER>` in `[vars]`, plus where each key is. A key the person types is saved to `.secrets/` in the project, readable only by them, and checked by listing the provider's models (which costs nothing). Without a terminal (in CI, with `-p`), nothing is asked and the current settings are used. The coder's first-run questions are this table, in the home project.

## Prices

Costs are worked out from each model's price per million tokens. Claude's prices are built in; others go under `[prices]`:

```toml
[prices]
"gemini-4-neon" = { input = 3.00, output = 15.00, cached_input = 0.15 }
```

See [Agents: what it costs](agents.md#what-it-costs).

## Runtime state

`.modulus/` holds what a project accumulates as it runs, and should be git-ignored:

| Folder | |
| --- | --- |
| `memory/` | Vector memories, and conversations with `persist = true` |
| `runs/` | Run history, and checkpoints of unfinished runs |
| `evals/` | Eval results |
| `sessions/` | The last conversation per deployment and folder, for `--continue` |
| `run/` | Running deployments' ports and tokens, for Apply and the Test pane (readable only by you) |
