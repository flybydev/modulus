# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Decoupled UI view state for the interactive terminal chat.

Keeps transient presentation state (active view, selected task, /btw overlay,
watch-loop flag) separate from execution and data (background workers, parallel
task records, session history) so view switching never mutates task data.
"""

from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass
class TerminalViewState:
    """Transient UI view state owned by TerminalChat (guarded by _input_lock)."""

    in_watch: bool = False
    viewing_parallel: Optional[int] = None
    selected_parallel: Optional[int] = None
    selected_queued: Optional[int] = None
    btw_panel: Optional[Dict[str, Any]] = None

    def open_btw(self, bid: int, question: str) -> Dict[str, Any]:
        self.btw_panel = {
            "id": bid,
            "question": question,
            "status": "running",
            "answer": "",
            "elapsed": 0.0,
        }
        return self.btw_panel

    def update_btw(self, bid: int, **fields: Any) -> bool:
        if self.btw_panel is not None and self.btw_panel.get("id") == bid:
            self.btw_panel.update(fields)
            return True
        return False

    def dismiss_btw(self) -> bool:
        if self.btw_panel is not None:
            self.btw_panel = None
            return True
        return False

    def open_parallel(self, pid: Optional[int]) -> None:
        self.viewing_parallel = pid

    def close_parallel(self) -> bool:
        if self.viewing_parallel is not None:
            self.viewing_parallel = None
            return True
        return False

    def exit_watch(self) -> None:
        """Reset transient live-watch state when exiting a Live loop."""
        self.in_watch = False
        self.viewing_parallel = None

    def btw_snapshot(self) -> Optional[Dict[str, Any]]:
        return dict(self.btw_panel) if self.btw_panel is not None else None
