# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The terminal chat: what `modulus run` shows for a deployment with a terminal node. Start with `chat.py`: `TerminalChat` is
put together there from the parts in the folders beside it.
"""

from modulus.terminal.chat import TerminalChat
from modulus.terminal.screen.activity import Activity
from modulus.terminal.screen.formatting import (
    ACCENT,
    ADDED,
    DIFF_LINES,
    DONE,
    HELP,
    LIVE_LINES,
    NEW_FILE_LINES,
    NODE,
    REMOVED,
    TOOL,
    append_log,
    clip,
    diff_lines,
    duration,
    short_args,
    shorten_home,
    tokens,
    without_route,
)
from modulus.terminal.screen.running import Running

__all__ = [
    "ACCENT",
    "ADDED",
    "Activity",
    "DIFF_LINES",
    "DONE",
    "HELP",
    "LIVE_LINES",
    "NEW_FILE_LINES",
    "NODE",
    "REMOVED",
    "Running",
    "TOOL",
    "TerminalChat",
    "append_log",
    "clip",
    "diff_lines",
    "duration",
    "short_args",
    "shorten_home",
    "tokens",
    "without_route",
]
