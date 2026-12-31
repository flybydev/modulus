# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The code agent's tools, and the functions its flows call. `functions/code.py` lists the names that agents and flows use.

What an agent does is in `editing/`, `shell/`, `approvals/` (what may be done without asking) and `coordination/` (other
sessions). The steps a flow takes around it are in `routing.py`, `checks/` and `git/`.

Beside the folders are:

- what several of them use: `state.py` (what they share about the request being worked on), `processes.py` (running a
  program), `conversation_files.py` (what's kept about a conversation across restarts) and `stopping.py` (whether to stop,
  and where progress is shown);
- what the agents are told of where they work: `environment.py`;
- the tools that belong to no folder: `session_tools.py`, `todos.py`, `background_helpers.py`, `adding_skills.py`,
  `models.py` and `web.py`.
"""
