# Modulus Flow

`modulus flow` chats with Modulus Flow, an application that designs, builds and optimizes Modulus applications to run reliably and cheaply. Describe what you want, and it plans, writes the agents, flows and any Python tools into your home project, and checks its work:

1. It notes the problems the project already has, then writes the application. `create_agent` and `create_flow` write whole files from a few arguments (`create_flow` adds a terminal chat, a chat page or an HTTP endpoint, or none for a flow other flows run), so the model never types boilerplate; agents get a model tier (`cheap`, `mid`, `strong`, or `local` for Ollama), helpers they can hand work to, and a budget. `models` lists the models your providers offer now, so it can check a name before writing it.
2. Each file is checked as it's written. Python tools are loaded the way a running agent would load them, so a missing import is caught at once. `try_tool` runs a tool on example arguments, and `try_flow` runs a flow on an example message with real models (at most $0.50 a run).
3. The project is checked like `modulus verify`, and every tool must have been tried since its last change.
4. A reviewer reads the application against your request, tries it, and approves it or sends Flow back, up to three rounds.

Follow-ups build on what it made ("now give it a chat page too"), and everything it writes is ordinary files, to edit in `modulus config` like any other. Flow's prompt covers choosing tiers, splitting work between agents, routing reliably and checking work without a model, and it can build a coding agent on the coder's design, beside the coder.
