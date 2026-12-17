# code

Modulus's coding agent packaged as a first-party pack. Install it in any Modulus application to run the `code.code` flow as a subflow on a repository your application owns.

## Install

```bash
modulus install code
```

## Subflow with `workspace`

Point a subflow step at `code.code` and set `workspace` to the product repository's path (a literal path or `@var:NAME`). The subflow runs with that folder as its workspace: worktree isolation branches from that repository, and the code tools read, edit, and run tests in it.

```toml
# modulus.toml
[vars]
PRODUCT_DIR = "/path/to/product"
CODE_APPROVALS = "classifier"
```

```toml
# flows/ship.toml
[step.build]
flow = "code.code"
workspace = "@var:PRODUCT_DIR"
```

## `CODE_APPROVALS`

Set `CODE_APPROVALS` in your project's `[vars]` (or environment) to control how `run_command` handles commands outside the safe list:

- `"ask"` (default): ask the person running the session (or fail when no one can answer).
- `"classifier"`: use the triage classifier to allow or refuse commands on every run.
- `"allow"`: run commands without asking. `SANDBOX` still applies when set, and the secrets-file guard still asks.

Unattended applications should set `"classifier"` or `"allow"` so command approvals do not turn into questions for end users.
