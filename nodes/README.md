# Nodes

Connectors that ship with Modulus. Each folder is a pack: node types, tools and setup for one
outside service, in the same format anyone can use to build their own and share it with
`modulus install`. A project uses one by installing it and naming its node types in a
flow (`type = "discord.interactions"`).

| Pack | Status | What it provides |
| --- | --- | --- |
| [`discord`](discord/) | Built | Slash commands and buttons over HTTP interactions, with questions and progress in a thread per run (trigger), answers posted in the thread (reply), thread tools. |
| [`code`](code/) | Built | Modulus's coding agent: `code.coding`, runnable as a node on any repository via `workspace`, and `code.code`, a terminal chat around it. |
| `github` | Planned | Clone and push a run's branch, pull requests, check status, comments. |
| `gcp` | Planned | Running Modulus itself on GCP: a GCS state store, a Cloud Tasks continuation queue, and the `modulus deploy gcp` target. |
| `cloudrun` | Planned | Deploying an application's own Cloud Run service: revisions with no traffic, smoke tests, traffic moves, rollback. |
| `cloudsql` | Planned | An application's Cloud SQL database: backups, temporary clones for staging, migrations. |

`cloudrun` and `cloudsql` act on a product an application looks after, not on the service Modulus
runs as, so they're separate from `gcp`.
