# code

Modulus's coding agent packaged as a first-party pack. Install it in any Modulus application to run the `code.coding` flow as a node on a repository your application owns.

## Install

```bash
modulus install code
```

## Subflow with `workspace`

Point a flow node at `code.coding` and set `workspace` to the product repository's path (a literal path or `@var:NAME`). The subflow runs with that folder as its workspace: worktree isolation branches from that repository, and the code tools read, edit, and run tests in it.

```toml
# modulus.toml
[vars]
PRODUCT_DIR = "/path/to/product"
CODE_APPROVALS = "allow"
```

```toml
# flows/ship.toml
[node.build]
flow = "code.coding"
workspace = "@var:PRODUCT_DIR"
```

## `CODE_APPROVALS`

Set `CODE_APPROVALS` in your project's `[vars]` (or environment) to control how `run_command` handles commands outside the safe list:

- `"auto"` (default; `"classifier"` is its old name): the triage agent's model allows what the request asked for and ordinary development work. It may tell the agent once to do something another way, but it doesn't refuse: the person running the session is asked about the rest (or it's declined when no one can answer).
- `"ask"`: ask the person running the session about each (or decline when no one can answer).
- `"allow"`: run ordinary commands without asking. One that writes outside the workspace, or may (`python3 -c ...`), goes as with `"auto"`: with no model and nobody to ask, it's declined, unless `permissions.toml` allows it. `SANDBOX` still applies when set, and secret files, dangerous commands and destructive ones still ask.

In a terminal chat with the code agent's own flow, `/permissions mode ask`, `auto` or `allow` changes it for the chat, Shift+Tab goes to the next mode, and the line under the prompt shows the current one. `/permissions suggest` lists allow rules for what you've always said yes to, and `/permissions allow <n>` saves one. `/permissions session` lists what you allowed for this session, and `/permissions forget <n>` or `all` drops it.

Applications whose end users can answer questions should set `"allow"`, so ordinary commands don't turn into questions for them.
