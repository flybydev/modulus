# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A field for a key in the full-screen chat. What's typed stays in this screen until it's returned: a question card won't
do, since its answers are chat data that attached viewers and the session's events get too.
"""
import threading
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.screen import ModalScreen
from textual.widgets import Static


class HiddenField(ModalScreen[str | None]):
    CSS = """
    HiddenField { align: left bottom; background: transparent; }
    HiddenField > Static { width: 1fr; height: auto; padding: 1 2; border: round ansi_yellow; background: ansi_default; }
    """

    def __init__(self, question: str) -> None:
        super().__init__()
        self._question = question
        self._typed = ""

    def compose(self) -> ComposeResult:
        yield Static(self._shown(), id="hidden-field")

    def _shown(self) -> Text:
        typed = f"{'•' * min(len(self._typed), 40)} {len(self._typed)} characters" if self._typed else ""
        return Text.assemble((self._question, "bold"), f"\n\n> {typed}\n\n",
                             ("It isn't shown or logged. Enter saves, Ctrl+U clears, Esc cancels", "dim"))

    def _type(self, text: str) -> None:
        self._typed = text
        self.query_one("#hidden-field", Static).update(self._shown())

    def on_key(self, event: events.Key) -> None:
        # Every key ends here: the app below would put it in the chat's own prompt
        event.stop()
        event.prevent_default()
        if event.key in ("escape", "ctrl+c", "ctrl+d"):
            self.dismiss(None)
        elif event.key == "enter":
            self.dismiss(self._typed.strip() or None)
        elif event.key == "ctrl+u":
            self._type("")
        elif event.key == "backspace":
            self._type(self._typed[:-1])
        elif event.character and event.is_printable:
            self._type(self._typed + event.character)

    def on_paste(self, event: events.Paste) -> None:
        event.stop()
        event.prevent_default()
        # A key copied from a page often brings a line break along
        self._type(self._typed + "".join((event.text or "").split("\n")).replace("\r", ""))


def ask_hidden(app: Any, question: str) -> str | None:
    """What the person types in a hidden field, or None when they cancel. Called from a command's thread."""
    done = threading.Event()
    answer: list[str | None] = []

    def closed(typed: str | None) -> None:
        answer.append(typed)
        done.set()

    app.call_from_thread(app.push_screen, HiddenField(question), closed)
    while not done.wait(0.2):
        if not app.is_running:
            return None
    return answer[0]
