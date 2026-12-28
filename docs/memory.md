# Memory

Agents can remember three kinds of things. Memories are defined in the agent's file; give the agent one or a list of them with `memory = "name"` or `memory = ["a", "b"]`.

## Conversation memory

Conversation memory keeps the recent turns of a session, so follow-ups like "now a bit more" or "go back to where you were" make sense:

```toml
[memory.session]
type = "conversation"
max_turns = 20            # the most turns of history the agent sees (default 20)
ttl_minutes = 60          # sessions idle this long are forgotten (default 60)
tool_result_chars = 300   # how much of each tool result a turn keeps for later requests (default 300)
max_history_chars = 24000 # optional: the most characters of history to replay (see below)
persist = true            # optional: keep each session in a file under .modulus/memory/conversations/
shared = "myapp"          # optional: every agent whose memory has this name sees one history of the session
```

A session is whatever `session_id` the request includes; requests without one have no history. The chat page sends one for each chat, the terminal chat has one per conversation (`/new` starts another), and `--continue` reuses the last one in your folder.

Each agent sees its own earlier turns, replayed as real messages, tool calls and a short version of their results included, so the model treats them as the conversation rather than background. With `shared`, agents that take turns answering the same person (a quick agent and a lead, say) all see one conversation. `max_turns`, `max_history_chars` and `tool_result_chars` can differ between them: each agent is sent the newest turns within its own limits, the conversation keeps as many turns as the largest `max_turns` among them, and `tool_result_chars` counts for the turns that agent adds. So an agent with a long job can see further back without making a quick agent's requests dearer. Keep the rest of the block the same in each, or they won't share. Every request resends the history it replays, so in a long chat each request would cost more than the last; `max_history_chars` caps it.

When the history no longer fits in `max_history_chars`, it's shortened to about half of that, and then only added to until it's full again, so a provider's prompt cache covers it in between (unless `max_turns` is what limits it: that one is exact, and moves on with every turn). What was said comes before what tools returned:

- **The last turn and the person's last two exchanges** stay, up to 8,000 characters of each message and answer (of the last turn, 3,000 when nobody wrote its message). With a small limit they're cut to fit it.
- **Older turns** keep up to 3,000 characters of each, and messages nobody wrote (a wake-up, a report) their first 300.
- **Tool calls** get the room that's left, newest first, each with its result or not at all.

What was cut or left out says so. An agent is never sent more than its limit, and without one it's sent every turn whole.

In a shared conversation, the message of a turn that another agent answered ends with `(answered by <agent>)`. A provider's own session (Claude Code) is only carried on by the agent it belongs to. A request that was stopped or failed is kept with what was said until then (and the error, without keys and tokens it names), and replaced when it's carried on.

Conversation memory lives in RAM and is lost when `modulus run` restarts, unless it has `persist = true`. `/undo` removes the last exchange from it.

## Vector memory

Vector memory stores notes and finds them by meaning, using an embedding model:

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

Before answering, the agent searches each of its vector memories for the request and adds the closest notes to its system prompt, framed as background rather than as part of the conversation. After answering, it saves the exchange (the request, its tool calls and its reply), so later conversations can recall it. It doesn't save exchanges where a tool failed, so an error like "the gimbal didn't respond" isn't recalled later as a fact. `remember = "none"` on an agent turns saving off.

| Option | Default | |
| --- | --- | --- |
| `persist` | `true` | Save to disk so notes survive restarts. `false` keeps them in RAM. |
| `path` | `.modulus/memory/<agent>/<name>` | Where to save, relative to the project. |
| `namespace` | | A subfolder of `path`, to keep separate stores side by side. |
| `sources` | | Files or globs to load at startup (text, Markdown, PDFs, Word files), split into chunks at headings and paragraphs. Unchanged files are skipped on the next start, and deleted files are removed. |
| `read_only` | `false` | Agents recall from it but don't save into it, e.g. a knowledge base loaded from `sources`. |
| `max_items` | `5000` | The oldest saved notes are dropped beyond this. Chunks from `sources` are kept. |

Similarity scores depend on the embedding model. With `nomic-embed-text`, related text scores above about 0.5 and unrelated text 0.3 to 0.5. To see the scores and tune `min_score`, search a memory while its flow runs: `GET /_modulus/memory/<agent>/<memory>?q=your+text` (`GET /_modulus/memory` lists them; `POST {"text": ...}` adds a note; `DELETE .../<id>` removes one). A store remembers which embedding model built it and refuses to load with another, because vectors from different models can't be compared.

## Notes memory

Notes memory stores persistent Markdown files with YAML frontmatter (`name`, `description`, `type` in `user | feedback | project | reference`) alongside a `MEMORY.md` index of one line per note. No embedding model is required:

```toml
[memory.notes]
type = "notes"
scope = "repo"            # "repo" (per-repository, default) or "global"
shared = "notes"          # optional: share one store across agents
# path = "..."            # optional custom directory (default: .modulus/memory/<agent>/<name> or .modulus/memory/shared/<shared>)
# max_index_lines = 200   # maximum lines of MEMORY.md injected into the prompt (default 200)
# max_index_chars = 8000  # maximum characters of MEMORY.md injected into the prompt (default 8000)
# read_only = false       # true to inject the index without allowing writes
```

Before each request, the capped `MEMORY.md` index is injected into the agent's system prompt so it costs little; full notes are read on demand. When `scope = "repo"`, notes are keyed by the repository's git common directory (or workspace path outside git), so flow worktrees and the origin checkout share one memory. Writes are atomic, serialized across concurrent tasks, and scrubbed for secrets before touching disk.

## Tools

Tool types give the model direct access to a memory, for when it should decide what to look up or keep:

```toml
[tool.search_notes]
type = "vector_lookup"     # search(query, k) on a vector memory
memory = "notes"

[tool.save_note]
type = "memory_write"      # save(text) on a vector memory
memory = "notes"

[tool.notes]
type = "notes"             # read_note, save_note, delete_note on a notes memory
memory = "notes"
```

## Seeing what was remembered

The chat page, `api.request` triggers with `trace = true`, and run history show what each agent recalled and saved. In the trace, each node has a `memory` list:

```json
[
  {"memory": "session", "direction": "recall", "detail": "2 earlier turns", "is_error": false},
  {"memory": "guide", "direction": "recall", "detail": "1 recalled (0.67)", "is_error": false},
  {"memory": "session", "direction": "save", "detail": "saved turn", "is_error": false},
  {"memory": "notes", "direction": "save", "detail": "saved exchange", "is_error": false}
]
```

[`examples/memory`](../examples/memory) uses all of these together: a field assistant with conversation memory, a read-only field guide loaded from `docs/`, and notes kept between conversations.
