# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The terminal chat: what `modulus run` shows for a deployment with a terminal node.
"""

import time

from modulus.core.resources.runtime.terminal.activity import Activity
from modulus.core.resources.runtime.terminal.chat import TerminalChat
from modulus.core.resources.runtime.terminal.formatting import (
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
    _format_live_line,
    _handle_live_resize,
    _match_slash_commands,
    _safe_profile_value,
    _segments_to_text,
    _workspace_files,
    append_log,
    clip,
    diff_lines,
    duration,
    short_args,
    shorten_home,
    tokens,
    without_route,
)
from modulus.core.resources.runtime.terminal.paste import (
    PASTE_MIN_CHARS,
    _PasteStore,
)
from modulus.core.resources.runtime.terminal.state import (
    Running,
    _flush_partial,
    _full_history,
    _parallel_outcome_parts,
)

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
    "PASTE_MIN_CHARS",
    "REMOVED",
    "Running",
    "TOOL",
    "TerminalChat",
    "_PasteStore",
    "_flush_partial",
    "_format_live_line",
    "_full_history",
    "_handle_live_resize",
    "_match_slash_commands",
    "_parallel_outcome_parts",
    "_safe_profile_value",
    "_segments_to_text",
    "_workspace_files",
    "append_log",
    "clip",
    "diff_lines",
    "duration",
    "short_args",
    "shorten_home",
    "time",
    "tokens",
    "without_route",
]
