# Packs

Packs are versioned bundles of node types, agents, flows, functions, prompts and skills that can be
written outside the Modulus repository, shared through a registry, and installed into a project with
`modulus install`. One pack often holds several node types that work together: the `discord` pack
has a trigger that takes slash commands and a reply that posts answers in the run's thread.

## Bundled packs

Three packs come with Modulus and need no install. They connect a flow to people:

| Pack | Node types |
| --- | --- |
| `terminal` | `terminal.chat` (trigger: a chat in the terminal), `terminal.reply` (its answer), `terminal.print` (prints what reaches it) |
| `web` | `web.chat` (trigger: a chat page in the browser), `web.reply` (its answer) |
| `api` | `api.request` (trigger: a JSON endpoint), `api.response` (the response) |

See [Triggers and replies](triggers.md) for their settings and how to use them.

## Installing and removing packs

Configure a registry by setting `MODULUS_REGISTRY` in the environment, or by adding a
`[pack_settings]` table to `modulus.toml`:

```toml
[pack_settings]
registry = "/path/to/registry"
```

Then install a pack into your project:

```bash
modulus install greet          # newest compatible version
modulus install greet@0.1.0    # exact version
modulus install                # restore every pack pinned in modulus.lock
modulus pack setup greet       # run packs/greet/setup.py (if the pack has one)
modulus remove greet           # delete packs/greet/, its [packs] entry and its lock entry
```

When you install a pack, Modulus:

1. Resolves the newest version matching the request (or the exact version).
2. Refuses the pack if its `modulus` version range excludes the running Modulus version.
3. Copies the pack into `packs/<name>/` (staged in a temporary folder first so a failed install
   leaves nothing behind).
4. Installs any Python packages listed in `[dependencies].python` into the running interpreter.
5. Records the version range under `[packs]` in `modulus.toml` (keeping your comments and
   formatting) and pins the exact version, source and SHA-256 content hash in `modulus.lock`.

Commit `packs/<name>/`, `modulus.toml` and `modulus.lock` with your project. `modulus verify`
checks that every pack in `[packs]` is installed, that its files match the hash in `modulus.lock`,
and that its `modulus` range includes the running version of Modulus.

Running `modulus install` with no pack name restores every pack pinned in `modulus.lock`, refusing
any pack whose registry copy does not match the locked hash.

## Using an installed pack

- **Node types:** a pack's node types are named `<pack>.<type>` in a flow's `[node.<name>]` blocks
  (`type = "greet.hello"`). Built-in and project node types keep their bare names.
- **Agents and flows:** a pack's `agents/<name>.toml` and `flows/<name>.toml` load as `<pack>.<name>`.
  Run a pack flow as a node of a project flow (`flow = "greet.welcome"`); like any flow, it can run
  as a node only if it has no triggers. Inside the pack's own files, bare names (`agent = "greeter"`,
  `flow = "other"`) refer to the pack's own agents and flows, and relative paths (`functions/...`,
  `@file:prompts/...`, `context`, `turn_context`, `skill_dirs`) resolve inside `packs/<pack>/`
  (paths that escape the pack folder are rejected by `modulus verify`).
- **Defaults (`[vars]`):** `pack.toml` may define a `[vars]` table of defaults. When resolving
  `@var:NAME` in a pack's files, the project's `modulus.toml` `[vars]` (and active profile) win,
  then the pack's `[vars]`, then the environment.
- **Functions:** reference pack functions by path as usual (`packs/<name>/functions/<file>.<fn>`).

## Writing a pack

A pack is a folder with a `pack.toml` manifest and any combination of `agents/`, `flows/`,
`nodes/<type>/`, `functions/`, `prompts/`, `skills/`, `setup.py`, and `README.md`:

```
greet/
  pack.toml
  README.md
  setup.py          # optional: defines setup(project, log), run by `modulus pack setup <name>`
  agents/
    greeter.toml
  flows/
    welcome.toml
  nodes/
    hello/
      node.toml
      node.py
  functions/
    tools.py
  prompts/
    greeter.md
```

Each node type in `nodes/<type>/` has a `node.toml` with a `kind`:

- `"step"` (the default): runs on what reaches it, with `run(input, config, ctx)` in `node.py`. See
  [Flows: your own node types](flows.md#your-own-node-types).
- `"trigger"`: where work comes into a flow. It serves HTTP routes (`routes(config, ctx)`) on its
  node's `port`, takes over the terminal (`run(config, ctx)`), or is asked at intervals what is new
  (`poll(config, ctx)`, see [Polling](triggers.md#polling)). It starts runs, and holds the
  conversation with whoever started one (optional `ask`, `progress`, `failed`, `notify`).
- `"reply"`: where an answer goes out, with `send(reply_to, message, config, ctx)`.

Any of them may define `check(config)` in `node.py`, which returns the problems with a node's
settings for `modulus verify`, and `check_flow(config, flow, project)`, which returns problems with
the flow the node is in: an agent it reaches that has more than it should, for example. `config` has
its defaults and references filled in, `project.flow_agents([flow.name])` names the agents, also
those of flows run as nodes and those used as tools, and `project.agents[name]` holds an agent's
blocks. When `check_flow` raises an exception, that's a problem of the flow too.

[Triggers and replies](triggers.md#writing-a-trigger-or-reply-node-type) describes how to write the
last two. A pack that offers a way to reach a flow usually ships both: a trigger that sets a
`reply_to` (a Discord thread, an email address) on each run it starts, and a reply that answers
there. `modulus apply` picks up changes to an installed pack's node files without a restart.

`pack.toml` describes the pack:

```toml
[pack]
name = "greet"
version = "0.2.0"
description = "Greeting node types, agents and flows"
modulus = ">=0.23"

[dependencies]
python = []

[vars]
GREET_MODEL = "claude-sonnet-4-6"

[env]
GREET_TOKEN = "API token for the greeting service"

[permissions]
network = ["api.example.com"]
```

- `[pack]` requires `name` and `version` (SemVer), and accepts `description` and `modulus` (a
  SemVer range such as `">=0.23"` or `"^0.4"`). Packs whose node types use the kinds `source` or
  `sink`, or whose flows have `[step.*]` blocks, were made for Modulus 0.22 or earlier: reinstall a
  newer version.
- `[dependencies].python` is a list of pip requirement strings.
- `[vars]` provides default values for `@var:NAME` references in the pack's agents and flows; a
  project overrides any of them in its own `modulus.toml` `[vars]` (or active profile).
- `[env]` and `[permissions]` are optional; unknown keys are kept and ignored.

## Registry index format

A registry folder contains an `index.toml` file with `[[pack]]` entries, where `source` is a folder
relative to `index.toml`:

```toml
[[pack]]
name = "greet"
version = "0.1.0"
source = "greet-0.1.0"

[[pack]]
name = "greet"
version = "0.2.0"
source = "greet-0.2.0"
```
