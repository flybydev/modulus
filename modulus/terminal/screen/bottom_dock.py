# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The bottom of the screen, in the full-screen chat and in the viewer (`attach_app.py`): the panel of a question to the
person, or the input box of an idle chat. A question takes keys only once the person can have seen it: a key meant for
something else must never answer one that just appeared.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from rich.console import Group
from rich.panel import Panel
from rich.text import Text
from textual import events
from textual.app import App

from modulus.core.resources.human import AGENT_SAYS
from modulus.core.text import numbered
from modulus.terminal.screen import listening, plan
from modulus.terminal.screen.activity import background_bar
from modulus.terminal.screen.chrome import dock_rows, hint_line, input_chrome, rows_of
from modulus.terminal.screen.formatting import ACCENT, CODE_STYLE, inline_markdown
from modulus.terminal.sessions.reporting import workers_behind

# Seconds a question left by an automatic turn takes no keys after it came on screen, and after each key it ignored:
# someone who had started typing doesn't approve something with the next digit
KEPT_QUESTION_PAUSE = 0.6
# Seconds after the person asked for a question (/watchers ask, say) in which it counts as expected when it shows
EXPECTED_SECONDS = 2.0


class BottomDock(App[Any]):
    """What the chat and the viewer share. Which question to show, and what follows an answer, each says itself."""

    chat: Any
    # Where the /btw box was last drawn, when it's open
    _btw_layout: dict[str, int] | None = None
    _question_lock: threading.RLock
    # What was typed as an answer so far
    _question_buf: str
    # The question on screen when it was last drawn or got a key (see _sync_question)
    _shown_question: dict[str, Any] | None = None

    @property
    def _pending_question(self) -> dict[str, Any] | None:
        """The question to show."""
        raise NotImplementedError

    @property
    def _question_queue(self) -> deque[dict[str, Any]]:
        """The questions that wait behind it."""
        raise NotImplementedError

    @property
    def _answering(self) -> bool:
        """Whether the person is answering questions, so they expect one that comes on screen now."""
        raise NotImplementedError

    def _background_counts(self) -> dict[str, int]:
        """The shown task's live shells and monitors, for the bar."""
        raise NotImplementedError

    def _background_chosen(self) -> str:
        """The shell or monitor that's shown, for the bar."""
        raise NotImplementedError

    def _refresh_bottom(self) -> None:
        """Draw it again."""
        raise NotImplementedError

    # ---------- the question ----------

    def _sync_question(self) -> dict[str, Any] | None:
        """
        The question to show, noting when it's another one than before: what was typed for that one is put aside until
        it's back. A kept question that comes on screen by itself (not `expected`, which holds until a time) is `unseen`
        until a first key.
        """
        with self._question_lock:
            asked, before = self._pending_question, self._shown_question
            if asked is before:
                return asked
            if before is not None:
                before["typed"] = self._question_buf
            self._question_buf = asked.pop("typed", "") if asked is not None else ""
            self._shown_question = asked
            if asked is not None and ("kept" in asked or (before is not None and "kept" in before)):
                now = asked["put_at"] = time.monotonic()
                expected = now < asked.pop("expected", 0.0) or self._answering
                asked["unseen"] = "kept" in asked and not expected
        return asked

    def _too_early(self, asked: dict[str, Any]) -> bool:
        """
        Whether a key (or paste) may have been meant for something else than this question, and is ignored: the first
        one after it came by itself, and any that comes within the pause, which each ignored one starts again.
        """
        now = time.monotonic()
        early = bool(asked.get("unseen")) or now - asked.get("put_at", float("-inf")) < KEPT_QUESTION_PAUSE
        if early:
            asked["unseen"], asked["put_at"] = False, now
            self._refresh_bottom()
        return early

    def _type_answer(self, event: events.Key, choices: list[str]) -> str | None:
        """
        The answer a key gives: the choice with that digit, what was typed so far (Enter), or "" (Escape). None while
        there's none yet: the key changed what's typed, at most.
        """
        char = event.character
        if char and len(choices) <= 9 and not self._question_buf and (choice := numbered(char, choices)) is not None:
            return choice
        if event.key == "enter":
            typed = self._question_buf.strip()
            choice = numbered(typed, choices)
            return typed if choice is None else choice
        if event.key == "escape":
            return ""
        if event.key == "backspace":
            self._question_buf = self._question_buf[:-1]
        elif char and event.is_printable:
            self._question_buf += char
        return None

    def _wrapped_height(self, parts: list[Any], width: int) -> int:
        total = 0
        for part in parts:
            plain = part.plain if isinstance(part, Text) else str(part)
            total += len(Text(plain).wrap(self.console, width)) or 1
        return total

    def _room(self, other_parts: list[Any], width: int) -> int:
        """The rows left for a question's text: the dock is capped at 85% of the screen, and has two border rows."""
        return int(self.size.height * 0.85) - 2 - self._wrapped_height(other_parts, width)

    @staticmethod
    def _ends(lines: list[Any], room: int, marker: Callable[[str], Any]) -> list[Any]:
        """The first and last of `lines`, with `marker` for what's left out between them, when `room` can't hold all."""
        if len(lines) <= room:
            return lines
        head, tail = room // 2, (room - 1) // 2
        hidden = len(lines) - head - tail
        return [*lines[:head], marker(f"... {hidden} more lines (ctrl+o to view all)"), *lines[len(lines) - tail:]]

    def _fit_question(self, q: str, tail_lines: list[Any]) -> Any:
        """The question text, cut to its first and last lines when the dock can't hold it.

        The options and hint (tail_lines) keep their rows and the question gets what is left. ctrl+o prints the full text.
        """
        width = max(10, self.size.width - 4)
        room = max(self._room(tail_lines, width), 3)
        shown = inline_markdown(q, style="bold")
        body = list(shown.wrap(self.console, width)) if q else []
        if len(body) <= room:
            return shown
        return Group(*self._ends(body, room, lambda line: Text(line, style="dim")))

    def _approval_body(self, approval: dict[str, Any], tail_lines: list[Any]) -> list[Any]:
        """
        An approval laid out to be read at a glance: what the agent says it's for, where it runs, the command as highlighted
        shell code (cut to its first and last lines when it can't fit), what's destructive about it, and what needs approving.
        """
        from rich.syntax import Syntax

        width = max(10, self.size.width - 4)
        parts: list[Any] = [Text(f"{AGENT_SAYS} {approval['purpose']}")] if approval.get("purpose") else []
        if approval.get("where"):
            parts.append(Text.assemble(("in ", "dim"), (str(approval["where"]), "bold")))
        notes: list[Any] = []
        if approval.get("danger"):
            notes.append(Text(f"Destructive: {approval['danger']}", style="bold red"))
        needs = [str(n) for n in approval.get("needs") or []]
        if needs:
            line = Text("Needs your approval: ", style="dim")
            for i, name in enumerate(needs):
                line.append(", " if i else "")
                line.append(name, style=CODE_STYLE)
            notes.append(line)
        if approval.get("hint"):
            notes.append(inline_markdown(str(approval["hint"]), style="dim"))
        room = max(self._room(parts + tail_lines, width) - len(notes) - 2, 3)
        lines = self._ends(str(approval.get("command") or "").splitlines() or [""], room, lambda line: f"# {line}")
        parts.append(Text(""))
        parts.append(Syntax("\n".join(lines), "bash", theme="ansi_dark", background_color="default",
                            word_wrap=True, padding=(0, 2)))
        parts.append(Text(""))
        return parts + notes

    def _render_question_panel(self, asked: dict[str, Any]) -> Any:
        q = asked["question"]
        choices = asked.get("choices") or []
        tail_lines: list[Any] = [Text.assemble(f"  {i}. ", inline_markdown(ch)) for i, ch in enumerate(choices, 1)]
        if choices and len(choices) <= 9:
            num_hint = "1" if len(choices) == 1 else f"1-{len(choices)}"
            hint = f"press {num_hint} to choose, or type answer · enter submits"
        elif choices:
            hint = "type number or answer · enter submits"
        else:
            hint = "type answer · enter submits"
        if asked.get("unseen"):
            hint = f"press any key first, then answer: {hint}"
        if "kept" in asked:
            hint += f" · esc leaves {'them' if asked.get('batch') else 'it'} for later"
        if asked.get("batch"):
            hint += " · ctrl+o shows each in full"
        tail_lines.append(Text(""))
        tail_lines.append(Text.assemble(("> ", "bold"), self._question_buf, ("█", "dim")))
        tail_lines += [Text(hint, style="dim"), *workers_behind(self.chat, asked)]
        who = asked.get("from") or {}
        approval = who.get("approval")
        if approval:
            lines: list[Any] = self._approval_body(approval, tail_lines) + tail_lines
        else:
            lines = [self._fit_question(q, tail_lines)] + tail_lines
        with self._question_lock:
            waiting = len(self._question_queue) + len(self.chat.tasks.current.gathering)
        if approval:
            title = approval.get("title") or f"Run a {'destructive ' if who.get('destructive') else ''}command"
        elif asked.get("batch"):
            title = "Approvals"
        else:
            title = "Destructive command" if who.get("destructive") else "Question"
        if who.get("agent"):
            sep = " · " if approval else " from "
            title += f"{sep}{who['agent']}" + (f" ({who['role']})" if who.get("caller") else "")
        if waiting:
            title += f" (1 of {waiting + 1})"
        return Panel(Group(*lines), border_style=ACCENT, title=title, padding=(0, 1))

    # ---------- the input box ----------

    def _snapshot_input(self) -> tuple[str, list[str], int | None, dict[str, Any]]:
        chat = self.chat
        with chat._input_lock:
            tasks_snap = chat.tasks.snapshot() if len(chat.tasks.tasks) > 1 else []
            return (
                chat._draft,
                list(chat._queued),
                chat._selected_queued,
                {
                    "cursor": chat._cursor,
                    "selection": chat._draft_selection(),
                    "slash_idx": chat._slash_idx,
                    "slash_dismissed": chat._slash_dismissed,
                    "history_pos": (chat._history_idx + 1, len(chat._history)) if chat._history_idx is not None else None,
                    "btw": chat._view.btw_snapshot(),
                    "tasks": tasks_snap,
                    "selected_task": chat._selected_task,
                    "focused_task": chat.tasks.focused,
                    "mode": listening.status_text(chat),
                    "plan": plan.of_task(chat, chat.tasks.current),
                },
            )

    def _render_idle_bottom(self) -> Any:
        box = self._snapshot_input()
        meta = box[3]
        console, notice = self.chat.console, getattr(self, "_update_notice", None)
        notices = [Text(notice, style="yellow")] if notice else []
        # The same input chrome as under a running reply, with the idle hint line
        chrome, self._btw_layout = input_chrome(console, box, above=rows_of(console, notices))
        # Replace the busy hint line ("enter queues message...") with the idle hint
        has_tasks = bool(meta.get("tasks"))
        idle_hint = getattr(self, "_idle_hint", None) or (
            "enter sends · shift+enter newline · alt+←/→ switch task · ↓ tasks · /help commands · ctrl+d quits"
            if has_tasks
            else "enter sends · shift+enter newline · /help commands · ctrl+d quits"
        )
        for i, part in enumerate(chrome):
            if isinstance(part, Text) and "queues message" in part.plain:
                chrome[i:i + 1] = [*notices, hint_line(idle_hint, meta.get("mode"))]
                break
        behind = background_bar(self._background_counts(), self._background_chosen())
        # An open box is sized to fill the dock, and a line more would cut off its bottom
        if not meta.get("btw"):
            above = [behind] if behind is not None else []
            chrome = [*above, *plan.line(meta["plan"], dock_rows(console) - rows_of(console, above + chrome)), *chrome]
        return Group(*chrome)
