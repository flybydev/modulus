# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The console the full-screen chat gives its commands: what they print goes to the transcript, and as text to a program
that sent the command (`capture_output`).
"""
from __future__ import annotations

import contextvars
import io
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from rich.console import Console
from rich.text import Text

if TYPE_CHECKING:
    from modulus.terminal.screen.textual_app import ModulusTerminalApp

# What a command prints, kept as text too for a program that sent it (`modulus send`)
_captured: contextvars.ContextVar[list[io.StringIO] | None] = contextvars.ContextVar("modulus_captured", default=None)


@contextmanager
def capture_output() -> Iterator[io.StringIO]:
    """Also collect, as plain text, what the code inside prints to the chat's console."""
    buf = io.StringIO()
    held = [buf]
    token = _captured.set(held)
    try:
        yield buf
    finally:
        held.clear()    # a task the command started has a copy of this context: it stops collecting
        _captured.reset(token)


def output_is_captured() -> bool:
    """Whether the running command's output goes back to a program that sent it (capture_output)."""
    return bool(_captured.get())


class _TextualConsoleProxy:
    """Routes TerminalChat.console.print() into Textual's RichLog transcript."""

    def __init__(self, app: ModulusTerminalApp, base: Console) -> None:
        self._app = app
        self._base = base

    @property
    def width(self) -> int:
        try:
            w = self._app.size.width
            if w > 0:
                return w
        except Exception:
            pass
        return self._base.width

    @property
    def height(self) -> int:
        try:
            h = self._app.size.height
            if h > 0:
                return h
        except Exception:
            pass
        return self._base.height

    @property
    def is_terminal(self) -> bool:
        return True

    @property
    def file(self):
        return self._base.file

    def print(self, *objects: Any, sep: str = " ", end: str = "\n", style: str | None = None, **kwargs: Any) -> None:
        if not objects:
            renderable: Any = Text("")
        elif len(objects) == 1:
            obj = objects[0]
            if isinstance(obj, str):
                renderable = Text(obj, style=style or "")
            else:
                renderable = obj
        else:
            parts: list[Any] = []
            for i, obj in enumerate(objects):
                if i > 0 and sep:
                    parts.append(sep)
                parts.append(obj if isinstance(obj, (str, Text)) else str(obj))
            renderable = Text.assemble(*parts)
            if style:
                renderable.stylize(style)
        for captured in _captured.get() or []:
            Console(file=captured, force_terminal=False, color_system=None, width=200).print(renderable)
        self._app.write_transcript(renderable)

    def clear(self) -> None:
        self._app.clear_transcript()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)
