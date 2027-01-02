# Agents

An agent file holds everything the agent needs: an `[agent]` table, and the blocks it uses. Block names are local to the file, so every agent can call its model `default`.

```toml
# agents/researcher.toml
[agent]
description = "Finds evidence and drafts an answer"   # shown in the editor's library
prompt = "@file:prompts/researcher.prompt"            # or the prompt inline; optional
llm = "default"
tools = ["search"]
memory = ["session", "notes"]
max_tool_iterations = 5
max_cost = 0.50

[provider.openai]
type = "openai"
api_key = "@env:OPENAI_API_KEY"

[llm.default]
provider = "openai"
model = "gpt-5"

[tool.search]
type = "function"
function = "functions/search.search"

[memory.session]
type = "conversation"
```

## How an agent answers

1. It recalls from its memories: earlier turns of the conversation (replayed as real messages, tool calls included) and notes from vector memory that match the request.
2. It calls its model with its prompt, what it recalled and the request.
3. If the model asks for tools, they run (several read-only ones at the same time), their results go back, and the model is called again. This repeats up to `max_tool_iterations` rounds, then the model must answer. A few rounds before that limit (5, or 2 when the limit is under 25), and again at the last one, a note with the newest tool result (or message) tells it how many are left, so it finishes what matters and says what is open.
4. It saves the exchange to its memories, and reports what it cost.

Tool errors (bad arguments, an unknown tool, an exception) go back to the model as errors so it can correct itself, instead of failing the request. If the model makes exactly the same call with exactly the same result three times, the result it gets says so; after five, its tools are switched off and it has to answer with what it has. When six tool calls in a row fail, each a little different (an edit whose text never matches, a command retried with new flags), the sixth result tells it to stop and rethink, and a warning ("6 tool calls failed in a row: it may be stuck") goes to the chat and to programs following the session.

An agent that had to answer before it was finished with its tools was cut short: `cut_short` says why (`rounds`, the limit above; `budget`, its `max_cost`; `repeats`, the same call over and over) in its step of the trace and in its `step_done` event. When another agent handed it the task, that agent is told with the answer.

## `[agent]` settings

| Setting | |
| --- | --- |
| `prompt` | The system prompt, inline or `"@file:prompts/<name>.prompt"`. A file beside it named for the model's family, like `prompts/<name>.gemini.prompt` (or `.claude`, `.gpt`, `.qwen`, `.llama`: the letters the model's name starts with), is added at the end when the agent runs on that family, so one prompt carries what particular models need to be told. |
| `llm` | The `[llm.<name>]` block it uses. |
| `tools`, `memory` | The tool and memory blocks it uses. A tool name can be an MCP block, which brings all of the server's tools. |
| `title` | The name people see for the agent in the terminal chat, when it isn't the file's name: `title = "coder"`. Only for showing: flows, traces, costs and saved runs go by the file's name. |
| `description` | One line, shown in the editor's library. |
| `max_tool_iterations` | Rounds of tool calls before it must answer (default 5). |
| `max_tool_iterations_function` | A function (`"functions/<file>.<fn>"`, without arguments) that returns that number for each request instead, by the size of the work. `max_tool_iterations` counts when it fails, and a limit you set with `/turns` wins over it. |
| `continue_at_limit` | How many times it goes on by itself when it reaches that limit with work open (default 0): in the same conversation, with as many rounds again, 80 at most. The chat says so each time. `max_cost` still ends it. |
| `max_cost` | The most one request may cost, in dollars, with the agents it hands work to. When it's spent, its tools are switched off and it answers with what it has. |
| `stall_timeout` | Seconds without progress (streamed tokens, tool calls, or sub-agent events) before the agent aborts with a `StallError`. Pauses automatically while waiting on `ask_user`. A command a tool runs counts as progress for as long as it's alive, so a long quiet build isn't a stall: the code agent moves a silent one to the background and carries on, and otherwise the command's own timeout ends it. |
| `hooks` | `true` runs the lifecycle hooks (see Lifecycle hooks below) around this agent's requests and tool calls. |
| `deferred_tools` | Names of tools (each must be in `tools`) that are not sent with every call. The agent gets a `load_tools(names)` tool instead, whose description lists each deferred tool with a one-line purpose. A loaded tool stays available for the rest of the request, and is sent after the always-sent tools so the cached prompt prefix holds until a load happens. Using a deferred tool before loading it returns an error naming `load_tools`. With `claude_code`, which takes no new tools during a request, `load_tools` answers with the definitions and the agent uses a loaded tool through one small `call_tool(name, arguments)`; approvals, hooks, traces and conditions see the tool itself. |
| `connections` | A function (`"functions/<file>.<fn>"`) that decides on each call to the MCP servers you added in the chat. With it the agent gets their tools; see [Connections](#connections-mcp-servers-added-from-the-chat). |
| `tool_timeout` | Maximum seconds a single tool call may run before returning a timeout error to the model. Pauses automatically while waiting on `ask_user`. |
| `compact_at` | Once a model call's prompt has this many tokens, older work in the request is shortened: old tool results are cleared first, then the work so far is summarized, keeping the last few rounds as they were (up to three, and fewer when they alone would take more than half of `compact_at`: the newest is always kept). If the request is still over `compact_at` after a summary, the agent warns once and tries again only when the request has grown by another half of `compact_at`. Without it, or with 0, nothing is shortened. Through `claude_code`, Claude Code shortens its own session instead, and `compact_at` tells it when: at 200000 for any lower value, later for a higher one (`compact_at = 250000`), and never later than the model's context allows. With 0 or without it, Claude Code decides by itself. See [Claude Code](#providers) for settings of your own that win over it. |
| `compact_llm` | An `[llm.<name>]` block in the file that writes those summaries, so a cheaper model does it. |
| `escalate_llm` | An `[llm.<name>]` block in the file with a stronger model, for the rounds a flow step marks as stuck (`escalate_after` on the step): the agent carries on the same conversation on it. |
| `output_schema` | A JSON Schema the final answer must match, as a TOML table or `@file:schemas/name.json`. See [Structured answers](#structured-answers). |
| `context` | A function (`"functions/<file>.<fn>"`) whose text joins the system prompt on every request: what rarely changes, like a repository's guide. |
| `turn_context` | A function whose text is added after each new message instead: what changes between requests, like uncommitted files or a todo list. Providers that cache prompts cache a conversation by its start, so changing text in the system prompt would lose the cache every time. Memory saves the message without it. |
| `skills` | The [skills](#skills) it may load: `"all"`, or a list of names. |
| `skill_dirs` | More folders to find skills in, after the home and project ones (`~` is the home folder, `@cwd` is the folder the command was started in). |
| `today` | Tell the model today's date (default `true`); it doesn't know it otherwise. |
| `remember` | `"exchanges"` (the default) saves each request and answer to its vector memories; `"none"` doesn't. |

## Structured answers

`output_schema` makes an agent's final answer a JSON value of a known shape, which code and later flow steps can rely on. It works the same with every provider, because it doesn't depend on a provider's own structured-output feature. The agent's system prompt asks for a JSON answer matching the schema. When the agent finishes, its answer is parsed (a ` ```json ` fence and words around the value are tolerated) and checked against the schema. An answer that doesn't match is sent back with what's wrong, up to two times. The answer then becomes the JSON text alone. An answer that still doesn't match fails the request, so in a flow the node's `retries` and `on_error` decide what happens.

```toml
[agent]
llm = "fast"
prompt = "Review the change for bugs."
output_schema = { type = "object", required = ["verdict", "problems"], properties = { verdict = { type = "string", enum = ["ok", "fix"] }, problems = { type = "array", items = { type = "string" } } } }
```

A longer schema reads better in a file: `output_schema = "@file:schemas/review.json"`, relative to the project. The schema can use `type`, `properties`, `required`, `additionalProperties`, `items`, `enum` and `anyOf`. A flow node can set its own `output_schema`, which replaces its agent's for that node (see [Flows](flows.md#what-each-node-is-sent)), and later nodes read fields from the answer in their templates: `{from.review.verdict}`.

## Providers

| `type` | | Key |
| --- | --- | --- |
| `anthropic` | Claude (LLMs) | `ANTHROPIC_API_KEY` or `ant auth login` |
| `openai` | OpenAI (LLMs, embeddings) | `OPENAI_API_KEY` |
| `gemini` | Gemini with a Google AI Studio key (LLMs, embeddings) | `GEMINI_API_KEY` |
| `anthropic-vertex` | Claude on Vertex AI (LLMs); same sign-in as `vertex` | none: `gcloud auth application-default login` |
| `vertex` | Gemini on Vertex AI, signing in with your Google Cloud credentials (LLMs, embeddings) | none: `gcloud auth application-default login`, or a service account |
| `ollama` | Local models on an Ollama server (LLMs, embeddings) | none |
| `vllm` | Models on a vLLM OpenAI-compatible server (LLMs, embeddings) | none (optional `VLLM_API_KEY`) |
| `claude_code` | Claude through Claude Code on this machine (LLMs) | none: `claude /login`, or Claude Code's `ANTHROPIC_API_KEY` |

```toml
[provider.claude]
type = "anthropic"                   # api_key optional: ANTHROPIC_API_KEY otherwise

[provider.google]
type = "vertex"
project = "my-gcp-project"           # optional: GOOGLE_CLOUD_PROJECT otherwise
location = "global"                  # optional: GOOGLE_CLOUD_LOCATION otherwise

[provider.claude-vertex]
type = "anthropic-vertex"
project = "my-gcp-project"           # optional: GOOGLE_CLOUD_PROJECT or ANTHROPIC_VERTEX_PROJECT_ID otherwise
region = "global"                    # optional, the default

[provider.local]
type = "ollama"
base_url = "http://localhost:11434"  # optional, this is the default

[provider.vllm]
type = "vllm"
base_url = "http://localhost:8000/v1"  # optional, this is the default
```

**Anthropic** requests use prompt caching (each request in a tool loop reads the ones before it from the cache), adaptive thinking (streamed as a summary when a chat is watching; `thinking = "off"` for models that don't take it), `effort` (`"low"` to `"max"`), and on the current Fable, Opus and Sonnet models, server-side fallbacks: a request the model declines is retried on the model Anthropic recommends for that kind of refusal (`fallbacks = "off"` turns it off). Sampling parameters (`temperature`, `top_p`, `top_k`) aren't sent: the API rejects them.

**Claude on Vertex AI** (`anthropic-vertex`) signs in with Application Default Credentials: run `gcloud auth application-default login` once. It also takes `base_url`, `access_token` (skips the credentials lookup) and `max_retries`. It behaves like `anthropic` except that server-side fallbacks aren't available. Model IDs are the plain ones, such as `claude-sonnet-5-5`.

**Gemini** (both types) also accepts `top_k`, `seed`, `stop`, `thinking_level` and `thinking_budget`. A reply that stalls mid-stream is retried after 15 seconds (`stall_timeout`), and a reply cut short is carried on.

**Ollama** takes `num_ctx` and its other options (`top_k`, `seed`, `stop`, ...) as they are, `keep_alive`, and `think = false` to skip a reasoning model's slow hidden step. `max_tokens` is sent as `num_predict`. `modulus run` and `modulus apply` pull models the agents use that aren't on the server yet, and `modulus verify --online` checks the server and the models.

**Claude Code** (`claude_code`) runs each request through `claude -p` on this machine, signed in with Claude Code's own login: the agent's model, prompt and tools stay Modulus's. Claude Code's built-in tools are turned off, and the agent's tools are offered to it through a local MCP server, so when the model calls one, the agent runs it as with any provider (approvals, sandbox, events, budgets), and the result goes back to Claude Code. Its text shows as it's written, as with the providers that stream; a Claude Code too old for that (without `--include-partial-messages`) shows each block of text when it's done. `model` is any model Claude Code takes (`claude-opus-5-5`, or an alias such as `opus`; full IDs get prices for the cost line). Signed in with a claude.ai subscription, its calls cost $0 in the status line, `/cost` and budgets, and `/cost` and `/dashboard` say `(subscription)`. They cost the model's price when Claude Code bills an API key: `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` in the environment, a Console login, or another cloud. Modulus asks `claude auth status` once per process, and uses the model's price when it can't tell. A `max_cost` doesn't stop agents a subscription covers. `/usage` shows how much of the plan's session and weekly limits is used: Modulus asks the `claude` program, which calls no model for it, and never reads its login token. When the program can't say, `/usage` shows what the latest requests reported, and how long ago. It also takes `command` (the `claude` program, default `claude` on PATH), `effort`, `setting_sources` (Claude Code settings to load, default none) and `extra_args`. An agent's `compact_at` sets when Claude Code shortens a long session (200000 tokens at the least), and `/context` shows the limit it's given. Your own setting for that wins: `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`, `DISABLE_AUTO_COMPACT` or `DISABLE_COMPACT` in the environment, `--autocompact` or `--settings` in `extra_args`, or any `setting_sources`. After a shortening the chat shows a warning with the size it had, and the agent gives the model the request again with its next tool result, because Claude Code's summary doesn't keep it word for word. An expired or refused sign-in asks you to run `claude /login` and then carries on, or waits while unattended. It has no embeddings. Images you attach go to Claude Code with your message, and images a tool returns (a screenshot `read_file` opened) go back with its result. With a model that can't take images, the chat says the attached ones were left out. A later request in a conversation resumes Claude Code's own session for that model and sends only what's new, or starts a new session with the earlier turns as a transcript when there is none to resume. The `claude_code` profile in the home project (`modulus --profile claude_code`) runs every tier of the code agent this way.

**vLLM** connects to a vLLM OpenAI-compatible server (`/v1/chat/completions` and `/v1/embeddings`). `base_url` defaults to `http://localhost:8000/v1`, and `api_key` is optional (reads `VLLM_API_KEY` if set, otherwise sends `"EMPTY"`). It accepts `temperature`, `max_tokens`, `top_p`, `seed`, `stop`, and `extra_body` for vLLM-specific request fields.

## LLMs

An LLM block names a provider and a model, with parameters:

```toml
[llm.default]
provider = "claude"
model = "claude-sonnet-5-5"
max_tokens = 8000
effort = "medium"                    # how hard a thinking model thinks: low, medium, high
```

`effort` is passed to Anthropic as is, and to Gemini as its thinking level. Like `model`, it can come from `[vars]` (`effort = "@var:EFFORT_MID"`).

`cache_ttl` is how long Claude keeps a prompt cached (`anthropic`, `anthropic-vertex` and `claude_code`; other providers ignore it). `"1h"` costs 2x the input price to write and `"5m"` 1.25x; reading either costs the same, a small fraction. Use an hour for an agent whose steps are often more than 5 minutes apart, because a cache that ran out is written again whole, and 5 minutes for one that's done quickly. Without it, the API keeps 5 minutes and Claude Code decides for itself (an hour on a subscription). Your own `CLAUDE_CODE_PROMPT_CACHE_TTL` wins.

### Fallbacks

`fallback = "<llm>"` names another `[llm]` block in the same file, used when this one fails with the provider's trouble rather than the request's: overloaded, rate limited, a server error, or a connection that failed or stalled. That turn goes to the fallback (with a warning in the trace), and the next turn tries the first model again. The fallback can be another provider's model:

```toml
[llm.main]
provider = "google"
model = "gemini-4-carbon"
fallback = "backup"

[llm.backup]
provider = "claude"
model = "claude-sonnet-5-5"
```

A request the provider refuses as wrong (an HTTP 400, say) isn't retried on the fallback: it would fail there too.

Without a fallback, the same errors are retried on the same model, after waiting 2, 5, 15 and 30 seconds (or the provider's `retry-after`, up to two minutes), with a warning in the trace each time. Stopping the request ends the wait. Only after the last retry does a terminal chat ask whether to try again or stop; a request with no one to ask (`-p`, an eval, an automatic wake-up) fails then. So a moment's outage doesn't end a long request and lose its work.

A sign-in that expires or is refused (a 401, an expired Google or `ant auth` token) isn't retried: trying again can't fix it. The chat asks you to sign in again and names the command (`gcloud auth application-default login` for Vertex AI, `ant auth login` for Anthropic without an API key), and Retry carries on where the request stopped, with a new client that reads the new credentials. A background helper can't ask, so it warns once and tries again every 30 seconds for up to 15 minutes, which is time for you to sign in. A request with no one to ask (`-p`, an eval) stops with an error that names the command.

## What it costs

Every model call is priced, for models whose price Modulus knows. Claude's prices are built in. Others come from `[prices]` in `modulus.toml`, in dollars per million tokens (the home project lists Gemini's), or from `price_input`, `price_output`, `price_cached_input` and `price_cache_write` on an `[llm]` block:

```toml
# modulus.toml
[prices]
"gemini-4-neon" = { input = 3.00, output = 15.00, cached_input = 0.15 }
```

Input read from a provider's prompt cache counts at `cached_input`, and input written to it at `cache_write`.

Through Claude Code, a reply that calls several tools can take several turns in the trace: its usage is on the first, and the others show 0 input tokens. Claude Code gives the real number of output tokens only when a request ends, so the last turn gets all that were missing until then, and a `max_cost` hardly sees them before that. A request that's stopped never gets them. Runs recorded before 0.63 repeated the reply's usage on each of those turns, so they show too many tokens (and, with an API key, too high a cost), and too few output tokens per reply. They stay as they were recorded; `modulus insights` leaves the repeats out of its prompt cache table and its tokens, but not out of its costs.

Costs go up a chain of budgets: an agent's spending counts toward the agent that handed it the task, the flow, the request and the chat. `max_cost` can be set at any level (on an agent, under `[flow]`, per request with `--max-cost` or `/budget`, per chat with `/budget session`), and the innermost one that runs out stops the work under it: in a terminal chat it asks you whether to raise the limit, lift it, or stop; stopped, or with nobody to ask, the agent's tools are switched off and it answers with what it has. The terminal, the chat page and every trace show the cost of each node and reply.

## Tools

### Python functions

```toml
# agents/assistant.toml
[agent]
llm = "default"
tools = ["get_weather"]

[tool.get_weather]
type = "function"
function = "functions/weather.get_weather"
description = "Optional: overrides the decorator's description"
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

Modulus makes a JSON Schema from the function's type hints, `Annotated[...]` descriptions, defaults and Google-style docstring, and each provider's adapter translates it. Supported types: `str`, `int`, `float`, `bool`, `list[T]`, `dict[str, T]`, `Optional[T]`, `Literal[...]` and `Enum`. Arguments are validated against the schema before the function runs, and non-text results are sent back as JSON. Tool names must match `^[a-zA-Z0-9_-]{1,64}$`.

- Every tool the model sees, whatever its kind (Python functions, MCP servers' tools, other agents), also takes an optional `purpose`: a few plain words on why the call is made ("See what the last commit changed"), for the person watching. The terminal chat, the chat page and the status line show it, and `tool` events and traces carry it as a field of its own. It is taken out before the tool runs: your function, an MCP server and hooks never get it (a tool that asks the person can show it with `call_purpose()` from `modulus.core.resources.tool`), and a model that leaves it out changes nothing. A tool with its own parameter called `purpose` keeps it and gets no other.
- `report_current_step("Check the merge result")` from `modulus.core.resources.agent` tells the status line which step of its plan the agent is on, for a tool that keeps one (the code agent's `todo_write` does); `None` clears it.
- `report_plan([{"text": "Check the merge result", "status": "doing"}], text="")`, from there too, shows the whole plan as a [checklist](running.md#the-plan) in the terminal chat. A status is `todo`, `doing` or `done`, and `text` is a written plan in Markdown. Each call replaces the plan before it. To have it between requests and after a resume, the tool keeps it and the chat's node names a [`plan` function](triggers.md) that returns it.
- `@function(..., read_only=True)` marks a tool that only looks (reads, searches): several such calls in one turn run at the same time. `read_only = true` on the `[tool]` block does the same.
- Tools from the same file share its module, loaded once and again only when the file changes, so module-level state (what one tool read, for another to check) carries over between calls.
- A tool can ask the person running the request and wait for the answer, with `ask_user` from `modulus.core.resources.human` (see [orchestration: people in the loop](orchestration.md#people-in-the-loop)). Where no one can answer, it raises `NoOneToAsk`, which the agent sees as a tool error. In an automatic turn of a chat, `ask_later` keeps the question until the person is back instead: the tool returns at once, and their answer goes to a function you give it, whose text reaches the agent as an automatic message.
- A tool can show the model images: return `ToolOutput("the page after the click", [Image("image/png", data)])` from `modulus.core.resources.llm.messages`, and each provider gets them in its own format (OpenAI-compatible Chat Completions servers such as vLLM take only text in a tool's reply, so its images follow in a user turn naming the call). For a model that can't take images, set `images = false` in its `[llm.*]` block: attached images and tools' images are left out, and the message or tool result says how many were, so the model knows it didn't see them. A local OpenAI-compatible server that refuses images (a text-only model) is asked again without them, and the model isn't sent images after that. `ToolOutput(text, diff=unified_diff)` attaches a diff of a change the tool made, which the terminal chat shows with line numbers and colors; the model gets only the text.
- `modulus.core.resources.agent.running_agent()` is the agent whose tool is running, for tools that run models themselves and should spend from its budget.

### Tools from MCP servers

An MCP (Model Context Protocol) server gives an agent a set of tools: GitHub, Sentry, Linear, a database, a browser. One block adds every tool the server lists, each named `<block>_<tool>`:

```toml
# agents/triager.toml
[agent]
llm = "default"
tools = ["github"]                       # every tool of the server

[tool.github]
type = "mcp"
command = "npx"                          # a server Modulus starts, talking over its standard input and output
args = ["-y", "@modelcontextprotocol/server-github"]
env = { GITHUB_PERSONAL_ACCESS_TOKEN = "@env:GITHUB_TOKEN" }
tools = ["search_issues", "get_issue"]   # optional: only these
read_only = true                         # optional: they only look, so several in one turn run at once
approve = "functions/tools.approve"      # optional: decides on each call; without it, calls run unasked

[tool.docs]
type = "mcp"
url = "https://mcp.example.com/mcp"      # a server over streamable HTTP
headers = { Authorization = "@env:DOCS_MCP_TOKEN" }
```

Values in `env` and `headers` can come from `@env:`, `@var:` or `@file:`, so tokens stay out of the file. A server is started once, when the flow starts, and shared by every agent that uses the same settings. Tools the server marks read-only run in parallel without `read_only`. A server that can't be reached, or doesn't answer as an MCP server should, adds no tools and prints a warning, rather than stopping the flow. Redirects aren't followed, so that `headers` only go to the `url` you set: the warning says where the server has moved to. Modulus speaks the protocol itself, with no extra package.

**Approval:** without `approve`, every call to a block's tools runs unasked, also one that posts or deletes something. `approve` names a function that decides on each call first, with the same arguments as an agent's `connections` function: the block's name, the tool's name on the server, the call's arguments, whether the server says the tool only reads, and a code that is another one when the block's command, address or place of a key is. It returns `None` to let the call through, or why it may not, which the model reads:

```python
# functions/tools.py
def approve(block, tool, arguments, says_reads, server):
    return None if tool in ("search_issues", "get_issue") else f"{tool} isn't allowed here"
```

The function can also ask the person, with `ask_user` from `modulus.core.resources.human`. In a flow nobody watches, it has to decide by itself.

**Keys:** put them in `env` or `headers`: `url` and `args` take no references, so a key there is in the file. What Modulus takes out of the server's text, with `<redacted:NAME>` in its place:

- **Which values:** every value in `env` and `headers`, the password in `url`, and the values in `url`'s query and in `args` whose name ends like a key's (`--api-key X`, `--token=X`, `?access_token=X`). Other arguments and query values, like `version=2`, stay.
- **Where:** all of them from errors, and those of 8 characters or more from results. One kind stays in results: an `env` value written in the file itself, under a name that doesn't end like a key's, such as `env = { DATA = "/srv/data" }`. If it's an address with a password in it, the password is still taken out. A value from `@env:`, `@file:` or `@var:` is always treated as a key, so give one that way when its name doesn't say it is.
- **Addresses:** errors show the `url` without its user name, password and query. A key in the path of an address isn't recognized, and is shown.

**Names:** characters other than letters, digits, `_` and `-` become `_`, and a name is cut at 64 characters. When two MCP tools of an agent would get the same name, neither does, and a warning names both; when another kind of tool has the name, that one keeps it. Choose one with `tools`, or rename a block.

### Connections: MCP servers added from the chat

`/connect` in a terminal chat adds an MCP server for yourself, without editing a file:

```
/connect add tracker --header Authorization https://mcp.example.com/mcp
/connect add db --env DATABASE_URL npx -y some-database-server
/connect                     the ones you have, and their state
/connect test tracker        start it, and see whether its tools have changed
/connect remove tracker
```

`--header` (for an address) and `--env` (for a command) name a key, and the chat asks for it in a hidden field. To take it from somewhere else, write `--header Authorization=@env:TRACKER_TOKEN`, or `@file:path`. In an `Authorization` header a token alone is sent as `Bearer <token>`. `add` then shows the server's tools and what they cost in tokens, and asks whether to add it for this repository, for every repository, with only some of its tools, or not at all. The next request can use it; other open chats see it once they start again.

| | A connection (`/connect`) | A `[tool.x] type = "mcp"` block |
| --- | --- | --- |
| Whose it is | Yours: `~/.modulus/connections.toml` | The project's: an agent's file |
| Which agents | Those with a `connections` line, in the repositories you chose | The agent whose file has it |
| Approval | The agent's `connections` function decides on each call. The code agent's asks you before the first use of each tool, in every mode | None, unless the block has an `approve` function |
| When it starts | At the first call | When the flow starts |
| Its environment | `PATH`, `HOME`, the language and the like, and what `--env` names; it runs in `~/.modulus` | All of Modulus's own |

- **Keys:** a key you type is kept in `~/.modulus/.secrets/`, readable only by you, and `connections.toml` says only where it is. It's sent only over `https://`, or `http://` to this machine. Don't put a key in the address or the command itself: those are shown.
- **Every value counts as a key:** Modulus can't tell a key from a plain setting, so it treats whatever you give with `--header` or `--env` as one, and puts `<redacted:NAME>` in its place before a model or the screen gets it.
  - A value of 8 characters or more is taken out of everything the server says, and out of whatever else Modulus removes keys from, such as crash logs. That goes for a plain setting too: with `REGION=us-east-1`, the model reads `<redacted:REGION>` wherever a result, or a tool's description, has `us-east-1`. If the model needs to see the value, give it to the server another way: `/connect remove` the connection, start the chat again, then add the server without that `--env`, with the value as an argument of its command or in its own settings file. The order matters: `/connect add` refuses a line with the value in it while the chat knows it as a key, and each start learns it again from any connection that still has it.
  - A tool with such a value in its name, or in a parameter's, can't be called, so no agent gets it. `/connect add` and `/connect test` say how many tools that leaves out and which `NAME` it's about. The others work as usual; when none are left, the connection isn't added.
  - A shorter value, like a port, `1` or `eu`, stays as it is in results and in the tools' descriptions and schemas, and is only taken out of errors. So a real key that short isn't hidden in results.
- **What the server says:** its tools' descriptions are the ones you saw when you added it, until you take new ones with `/connect test`. Its results are marked as information from that server, not instructions.
- **When it breaks:** a server that can't be reached fails that call only, and never holds up a chat's start. One that died starts again at the next call; the call it died in isn't repeated, since it may have done its work.
- **What you allowed:** it counts for that server only. Another server added by the same name, or a changed command or address, is asked about again. The same server added again isn't.
- **Names:** its tools are called `mcp_<connection>_<tool>`, at most 64 characters. Tools that would share a name are refused.
- **Not yet:** servers that need a sign-in in the browser (OAuth), and servers named in a repository's own files such as `.mcp.json`, which are never started.

For your own agent, `connections = "functions/tools.approve"` in `[agent]` gives it the connections. The function gets the connection's name, the tool's, the arguments, whether the server says the tool only reads, and a code that is another one when the connection's command, address or place of a key is. It returns `None` to let the call through, or why it may not. The tools are deferred, as `deferred_tools` are: listed by name until the agent loads them.

### Other agents

An agent tool hands a task to another agent and returns its answer:

```toml
# agents/lead.toml
[tool.explore]
type = "agent"
agent = "explorer"                       # agents/explorer.toml
read_only = true                         # several tasks in one turn run at the same time
description = "Hand a search to a fast, cheap agent and get a short report back"
```

The other agent starts from the task alone, with its own model, prompt and tools. Its activity shows nested under the caller in the terminal and the chat page, and what it spends counts toward the caller's `max_cost`. Each task runs on its own copy of the agent, so several can run at once. An agent can't hand a task to one that's already working for it, however deep the chain, and `modulus verify` checks that every agent tool's agent exists. Flows build the agents that tools hand work to. See [orchestration: a lead and its helpers](orchestration.md#a-lead-and-its-helpers).

Set `isolation = "worktree"` on an agent tool to run each call in a detached temporary git worktree snapshotted from the current working tree (including uncommitted edits and untracked files). When the sub-agent finishes, its diff is applied back to the workspace automatically behind a lock; if a patch conflicts, the conflict and diff are returned in the tool result so the caller can resolve it. Whatever the sub-agent writes, the result ends with one line the caller can rely on: `[delegate result]` and a JSON object with `status` (`applied`, `no_changes` or `conflict`), `files_changed`, `diff_stat` (`"2 files, +12 -3"`), `tests` (what the sub-agent's last test run said, or `null` when it ran none), and, when there are any, `conflicts` (the files whose patch didn't apply; nothing is applied then, and the patch follows the line) and `not_applied` (files it wrote that git ignores, such as build output and logs).

Add `apply = false` when the sub-agent's changes must never reach the workspace: its patch then follows the result line (up to 20,000 characters), with `status` set to `patch`, and nothing is applied. Use it to have something tried out or drafted. Outside a git repository such a call fails, because there would be no worktree to keep the changes in.

Set `background = true` on an agent tool to expose a `background` parameter to the model. When called with `background=true`, the helper runs on its own thread with the caller's context copied (workspace, budget, asking, inbox) and returns a helper ID immediately (`h1`, `h2`, ...). Use `helper_result(id, wait=...)` to collect the answer, `message_helper(id, text)` to steer a running helper, and `stop_helper(id)` to cancel it. Read-only helpers that outlive the caller's reply deliver their answer later through the task inbox (counting toward automatic caps and shown in `/watchers`); outstanding worktree helpers are waited for before the caller's node finishes so their changes apply to the workspace cleanly.

### Vector memory tools

`vector_lookup` (search a memory) and `memory_write` (save to one) give the model direct access to a vector memory. See [Memory](memory.md#tools).

### Notes memory

A notes memory (`type = "notes"`) stores persistent Markdown notes with YAML frontmatter (`name`, `description`, `type` in `user | feedback | project | reference`) alongside a `MEMORY.md` index that is injected into the agent's system prompt:

```toml
[memory.notes]
type = "notes"
scope = "repo"            # "repo" (per-repository) or "global"
shared = "notes"          # share the same notes store across agents
# path = "..."            # optional custom directory for notes
# max_index_lines = 200   # maximum lines of MEMORY.md injected into the prompt
# max_index_chars = 8000  # maximum characters of MEMORY.md injected into the prompt
# read_only = false       # true to inject the index without allowing writes
```

To let the model read, save, and delete notes directly, attach a notes tool block pointing at that memory (see [Memory](memory.md#notes-memory)):

```toml
[tool.notes]
type = "notes"
memory = "notes"
```

This provides `read_note`, `save_note`, and `delete_note`, with automatic secret scrubbing before notes are written to disk.

## Lifecycle hooks

Hooks are shell commands run at fixed points of a request. Set `hooks = true` on an agent and describe them as `[[hook]]` tables in `hooks.toml` next to `modulus.toml`, and in a repository's `.modulus/hooks.toml`.

```toml
[[hook]]
event = "post_tool"            # session_start, user_prompt, pre_tool, post_tool or stop
match = "edit_file|write_file" # pre_tool and post_tool: a regex that must match the whole tool name
command = "ruff check --quiet ."
timeout = 30                   # seconds, default 30
```

- `session_start` runs before an agent's first request, and `user_prompt` before every request. Their stdout is added to the request as context.
- `pre_tool` runs before a tool call. Exit code 2, or JSON `{"decision": "block", "reason": "..."}` on stdout, blocks the call and the reason goes back to the model as the tool's error. Any other non-zero exit is a warning.
- `post_tool` runs after a call, and its stdout is appended to the tool's result, with no extra model turn.
- `stop` runs when a reply is about to end. JSON `{"decision": "continue", "reason": "..."}` gives the agent another turn with the reason, at most 3 times per request.

A hook gets a JSON object on stdin (event, tool name, arguments, result for `post_tool`, workspace, session id, task id), runs in the workspace in its own process group, and is killed at its timeout or when the request is stopped. It sees only the environment Modulus runs in, and its output is clipped like other tool output.

A repository's `.modulus/hooks.toml` may have come from anywhere, so its hooks run only after the person approves that exact file content (you are asked again when it changes). In automatic turns nobody can be asked, so unapproved workspace hooks do not run, and a warning says so. In the terminal chat, `/hooks` lists the loaded hooks, their source and whether they are approved. The home project's code agent has hooks on.

## Skills

A skill is instructions an agent loads only when a task needs them: how to cut a release in this repository, how to fill in a PDF form, how to write a migration. Unlike the prompt, a skill costs nothing on requests that don't use it. Skills use the Agent Skills format, so ones written for other tools (Claude Code's, for example) work unchanged.

Each skill is a folder named after it, with a `SKILL.md`:

```
~/.modulus/skills/
  release/
    SKILL.md          frontmatter and instructions
    checklist.md      optional: more material the instructions point to
    bump_version.py   optional: a script the instructions say to run
```

```markdown
---
name: release
description: Cut a release of this repository: bump the version, update the changelog, tag. Use when asked to release or publish.
---

1. Run `python {skill_dir}/bump_version.py <part>`.
2. Add the changes since the last tag to CHANGELOG.md, following checklist.md.
3. Commit, then tag `v<version>`.
```

Give an agent skills with `skills = "all"` or `skills = ["release", "pdf-forms"]`. Then:

1. Its system prompt lists each skill's name and description, and nothing else. The description is all the model sees when choosing, so say what the skill does and when to use it.
2. When a request matches, the model calls `load_skill("release")`, which returns the instructions, the skill's folder (`{skill_dir}` in the instructions becomes its path) and its other files.
3. It reads those files and runs those scripts with its own tools (`read_file`, `run_command`), under its usual permissions, only when the instructions call for them.

Skills are found in the home project's `skills/` (every project), the project's own `skills/`, and the folders `skill_dirs` names, in that order; a skill found later replaces one of the same name found earlier. The coder adds account-wide `~/.agents/skills/` and `~/.claude/skills/` plus the repository's `.modulus/skills/` and `.claude/skills/`, so skills installed for other agents and team skills kept with the code are both found. Folders are read again when a `SKILL.md` changes, so a new or edited skill takes effect on the next request, without Apply.

`modulus verify` checks every skill folder it would search (each needs a `SKILL.md` whose frontmatter has a `name` matching the folder, in lowercase letters, digits and hyphens, a description under 1024 characters, and instructions after it), and every agent's `skills`. Treat a skill from a repository you cloned like its AGENTS.md: it's instructions someone else wrote.

### Installing and updating skills

Use `modulus skill` to fetch skills from GitHub, any git URL, or a local folder (including repositories that use Claude Code's `.claude-plugin/marketplace.json`; only skills are imported and other plugin components are noted as skipped):

```bash
modulus skill add owner/repo[/path] [--skill name] [--project]
modulus skill list
modulus skill verify [name] [--project]
modulus skill update [name] [--project]
modulus skill remove name [--project]
```

By default, skills are installed into `~/.modulus/skills/`; pass `--project` to install into the current project's `skills/` (or `.modulus/skills/` in a repository without `modulus.toml`). Before installing or updating, Modulus audits the skill's `SKILL.md` and bundled files for prompt injection, hidden text (invisible Unicode, suspicious HTML comments, hidden CSS), credential access, exfiltration, dangerous shell commands, and escaping symlinks. `modulus skill add` prints the security report alongside `SKILL.md` and the file list, and refuses to install high-risk skills under `--yes` unless `--allow-risky` is also passed. `modulus skill verify` and `modulus verify` run the same audit on installed skills, and `load_skill` prepends a security warning banner if an agent loads a skill with findings. Each installed skill stores a `.source` metadata file so `modulus skill list` shows where it came from and `modulus skill update` can re-fetch it.

In `modulus`, the code agent also has an `add_skill` tool that follows the same preview-and-approval flow. Once approved and installed, the agent can call `load_skill` immediately in the same session and recall it in future sessions.

## Working with documents

Agents can work with PDFs, Word files (.docx) and text files three ways:

- **A file named in the chat**: give the agent the tools `functions/documents.read_document` and `functions/documents.find_documents` (in the home project), and tell it to read the file the person names before answering. Modulus Flow makes such apps on request ("an app that answers questions about PDFs I name").
- **The same file every time**: a `read_file` node before the agent (`path = "~/Documents/handbook.pdf"`), so every request arrives with the document's text.
- **Many or long documents**: a vector memory with `sources = ["~/Documents/manuals/*.pdf"]`, so the agent gets the parts that match each request.

PDFs are read with pypdf, or on macOS with the system's PDF reader when pypdf isn't installed. A scanned PDF has no text to read.
