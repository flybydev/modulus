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
│   ├── research.toml       which nodes run, and how answers move between them
│   └── app.toml            triggers and replies: how people reach research (a chat page, an API)
├── prompts/                prompt files (prompt = "@file:prompts/researcher.prompt")
├── functions/              Python functions used as tools, function nodes and conditions
├── nodes/                  your own node types, one folder each (optional)
├── packs/                  installed packs, one folder each (optional; see Packs)
├── skills/                 skills the project's agents can load, one folder each with a SKILL.md (optional)
├── evals/                  eval files for `modulus eval` (optional)
├── permissions.toml        the coder's command rules (home project, optional)
└── .modulus/               runtime state: memories, run history, eval results, sessions (git-ignored)
```

A rule in `permissions.toml` names a program by its last path part, so `check.sh` also covers `scripts/check.sh --fast` and any other `check.sh`; write a path (`scripts/check.sh`) to match only that path.

`modulus example <folder>` creates a project with a working example (a researcher, analyst and verifier in a loop). `modulus new <name>` adds an empty flow to the current project. `modulus verify` checks everything without running it, and `modulus show` lists what's there.

## The home project

Commands work on the project in the current folder when it has a `modulus.toml`, and otherwise on your home project: `~/.modulus`, or the folder `$MODULUS_HOME` names. `--project <folder>` picks one explicitly.

The home project holds the applications that come with Modulus ([the modulus chat](modulus.md), [the coding agent](code.md) and [Modulus Flow](modulus-flow.md)) and whatever Flow makes for you. Keeping everything there means any application can use any agent or flow, wherever you run `modulus` from. Any command that needs it creates it the first time it runs, and `modulus update` brings their files up to date with a newer Modulus, keeping your `modulus.toml` and adding only settings it needs and doesn't have yet.

A setting whose default is in the code is a commented-out line in a new `modulus.toml` (`# TEST_SCOPE = "auto"`): take the `# ` off to change it. Older versions wrote such defaults as values, so a default that changed since stayed as it was. An update now moves a value that is still the old default to the new one, once, with the comment above it. `modulus update` says so, and so does the next `modulus` chat. Set the old value again and it stays.

**Upgrading to 0.57.** `CODE_APPROVALS` moves from `"ask"` to `"auto"` in a home project that still has the default from before 0.51: a cheap model then approves what you asked for and ordinary work, and you're asked about the rest (see [Safety and permissions](code.md#safety-and-permissions)). To keep being asked about each action, set it back after the update: `CODE_APPROVALS = "ask"` under `[vars]` in `~/.modulus/modulus.toml`. A value you chose yourself in a home made with 0.51 or later isn't changed.

Home files you edited now take more updates: a change next to your edit no longer keeps the whole file on its old version, and files left behind that way by earlier updates are merged when they can be. If you see a line about a `<file>.new` when a chat opens, that file still needs you: see the next section.

### When an update meets your edits

Modulus keeps the version each home file came from (in `.modulus/template-base/`), so an update can tell your edits from its own changes and merge the two. This works offline and doesn't need git.

When you and the new version changed the same lines, or the merged file wouldn't load, your file stays exactly as it is and the new version is saved beside it as `<file>.new`. Every chat you open from the home project then shows a line naming the file, until you settle it in one of two ways:

- **Keep yours:** copy what you want from `<file>.new` into your file, then delete the `.new`. Deleting it without copying anything keeps your file as it is. Later updates merge from there.
- **Take the new version:** move the `.new` over your file, for example `mv ~/.modulus/flows/coding.toml.new ~/.modulus/flows/coding.toml`.

If a later version can be merged, that happens by itself and the `.new` goes away. A `.new` that Modulus removes or replaces is first copied to `.modulus/replaced/` when it isn't a version Modulus knows, for example because you edited it. The update says so in a line naming the copy, and so does the next chat.

A file that Modulus installed and a new version no longer has is removed. When you had edited it, your copy is moved to `.modulus/replaced/`, with the same line saying where. `modulus.toml` and files you made yourself are never removed, and neither is a file from before Modulus kept these records (0.30), because it can't tell whose that is.

A Python file you edited can't work any more when it imports a module that the new version moved or removed, for example your own `functions/code.py`. The new version's file then takes its place, and your copy goes to `.modulus/replaced/`, again with a line saying where, so you can make your change in the new file.

Nothing is updated or removed while another session uses the home project. An update that's stopped partway is finished by the next one.

A project usually holds several applications, each a flow with [triggers](triggers.md), so `modulus run` and `modulus config` work on one at a time: name it (`modulus run <flow>`), or choose from the list they show. `--all` runs every flow that has triggers, or shows every file in the editor.

The folder a command was started in is kept as `MODULUS_CWD`, so applications that work on files where you are (like the coder, in your repository) know where that is, even though the command runs from the project.

## Values from elsewhere: `@var:`, `@env:`, `@file:`

Most values in agent files can come from somewhere else, so secrets and shared settings stay out of the files:

| Reference | Value |
| --- | --- |
| `"@var:NAME"` | `NAME` under `[vars]` in `modulus.toml`. A var can point at another (`PROVIDER_STRONG = "@var:PROVIDER"`). |
| `"@env:NAME"` | The environment variable. |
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

## Monthly budget

A project can cap its total monthly spend across all runs under `[budget]` in `modulus.toml`:

```toml
[budget]
monthly = 50.0   # dollars per UTC month
warn_at = 0.8    # fraction between 0 and 1 (default: 0.8)
```

Each node charges its model cost to the month's ledger (`budget/<YYYY-MM>.json` in the project's state store) when it finishes. Before each agent or flow node starts (the nodes that can call a model), a run reads `[budget]` from `modulus.toml`, so a raised cap takes effect without a restart; functions, templates and replies still run when the month is spent, so an answer that's ready still gets sent. When spend reaches `monthly`, runs pause with status `"waiting"` (kind `"budget"`) and resume on the flow's next background sweep (`sweep_every`) once the cap is raised or a new month begins. Run `modulus budget` to see the current month's spend, cap, and waiting runs.

## Traces (OpenTelemetry)

With `[telemetry]` in `modulus.toml`, every run is sent as an OpenTelemetry trace to a collector, so you can see runs in Jaeger, Grafana Tempo, Honeycomb, Datadog or any other tool that takes OTLP:

```toml
[telemetry]
endpoint = "http://localhost:4318"          # the collector's OTLP/HTTP address (default: OTEL_EXPORTER_OTLP_ENDPOINT, else this)
headers = { x-honeycomb-team = "@env:HONEYCOMB_KEY" }
service_name = "support-bot"                # default: modulus
content = false                             # true also sends inputs, answers and tool arguments
```

A trace has a span for the run, one for each node it ran (nested as flows and agent tools nest), one for each model call, with the model, input and output tokens and cost as OpenTelemetry's `gen_ai` attributes, and one for each tool call. Failed runs and tool errors are marked as errors. The spans are built as the run goes and sent when it ends, on a background thread, as OTLP over HTTP in JSON. That needs nothing installed. A collector that can't be reached is reported once and never holds up or fails a run. What people asked and what the agents answered stays out of the trace unless `content = true`, since the collector may be someone else's service. `enabled = false` turns it off without deleting the table. `modulus verify` checks the table.

## Runtime state

`.modulus/` holds what a project accumulates as it runs, and should be git-ignored:

| Folder | |
| --- | --- |
| `memory/` | Vector memories, and conversations with `persist = true` |
| `runs/` | Run history, and checkpoints of unfinished runs |
| `evals/` | Eval results |
| `sessions/` | The last conversation per flow and folder, for `--continue` |
| `run/` | Running flows' ports and tokens, for Apply and the Test pane (readable only by you) |

Run records, leases and locks, the monthly budget ledger and when each schedule last fired go through the project's state store, which every process serving the project shares. Writes to it are compare-and-swap, so two processes never overwrite each other's changes unnoticed. `[state]` in `modulus.toml` chooses where it keeps them:

```toml
[state]
backend = "sqlite"              # local (the default), sqlite, or memory
path = ".modulus/state.db"      # sqlite only: the database file, relative to the project
```

`local` keeps one file per value under `.modulus/` (the `runs/` folder above, `budget/`, `schedules/`). `sqlite` keeps them all in one SQLite database, which holds up better with many runs and with several processes writing at once, such as a chat page, an API and a schedule serving the same project; it needs nothing installed (Python's own `sqlite3`). `memory` keeps nothing after the process ends, for tests. Changing the backend starts from an empty store: earlier runs stay in the old one. What all sessions on the machine share, such as whose turn it is to [run a full test suite](code.md#how-it-works), is always kept as files in the home project's `.modulus/` folder, whatever `[state]` says.
