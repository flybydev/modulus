# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The parts of the screen whose text the mouse can select, the transcript and the input area, and copying it."""
from __future__ import annotations

import io
import os
from typing import Any

from rich.console import Console
from rich.segment import Segment
from rich.style import Style
from textual import events
from textual.app import App
from textual.selection import Selection
from textual.strip import Strip
from textual.widgets import RichLog, Static

# Selected text: reversed, so it stays readable whatever its colors (a theme's selection color can match the text's)
SELECTED = Style(reverse=True)


def _highlight(line: Strip, span: tuple[int, int] | None) -> Strip:
    """`line` with the cells in `span` (start, end; end -1 for the rest of the line) shown as selected."""
    if span is None:
        return line
    start, end = span
    if end == -1:
        end = line.cell_length
    if start >= end:
        return line
    before = line.crop(0, start) if start > 0 else Strip([], 0)
    chosen = line.crop(start, end)
    selected = Strip(Segment.apply_style(chosen._segments, post_style=SELECTED), chosen.cell_length)
    after = line.crop(end) if end < line.cell_length else Strip([], 0)
    return Strip.join([before, selected, after])


def _with_selection(widget: Any, line: Strip, y: int) -> Strip:
    """A widget's line with its selection painted and every cell's offset, so the mouse can select it."""
    selection = widget.text_selection
    if selection is not None:
        line = _highlight(line, selection.get_span(y))
    return line.apply_offsets(0, y)


def put_on_clipboard(app: Any, text: str) -> None:
    """
    Put text on the clipboard. The terminal is asked (OSC 52, which reaches the person's machine over SSH too), and
    on this machine the system's own tool does it as well, since many terminals ignore OSC 52.
    """
    import shutil
    import subprocess

    App.copy_to_clipboard(app, text)
    if os.environ.get("SSH_CONNECTION"):
        return
    for command in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
        if shutil.which(command[0]):
            try:
                subprocess.run(command, input=text.encode("utf-8"), timeout=2, check=False)
            except (OSError, subprocess.SubprocessError):
                continue
            return


class SelectableStatic(Static):
    """The input area: what it shows can be selected with the mouse and copied, like the transcript."""

    def update(self, content: Any = "", *, layout: bool = True) -> None:
        self._shown = content
        super().update(content, layout=layout)

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        shown = getattr(self, "_shown", None)
        if shown is None:
            return None
        console = Console(width=max(self.size.width, 1), record=True, file=io.StringIO(), color_system=None)
        console.print(shown)
        text = "\n".join(line.rstrip() for line in console.export_text().splitlines())
        return selection.extract(text), "\n"

    def selection_updated(self, selection: Selection | None) -> None:
        self.refresh()

    def render_line(self, y: int) -> Strip:
        # Rich content carries no positions, so a drag can't be mapped onto it: give each cell its offset (as the
        # transcript does), and paint the selected part
        return _with_selection(self, super().render_line(y), y)


class SelectableRichLog(RichLog):
    """RichLog with Textual text selection and highlight support."""

    # Whether the view follows new output. Only scrolling changes it, so a burst
    # of writes (whose layout hasn't caught up yet) can't make us lose the bottom.
    follow_tail = True

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        self.follow_tail = self.max_scroll_y - new_value <= 1

    def on_resize(self, _event: events.Resize) -> None:
        # Lower or narrower, the same position is further from the last line
        if self.follow_tail:
            self.scroll_end(animate=False)

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        text = "\n".join(line.text for line in self.lines)
        return selection.extract(text), "\n"

    def selection_updated(self, selection: Selection | None) -> None:
        self._line_cache.clear()
        self.refresh()

    def _render_line(self, y: int, scroll_x: int, width: int) -> Strip:
        if y >= len(self.lines):
            return Strip.blank(width, self.rich_style)

        selection = self.text_selection
        key = (y + self._start_line, scroll_x, width, self._widest_line_width)
        if selection is None and key in self._line_cache:
            return self._line_cache[key]

        line = self.lines[y]
        if selection is not None:
            line = _highlight(line, selection.get_span(y))

        line = line.crop_extend(scroll_x, scroll_x + width, self.rich_style)
        line = line.apply_offsets(scroll_x, y)

        if selection is None:
            self._line_cache[key] = line
        return line
