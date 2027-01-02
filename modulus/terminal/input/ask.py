# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os
import sys
from typing import Any

from rich.text import Text

from modulus.core.resources.human import FROM_SESSION, PERSON, UNKNOWN, Answer, pick, question_kind
from modulus.core.sessions.bus import agent_session
from modulus.terminal.host import ChatHost
from modulus.terminal.screen.activity import Activity


def _typed_by() -> str:
    """Who types the answers here, for the log only: an agent can run this chat in a terminal too."""
    if session := agent_session():
        return f"{FROM_SESSION}{session}"
    return PERSON if sys.stdin is not None and sys.stdin.isatty() else UNKNOWN


class AskMixin(ChatHost):
    def _answer(self, asked: dict[str, Any], live, activity: Activity, event) -> None:
        """Ask the person a question a tool asked (human.ask_user), with the status line paused."""
        if live is not None:
            live.stop()
        choices = asked["choices"]
        # Waiting for the person: an approval when it's yes or no, else a question
        approval = question_kind(choices) == "approval"
        first = next((line.strip() for line in str(asked["question"]).splitlines() if line.strip()), "A question")
        command = next((line.strip() for line in str(asked["question"]).splitlines() if line.strip().startswith("$ ")), "")
        self.reports.status("blocked", f"{first} {command}".strip(), kind="permission" if approval else "question",
                            force=True)
        self.console.print(Text.assemble(("⏺ ", "yellow"), ("Question", "bold yellow")))
        for line in str(asked["question"]).strip().splitlines():
            self.console.print(Text("  " + line))
        try:
            if not self.interactive:
                if choices:
                    listed = "  ".join(f"{n}. {c}" for n, c in enumerate(choices, 1))
                    self.console.print(Text(f"  {listed}   (or type what to do instead)", style="dim"))
                line = sys.stdin.readline()
                if not line:
                    raise EOFError
                answer = pick(line.rstrip("\n"), choices) or "(no answer)"
            elif choices and self.console.is_terminal:
                picked = self._choose(choices)
                if picked is None:
                    # Explicitly chose "Other": read without main chat history and don't prefix-match choices
                    answer = input("  › ").strip() or "(no answer)"
                else:
                    answer = picked
            else:
                if choices:
                    listed = "  ".join(f"{n}. {c}" for n, c in enumerate(choices, 1))
                    self.console.print(Text(f"  {listed}   (or type what to do instead)", style="dim"))
                answer = pick(input("  › "), choices) or "(no answer)"
        except (KeyboardInterrupt, EOFError):
            # Ctrl+C here stops the request, as it does anywhere else while it runs
            event.cancel.set()
            activity.stopping = True
            answer = "(the person stopped the request instead of answering)"
        self.console.print(Text.assemble(("  ⎿  ", "dim"), (answer, "bold")))
        asked["answer"] = Answer(answer, _typed_by())
        asked["done"].set()
        self.reports.status("working", "Working", force=True)
        if live is not None:
            live.start()

    def _choose(self, choices: list[str], read_key=None, write=None, allow_other: bool = True) -> str | None:
        """
        Interactive arrow-key menu for `choices`, optionally with a final numbered option to type a custom answer.
        Returns the chosen string, or None when the user picks "Other (type what to do instead)".
        Raises KeyboardInterrupt on Esc / Ctrl+C / Ctrl+D.
        """
        items = list(choices) + (["Other (type what to do instead)"] if allow_other else [])
        if read_key is not None:
            return self._choose_loop(choices, items, read_key, write or (lambda _s: None))

        try:
            import select
            import termios
            import tty
        except ImportError:
            listed = "  ".join(f"{n}. {c}" for n, c in enumerate(choices, 1))
            self.console.print(Text(f"  {listed}   (or type what to do instead)", style="dim"))
            return pick(input("  › "), choices) or "(no answer)"

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)

        def _read_tty_key() -> str:
            ch = os.read(fd, 1)
            if not ch or ch == b"\x04":
                return "c-d"
            if ch == b"\x03":
                return "c-c"
            if ch in (b"\r", b"\n"):
                return "enter"
            if ch == b"\t":
                return "tab"
            if ch == b"\x1b":
                if not select.select([fd], [], [], 0.05)[0]:
                    return "escape"
                b1 = os.read(fd, 1)
                if b1 == b"[":
                    b2 = os.read(fd, 1) if select.select([fd], [], [], 0.05)[0] else b""
                    if b2 == b"A":
                        return "up"
                    if b2 == b"B":
                        return "down"
                    if b2 == b"Z":
                        return "s-tab"
                elif b1 == b"O":
                    b2 = os.read(fd, 1) if select.select([fd], [], [], 0.05)[0] else b""
                    if b2 == b"A":
                        return "up"
                    if b2 == b"B":
                        return "down"
                return ""
            return ch.decode("utf-8", errors="ignore")

        def _write(s: str) -> None:
            sys.stdout.write(s)
            sys.stdout.flush()

        tty.setraw(fd)
        try:
            return self._choose_loop(choices, items, _read_tty_key, _write)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)

    @staticmethod
    def _choose_loop(choices: list[str], items: list[str], read_key, write) -> str | None:
        index = 0
        total_lines = len(items) + 1
        max_num = min(len(items), 9)
        drawn = False

        def render() -> None:
            nonlocal drawn
            buf = [f"\r\x1b[{total_lines - 1}A"] if drawn else []
            for i, label in enumerate(items):
                num = f"{i + 1}. "
                if i == index:
                    buf.append(f"\x1b[2K\x1b[1;36m  ❯ {num}{label}\x1b[0m\r\n")
                else:
                    buf.append(f"\x1b[2K    {num}{label}\r\n")
            buf.append(f"\x1b[2K\x1b[2m  ↑/↓ choose · enter confirm · 1-{max_num} quick pick · esc cancel\x1b[0m")
            write("".join(buf))
            drawn = True

        def erase() -> None:
            if drawn:
                write(f"\r\x1b[{total_lines - 1}A\x1b[J")

        try:
            render()
            while True:
                key = read_key()
                if key in ("up", "k", "s-tab"):
                    index = (index - 1) % len(items)
                    render()
                elif key in ("down", "j", "tab"):
                    index = (index + 1) % len(items)
                    render()
                elif key == "enter":
                    return None if index == len(choices) else choices[index]
                elif key in ("c-c", "c-d", "escape"):
                    raise KeyboardInterrupt()
                elif len(key) == 1 and "1" <= key <= str(max_num):
                    idx = int(key) - 1
                    return None if idx == len(choices) else choices[idx]
        finally:
            erase()
