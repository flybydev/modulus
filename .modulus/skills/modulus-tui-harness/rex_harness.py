# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Small TUI test harness helpers for in-process Rich snapshots and Rex panes."""

from __future__ import annotations

import difflib
import io
import re
import subprocess
import time
from typing import Any, List, Optional

from rich.console import Console


def render_plain(renderable: Any, width: int = 80, *, color: bool = False) -> str:
    """Render a Rich renderable into a deterministic string at a fixed width."""
    buf = io.StringIO()
    console = Console(
        file=buf,
        width=width,
        force_terminal=color,
        no_color=not color,
        color_system="truecolor" if color else None,
        legacy_windows=False,
    )
    console.print(renderable)
    return buf.getvalue()


def diff_frames(before: str, after: str) -> str:
    """Return a unified diff between two captured terminal frames."""
    lines = difflib.unified_diff(
        before.splitlines(),
        after.splitlines(),
        fromfile="before",
        tofile="after",
        lineterm="",
    )
    return "\n".join(lines)


class RexPane:
    """Thin wrapper around the `rex` CLI for end-to-end TUI checks in a Rex pane."""

    def __init__(self, block_id: str) -> None:
        self.block_id = block_id

    @classmethod
    def launch(
        cls,
        command: str,
        *,
        direction: str = "right",
        label: Optional[str] = None,
        keep_open: bool = True,
    ) -> "RexPane":
        args: List[str] = ["rex", "split", "--direction", direction]
        if label:
            args += ["--label", label]
        if keep_open:
            args.append("--keep-open")
        if command:
            args += ["--", command]
        res = subprocess.run(args, capture_output=True, text=True, check=True)
        return cls(res.stdout.strip() or (label or ""))

    def send(self, text: str, *, enter: bool = True) -> None:
        args = ["rex", "send", self.block_id, text]
        if not enter:
            args.append("--no-enter")
        subprocess.run(args, capture_output=True, text=True, check=True)

    def send_key(self, key: str) -> None:
        subprocess.run(["rex", "send-key", self.block_id, key], capture_output=True, text=True, check=True)

    def capture(self) -> str:
        res = subprocess.run(["rex", "capture", self.block_id], capture_output=True, text=True, check=True)
        return res.stdout

    def wait_for_text(self, pattern: str, *, timeout: float = 15.0, interval: float = 0.2) -> str:
        """Poll `capture()` until `pattern` (regex) appears or raise TimeoutError."""
        deadline = time.monotonic() + timeout
        last = ""
        compiled = re.compile(pattern)
        while time.monotonic() < deadline:
            last = self.capture()
            if compiled.search(last):
                return last
            time.sleep(interval)
        raise TimeoutError(f"Timed out waiting for {pattern!r} in Rex pane {self.block_id!r}.\nLast frame:\n{last}")

    def close(self) -> None:
        subprocess.run(["rex", "close", self.block_id], capture_output=True, text=True, check=False)
