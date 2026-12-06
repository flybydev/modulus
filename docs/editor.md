# The editor

`modulus config [deployment]` opens a deployment in your browser as node graphs, served locally at `http://localhost:4815` (`--port` to change it, `--no-open` to skip opening a browser). It only edits files: run what you build with `modulus run`, and press **Apply** to update the running deployment with your changes.

The sidebar lists the deployment, the flows it runs and their agents; the rest of the project is folded under **Everything else**, and files you create stay listed. `modulus config --all` lists every file. Each opens as its own graph:

- **Agent**: the agent and its providers, LLMs, embedding models, memories and tools, wired by reference. The side panel previews its prompt; click it to edit it in a full-size editor (or **Write prompt** when it has none). Saving (`⌘S`) writes the prompt file, creating `prompts/<agent>.prompt` for an agent that had none. A function tool shows the Python file its `function` names, with an **Open file** link that opens it in a code editor (Tab indents, `⌘S` saves); a file that doesn't exist yet starts with a stub of the function. Function steps in flows have the same link.
- **Flow**: steps. Double-click the canvas to place an agent from the library. Drag from a step's `next` port, or one of its route ports, to the step it passes its answer to, and from its **on error** port to the step that handles its failure. Loops are drawn dashed, with each route's label on its wire. Click a wire to give it a condition. Select nothing to see the flow's settings.
- **Deployment**: flows from the library, plus `api`, `web`, `terminal`, `text`, `console` and `file` nodes.

Double-click a step (or a deployment's flow node), or press `↵`, to open the agent or flow behind it; the breadcrumbs lead back. Each file you've opened keeps its unsaved changes and undo history while you work on another, and the sidebar marks the ones with unsaved changes. Renaming an agent updates the flows that use it, and renaming a flow updates the deployments that run it.

Saving writes only what changed: comments, blank lines and key order in the rest of the file stay as they are. Press `T` to see the exact TOML the graph will write, with changed lines highlighted. The issues badge runs the same checks as `modulus verify`. Edits made to the files in another editor are picked up automatically. Node positions are stored in `.modulus.layout.json`.

Pasted nodes get new names where needed, and their wires to each other follow the copies. A wire to a node that wasn't copied is kept if the file you paste into has a node by that name; otherwise it's dropped, and a route that loses its step ends the flow instead.

## The Test pane

**Test**, in the top bar when an agent or a flow is open, opens a pane to try it on a message. It saves your changes, then the running `modulus run` builds that agent or flow from the files and runs it, and the pane shows each step, tool call and warning as it happens, then the answer, the time and the cost. There's no Apply or restart in between, so editing a prompt and trying it again takes seconds.

It needs a deployment of the project running, any one: it has the providers' keys and the Ollama servers ready. The editor passes the test on with the run's secret token, so only someone who can read `.modulus/run/` can start one. A test may spend $1. **Stop** (or closing the pane) stops it.

## Shortcuts

| Shortcut | Action |
| --- | --- |
| `⌘S` | Save |
| `⌘↵` | Apply: save everything and update the running deployment |
| `⌘K` | Open a file, add a node, jump to one, or run a command |
| Double-click / `A` | Add a node (in a flow: place an agent) |
| `↵` / double-click a node | Open the agent or flow behind a step or flow node |
| `Backspace` | Delete the selected nodes or wire |
| `⌘Z` / `⇧⌘Z` | Undo / redo |
| `⌘C` / `⌘X` / `⌘V` | Copy, cut and paste the selected nodes, into the same file or another of the same kind |
| `⌘D` | Duplicate |
| `F` | Fit to screen (or to the selection) |
| `T` | Toggle the TOML preview |
| Drag the canvas | Box select (Shift adds to the selection) |
| Space-drag, middle-drag, scroll | Pan |
| `⌘↵` in the Test pane's message | Run the test; `Esc` closes the pane |

The editor listens on `127.0.0.1` by default, reachable only from your machine. `--host 0.0.0.0` makes it reachable from the network by IP address (anyone who can reach it can edit the project), and `--allow-host <name>` accepts a hostname too.
