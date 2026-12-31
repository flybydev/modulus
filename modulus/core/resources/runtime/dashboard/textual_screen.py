# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Textual fullscreen Screen and standalone App for /dashboard."""
from __future__ import annotations

import sys
from typing import Any

from textual import events
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.screen import Screen
from textual.widgets import Static

from modulus.core.resources.runtime.dashboard.inspector import (
    DashboardChatProtocol,
    apply_dashboard_action,
)
from modulus.core.resources.runtime.dashboard.view import DashboardState

_TEXTUAL_KEY_TO_SEQ: dict[str, str] = {
    "escape": "\x1b",
    "up": "\x1b[A",
    "down": "\x1b[B",
    "right": "\x1b[C",
    "left": "\x1b[D",
    "enter": "\r",
    "ctrl+c": "\x03",
    "ctrl+d": "\x04",
}


def _translate_dashboard_key(event: events.Key) -> str | None:
    seq = _TEXTUAL_KEY_TO_SEQ.get(event.key)
    if seq is not None:
        return seq
    if event.character and event.is_printable:
        return event.character
    return None


class DashboardScreen(Screen[dict[str, Any] | None]):
    """Fullscreen Textual screen rendering DashboardState identically to the Rich view."""

    CSS = """
    DashboardScreen {
        background: transparent;
        color: ansi_default;
        padding: 0;
        margin: 0;
    }
    #dashboard-scroll {
        width: 1fr;
        height: 1fr;
        background: transparent;
        padding: 0;
        margin: 0;
        overflow-x: hidden;
        scrollbar-size-vertical: 1;
        scrollbar-size-horizontal: 0;
        scrollbar-background: transparent;
    }
    #dashboard-body {
        width: 1fr;
        height: auto;
        background: transparent;
        padding: 0;
        margin: 0;
    }
    """

    def __init__(self, chat: DashboardChatProtocol | Any) -> None:
        super().__init__()
        self.chat = chat
        self.state = DashboardState(chat)

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="dashboard-scroll"):
            yield Static("", id="dashboard-body")

    def on_mount(self) -> None:
        self._refresh_view()
        self.set_interval(0.2, self._refresh_view)

    def on_resize(self, _event: events.Resize) -> None:
        self._refresh_view()

    def _refresh_view(self) -> None:
        body = self.query_one("#dashboard-body", Static)
        w = max(40, self.size.width)
        h = max(12, self.size.height)
        body.update(self.state.render(width=w, height=h))

    def on_key(self, event: events.Key) -> None:
        key = _translate_dashboard_key(event)
        if key is None:
            return
        event.stop()
        action = self.state.handle_key(key)
        if action is not None:
            self.dismiss(action)
        else:
            self._refresh_view()


class DashboardApp(App[dict[str, Any] | None]):
    """Standalone Textual app used when /dashboard is invoked outside ModulusTerminalApp."""

    CSS = """
    Screen {
        background: transparent;
        color: ansi_default;
    }
    """

    def __init__(self, chat: DashboardChatProtocol | Any) -> None:
        super().__init__(ansi_color=True)
        self.chat = chat
        self.action_result: dict[str, Any] | None = None

    def on_mount(self) -> None:
        self.push_screen(DashboardScreen(self.chat), callback=self._on_done)

    def action_help_quit(self) -> None:
        """Exit standalone dashboard cleanly on Ctrl+C without Textual toast popups."""
        self.exit(None)

    def _on_done(self, action: dict[str, Any] | None) -> None:
        self.action_result = action
        self.exit(action)


def run_dashboard(chat: DashboardChatProtocol | Any) -> dict[str, Any] | None:
    """Show /dashboard: a screen of the full-screen chat, or an app of its own without one. Piped, it's printed once."""
    if not sys.stdin.isatty():
        chat.console.print(DashboardState(chat).render(width=chat.console.width, height=chat.console.height))
        return None
    textual_app = getattr(chat, "_textual_app", None)
    if textual_app is not None and textual_app.is_running:
        textual_app.open_dashboard()
        return None
    app = DashboardApp(chat)
    action = app.run()
    apply_dashboard_action(chat, action)
    return action
