# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Keyboard input reader and fullscreen Rich Live event loop for /dashboard."""
from __future__ import annotations

import os
import select
import sys
from typing import Any, Dict, Optional

from rich.live import Live

from modulus.core.resources.runtime.dashboard.inspector import (
    DashboardChatProtocol,
    apply_dashboard_action,
)
from modulus.core.resources.runtime.dashboard.view import DashboardState


def _read_key(fd: int, timeout: float = 0.15) -> Optional[str]:
    ready, _, _ = select.select([fd], [], [], timeout)
    if not ready:
        return None
    raw = os.read(fd, 1)
    if not raw:
        return "\x04"  # EOF
    ch = raw.decode("utf-8", errors="replace")
    if ch == "\x1b":
        # Read full CSI or SS3 escape sequence if immediately available
        r2, _, _ = select.select([fd], [], [], 0.03)
        if not r2:
            return ch
        b2 = os.read(fd, 1)
        if not b2:
            return ch
        c2 = b2.decode("utf-8", errors="replace")
        if c2 == "[":
            seq = [ch, c2]
            for _ in range(16):
                rn, _, _ = select.select([fd], [], [], 0.02)
                if not rn:
                    break
                bn = os.read(fd, 1)
                if not bn:
                    break
                cn = bn.decode("utf-8", errors="replace")
                seq.append(cn)
                if "@" <= cn <= "~":
                    break
            return "".join(seq)
        if c2 == "O":
            r3, _, _ = select.select([fd], [], [], 0.02)
            if r3:
                b3 = os.read(fd, 1)
                if b3:
                    return ch + c2 + b3.decode("utf-8", errors="replace")
        return ch + c2
    return ch


def run_dashboard(chat: DashboardChatProtocol | Any) -> Optional[Dict[str, Any]]:
    """Take over the TUI with the fullscreen dashboard until the user exits or opens an item."""
    state = DashboardState(chat)
    console = chat.console

    if not sys.stdin.isatty():
        console.print(state.render(width=console.width, height=console.height))
        return None

    if os.environ.get("MODULUS_TUI_LEGACY") != "1":
        use_textual = getattr(chat, "_textual_app", None) is not None
        if not use_textual:
            try:
                import termios as _termios
                use_textual = len(_termios.tcgetattr(sys.stdin.fileno())) >= 4
            except Exception:
                use_textual = False
        if use_textual:
            from modulus.core.resources.runtime.dashboard.textual_screen import run_textual_dashboard
            return run_textual_dashboard(chat)

    import signal
    import termios
    import threading
    import tty

    from modulus.core.resources.runtime.terminal import _handle_live_resize

    # Pause any outer Rich Live (e.g. when /dashboard is invoked mid-turn from _watch)
    live_stack = list(getattr(console, "_live_stack", ()))
    outer_live = live_stack[-1] if live_stack else None
    if outer_live is not None:
        outer_live.stop()

    in_watch = bool(getattr(chat, "_in_watch", False))
    if in_watch:
        sys.stdout.write("\x1b[?2004l")
        sys.stdout.flush()

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    resized = threading.Event()
    prev_winch = None
    if hasattr(signal, "SIGWINCH") and threading.current_thread() is threading.main_thread():
        def _on_winch(_signum, _frame):
            resized.set()
        try:
            prev_winch = signal.signal(signal.SIGWINCH, _on_winch)
        except ValueError:
            prev_winch = None

    action: Optional[Dict[str, Any]] = None
    try:
        tty.setcbreak(fd)
        with Live(
            state.render(width=console.width, height=console.height),
            console=console,
            screen=True,
            refresh_per_second=6,
            transient=True,
        ) as live:
            last_size = (console.width, console.height)
            while True:
                cur_size = (console.width, console.height)
                if resized.is_set() or cur_size != last_size:
                    resized.clear()
                    last_size = cur_size
                    _handle_live_resize(live, console, screen=True)
                    live.update(state.render(width=console.width, height=console.height), refresh=True)
                key = _read_key(fd, timeout=0.15)
                if key is not None:
                    action = state.handle_key(key)
                    if action is not None:
                        break
                live.update(state.render(width=console.width, height=console.height))
    finally:
        if prev_winch is not None and hasattr(signal, "SIGWINCH"):
            try:
                signal.signal(signal.SIGWINCH, prev_winch)
            except ValueError:
                pass
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        if in_watch:
            sys.stdout.write("\x1b[?2004h")
            sys.stdout.flush()
        if outer_live is not None:
            outer_live.start()

    result = apply_dashboard_action(chat, action)
    if result == "parallel_view":
        chat._watch_parallel_view()
    return action
