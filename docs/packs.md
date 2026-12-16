# Packs

Packs are versioned bundles of node types, functions, prompts and skills that can be written outside
the Modulus repository, shared through a registry, and installed into a project with
`modulus install`.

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

- **Node types:** a pack's node types are named `<pack>.<type>` in flow steps (`type = "greet.hello"`)
  and deployment `[node.<name>]` blocks (`type = "greet.inbox"`). Built-in and project node types
  keep their bare names.
- **Functions:** reference pack functions by path as usual (`packs/<name>/functions/<file>.<fn>`).

## Writing a pack

A pack is a folder with a `pack.toml` manifest and any combination of `nodes/<type>/`, `functions/`,
`prompts/`, `skills/`, and `README.md`:

```
greet/
  pack.toml
  README.md
  nodes/
    hello/
      node.toml
      node.py
  functions/
    tools.py
```

`pack.toml` describes the pack:

```toml
[pack]
name = "greet"
version = "0.2.0"
description = "Greeting node types and tools"
modulus = ">=0.22"

[dependencies]
python = []

[env]
GREET_TOKEN = "API token for the greeting service"

[permissions]
network = ["api.example.com"]
```

- `[pack]` requires `name` and `version` (SemVer), and accepts `description` and `modulus` (a
  SemVer range such as `">=0.22"` or `"^0.4"`).
- `[dependencies].python` is a list of pip requirement strings.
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
