# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The code agent's tools, and the functions its flows call. `functions/code.py` lists the names that agents and flows use.

What an agent does is in `editing/`, `shell/`, `approvals/` (what may be done without asking) and `coordination/` (other
sessions and helpers). The steps a flow takes around it are in `routing.py`, `checks/` and `git/`. `state.py` holds what they
share about the request being worked on.
"""
