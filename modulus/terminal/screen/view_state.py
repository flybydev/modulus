# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Decoupled UI view state for the interactive terminal chat.

Keeps transient presentation state (active view, selected task, /btw overlay,
watch-loop flag) separate from execution and data (background workers, task
records, session history) so view switching never mutates task data.
"""

from dataclasses import dataclass
from typing import Any


@dataclass
class TerminalViewState:
    """Transient UI view state owned by TerminalChat (guarded by _input_lock)."""

    in_watch: bool = False
    selected_task: int | None = None
    selected_queued: int | None = None
    # The open box: a /btw question's, or the plan's (`kind` "plan"), which is drawn from the shown task's plan
    btw_panel: dict[str, Any] | None = None

    def open_btw(self, bid: int, question: str) -> dict[str, Any]:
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

    def scroll_btw(self, delta: float, total: int, window: int) -> bool:
        """Move the box's first visible line by delta, within the answer; True if it moved."""
        if self.btw_panel is None:
            return False
        old = int(self.btw_panel.get("scroll", 0))
        new = max(0, min(old + delta, max(total - window, 0)))
        self.btw_panel["scroll"] = new
        return new != old

    def dismiss_btw(self) -> bool:
        if self.btw_panel is not None:
            self.btw_panel = None
            return True
        return False

    def btw_snapshot(self) -> dict[str, Any] | None:
        return dict(self.btw_panel) if self.btw_panel is not None else None
