# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from dataclasses import dataclass


@dataclass
class Running:
    """A step that's running, and what it's doing now."""
    flow: str
    step: str
    name: str
    is_agent: bool
    depth: int
    started: float
    # A flow's plumbing (a function, template or reply node), left out of the chat unless it fails
    hidden: bool = False
    # The flow this step runs, if it runs one
    subflow: str | None = None
    # An agent tool's call: its id, which tells it from another call of the same tool, and whether its caller
    # carries on meanwhile
    helper: str | None = None
    background: bool = False
    tool: str | None = None
    tool_args: str = ""
    tool_started: float | None = None
    # Why it made its latest tool call, in the model's words (kept while the model works out what's next)
    purpose: str = ""
    # The step of its own plan it's on, when a tool reports one (report_current_step)
    current_step: str = ""
    # When the model call under way began, or the last tool call ended
    model_started: float | None = None
    log: str | None = None
    thinking: str = ""
    think_started: float | None = None
    think_secs: float | None = None
    text: str = ""
    turn: int = 0
    max_turns: int = 0
    context_used: int = 0
    output_tokens: int = 0
    # Dollars its own model calls cost (agents it hands tasks to count under their own steps)
    cost: float = 0.0
