# Nodes

Connectors that ship with Modulus. Each folder is a pack: node types, tools and setup for one
outside service, in the same format anyone can use to build their own and share it with
`modulus install`. A project uses one by installing it and naming its node types in a
flow (`type = "discord.interactions"`).

| Pack | What it provides |
| --- | --- |
| [`discord`](discord/) | Slash commands and buttons over HTTP interactions, with questions and progress in a thread per run (trigger), answers posted in the thread (reply), thread tools. |
| [`github`](github/) | Runs for pull requests that were opened, updated or whose checks failed (trigger, through gh), one comment on the pull request (reply), tools that read its failed checks and diff. |
| [`code`](../modulus/templates/packs/code/README.md) | Modulus's coding agent: `code.coding`, runnable as a node on any repository via `workspace`, and `code.code`, a terminal chat around it. Built from the home template when it's installed (`source = "modulus:code"` in index.toml), so it has no folder here. |

`cloudrun` and `cloudsql` act on a product an application looks after, not on the service Modulus
runs as, so they're separate from `gcp`.
