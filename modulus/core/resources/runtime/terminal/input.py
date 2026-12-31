# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from rich.text import Text

from modulus.core.resources.runtime.terminal.formatting import (
    _match_slash_commands,
)
from modulus.core.resources.runtime.terminal.host import ChatHost
from modulus.core.resources.runtime.terminal.reporting import taken_in

if TYPE_CHECKING:
    from modulus.core.resources.runtime.terminal.activity import Activity


class InputMixin(ChatHost):
    def _read(self) -> str | None:
        """The next message from piped input, or None at its end. In a terminal, the full-screen chat takes the keys."""
        line = sys.stdin.readline()
        return line.rstrip("\n") if line else None

    def _store_paste(self, text: str) -> str:
        """A pasted text as the draft shows it: an image placeholder for a pasted image path, else the paste store's."""
        from modulus.core.resources.attachments import ImageError
        try:
            placeholder = self._images.paste(text, Path(os.environ.get("MODULUS_CWD") or os.getcwd()))
        except ImageError as e:
            self.console.print(Text(f"  [modulus] {e}", style="yellow"))
            placeholder = None
        return placeholder or self._pastes.store(text)

    def _clipboard_placeholder(self) -> str | None:
        """Attach the clipboard's image and return its placeholder; print why and return None when it can't be."""
        from modulus.core.resources import attachments
        try:
            return self._images.add(attachments.clipboard_image())
        except attachments.ImageError as e:
            self.console.print(Text(f"  [modulus] {e}", style="yellow"))
            return None

    def _commit_selected_queued(self, delete_if_empty: bool = False) -> None:
        """Save the current draft back into the selected queued slot (caller holds _input_lock)."""
        idx = self._selected_queued
        if idx is None or not (0 <= idx < len(self._queued)):
            return
        msg, before = self._draft.strip(), self._queued[idx]
        if msg == before.strip():
            return      # only looked at: a sent message stays one
        if msg:
            self._queued[idx] = msg
            self.sent.drop(before, "it was changed in the queue")
        elif delete_if_empty:
            del self._queued[idx]
            self.sent.drop(before, "it was removed from the queue")

    def _select_queued(self, delta: int) -> None:
        """Move the queued-message selection up (-1) or down (+1) (caller holds _input_lock)."""
        if not self._queued:
            self._selected_queued = None
            return
        if self._selected_queued is None:
            if delta < 0:
                self._saved_draft = self._draft
                self._selected_queued = len(self._queued) - 1
                self._draft = self._queued[self._selected_queued]
            return
        self._commit_selected_queued(delete_if_empty=False)
        nxt = self._selected_queued + delta
        if nxt < 0:
            nxt = 0
        if nxt >= len(self._queued):
            self._selected_queued = None
            self._draft = self._saved_draft
            self._saved_draft = ""
        else:
            self._selected_queued = nxt
            self._draft = self._queued[nxt]

    def _move_selected_queued(self, delta: int) -> None:
        """Reorder the selected queued message up (-1) or down (+1) (caller holds _input_lock)."""
        idx = self._selected_queued
        if idx is None or not (0 <= idx < len(self._queued)):
            return
        self._commit_selected_queued(delete_if_empty=False)
        nxt = idx + delta
        if 0 <= nxt < len(self._queued):
            self._queued[idx], self._queued[nxt] = self._queued[nxt], self._queued[idx]
            self._selected_queued = nxt

    # ---------- editing keys beyond typing: words, selection, kill ----------

    # Where a Shift selection in the draft started (the cursor is its other end), or None
    _sel_anchor: int | None = None

    # The keys _edit_key handles, by what they do
    WORD_LEFT = ("ctrl+left", "alt+b")
    WORD_RIGHT = ("ctrl+right", "alt+f")
    SELECT_KEYS = {"shift+left": "char-", "shift+right": "char+", "ctrl+shift+left": "word-",
                   "ctrl+shift+right": "word+", "alt+shift+left": "word-", "alt+shift+right": "word+",
                   "shift+home": "start", "shift+end": "end"}

    def _word_left(self, pos: int) -> int:
        """Where the word before `pos` starts, as Ctrl+Left moves in a terminal."""
        text = self._draft
        while pos > 0 and not text[pos - 1].isalnum():
            pos -= 1
        while pos > 0 and text[pos - 1].isalnum():
            pos -= 1
        return pos

    def _word_right(self, pos: int) -> int:
        """Where the word after `pos` ends."""
        text = self._draft
        while pos < len(text) and not text[pos].isalnum():
            pos += 1
        while pos < len(text) and text[pos].isalnum():
            pos += 1
        return pos

    def _draft_selection(self) -> tuple[int, int] | None:
        """The selected part of the draft as (start, end), or None."""
        anchor = self._sel_anchor
        if anchor is None or anchor == self._cursor:
            return None
        anchor = max(0, min(anchor, len(self._draft)))
        return (min(anchor, self._cursor), max(anchor, self._cursor))

    def _selected_draft_text(self) -> str:
        with self._input_lock:
            span = self._draft_selection()
            return self._draft[span[0]:span[1]] if span else ""

    def _cut(self, start: int, end: int) -> None:
        """Remove draft[start:end] and put the cursor there."""
        self._draft = self._draft[:start] + self._draft[end:]
        self._cursor = start
        self._sel_anchor = None
        self._slash_idx = 0
        self._slash_dismissed = False
        self._history_idx = None
        self._history_saved = ""

    def _edit_key(self, key: str, printable: bool = False) -> bool:
        """
        Word moves, Shift selection and readline's kill keys in the draft. True when `key` was one of them and
        is done; False to let _feed_key handle it (a key that replaces the selection first removes it).
        """
        if key == "ctrl+c":
            return False          # Ctrl+C copies a selection (see action_help_quit): keep it until then
        with self._input_lock:
            if self._selected_queued is not None or self._selected_task is not None:
                return False
            if key in self.SELECT_KEYS:
                if self._sel_anchor is None:
                    self._sel_anchor = self._cursor
                move = self.SELECT_KEYS[key]
                self._cursor = {"char-": max(0, self._cursor - 1), "char+": min(len(self._draft), self._cursor + 1),
                                "word-": self._word_left(self._cursor), "word+": self._word_right(self._cursor),
                                "start": 0, "end": len(self._draft)}[move]
                return True
            span = self._draft_selection()
            if key in ("backspace", "delete", "ctrl+h") and span:
                self._cut(*span)
                return True
            if key in self.WORD_LEFT:
                self._sel_anchor = None
                self._cursor = self._word_left(self._cursor)
                return True
            if key in self.WORD_RIGHT:
                self._sel_anchor = None
                self._cursor = self._word_right(self._cursor)
                return True
            if key in ("ctrl+w", "alt+backspace", "ctrl+backspace"):
                if span:
                    self._cut(*span)
                else:
                    self._cut(self._word_left(self._cursor), self._cursor)
                return True
            if key in ("alt+d", "ctrl+delete"):
                self._cut(self._cursor, self._word_right(self._cursor))
                return True
            if key == "ctrl+k":
                self._cut(self._cursor, len(self._draft))
                return True
            if key == "ctrl+u":
                self._cut(0, self._cursor)
                return True
            if span and (printable or key in ("enter", "shift+enter")):
                if key != "enter":
                    self._cut(*span)      # typing replaces the selection
                self._sel_anchor = None
                return False
            self._sel_anchor = None       # any other key ends the selection
            return False

    @staticmethod
    def _can_run_while_busy(msg: str) -> bool:
        """True for commands that don't interfere with an in-flight reply and can run immediately."""
        if msg.startswith("!"):
            return True
        if not msg.startswith("/"):
            return False
        parts = msg.split()
        cmd = parts[0].lower()
        if cmd == "/compact":
            return len(parts) > 1       # /compact 2m only changes a setting; /compact alone shortens memory
        if cmd in ("/new", "/undo", "/rewind", "/resume", "/pr", "/quit", "/exit", "/q"):
            return False
        if cmd == "/sessions":
            return len(parts) == 1
        return True

    def _drain_immediate_commands(self, activity: Optional["Activity"] = None) -> None:
        """Run any non-interfering commands entered while a reply is in flight."""
        with self._input_lock:
            if not self._immediate_commands:
                return
            pending = list(self._immediate_commands)
            self._immediate_commands.clear()
        self.tasks.current.show_whole()     # where their output goes
        for cmd in pending:
            if cmd.startswith("!"):
                shell_cmd = cmd[1:].strip()
                threading.Thread(
                    target=self.run_shell,
                    args=(shell_cmd,),
                    name="modulus-shell",
                    daemon=True,
                ).start()
            else:
                self.handle(self._pastes.expand(cmd).strip())
                if activity is not None:
                    activity.show_thinking = self.show_thinking

    def _history_path(self) -> Path | None:
        """Path to the persistent input history file for this deployment."""
        dep = getattr(self, "deployment", None)
        name = getattr(dep, "name", "") if dep is not None else ""
        if not name:
            return None
        home = Path(os.environ.get("MODULUS_HOME") or (Path.home() / ".modulus"))
        return home / "history" / f"{name}.txt"

    def _load_history(self, limit: int = 500) -> list[str]:
        """Load persisted input history: a `# time` line, then each line of the message after a `+`."""
        path = self._history_path()
        if path is None or not path.is_file():
            return []
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        entries: list[str] = []
        current: list[str] = []
        for line in raw.splitlines():
            if line.startswith("+"):
                current.append(line[1:])
            else:
                if current:
                    msg = "\n".join(current).strip()
                    if msg and (not entries or entries[-1] != msg):
                        entries.append(msg)
                    current = []
        if current:
            msg = "\n".join(current).strip()
            if msg and (not entries or entries[-1] != msg):
                entries.append(msg)
        return entries[-limit:] if len(entries) > limit else entries

    def _append_history(self, msg: str) -> None:
        """Append one entry to the persistent input history file (see _load_history)."""
        path = self._history_path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            body = "\n".join("+" + ln for ln in msg.splitlines())
            with path.open("a", encoding="utf-8") as f:
                f.write(f"\n# {stamp}\n{body}\n")
        except OSError:
            pass

    def _record_history(self, msg: str, *, persist: bool = True) -> None:
        if msg and (not self._history or self._history[-1] != msg):
            self._history.append(msg)
            # Someone may paste a key in a /connect line, however plainly it asks for it elsewhere
            if persist and not msg.lower().startswith("/connect"):
                self._append_history(msg)
        self._history_idx = None
        self._history_saved = ""

    def _browse_history(self, delta: int) -> None:
        """Move through input history (caller holds _input_lock)."""
        if not self._history:
            return
        if delta < 0:
            if self._history_idx is None:
                self._history_saved = self._draft
                self._history_idx = len(self._history) - 1
            elif self._history_idx > 0:
                self._history_idx -= 1
            self._draft = self._history[self._history_idx]
        else:
            if self._history_idx is None:
                return
            if self._history_idx + 1 < len(self._history):
                self._history_idx += 1
                self._draft = self._history[self._history_idx]
            else:
                self._history_idx = None
                self._draft = self._history_saved
                self._history_saved = ""
        self._cursor = len(self._draft)

    def _reset_input(self) -> None:
        """Clear the live input draft and reset history/menu/task selection (caller holds _input_lock)."""
        self._draft = ""
        self._cursor = 0
        self._slash_idx = 0
        self._slash_dismissed = False
        self._history_idx = None
        self._history_saved = ""
        self._selected_task = None
        self._last_esc_at = 0.0

    def _feed_key(self, data: str) -> None:
        """Update the live input draft or queue a message from raw keystrokes while a reply runs."""
        with self._input_lock:
            self._cursor = max(0, min(self._cursor, len(self._draft)))
            i = 0
            while i < len(data):
                if self._in_paste:
                    self._paste_buf += data[i:]
                    end = self._paste_buf.find("\x1b[201~")
                    if end == -1:
                        break
                    pasted = self._store_paste(self._paste_buf[:end])
                    remainder = self._paste_buf[end + len("\x1b[201~"):]
                    self._draft = self._draft[:self._cursor] + pasted + self._draft[self._cursor:]
                    self._cursor += len(pasted)
                    self._history_idx = None
                    self._history_saved = ""
                    self._paste_buf = ""
                    self._in_paste = False
                    self._last_esc_at = 0.0
                    data = remainder
                    i = 0
                    continue
                if data.startswith("\x1b[200~", i):
                    self._in_paste = True
                    self._paste_buf = ""
                    i += len("\x1b[200~")
                    continue
                ch = data[i]
                if ch != "\x1b":
                    self._last_esc_at = 0.0
                if ch in ("\r", "\n"):
                    if self._selected_queued is not None:
                        self._commit_selected_queued(delete_if_empty=True)
                        self._selected_queued = None
                        self._draft = self._saved_draft
                        self._saved_draft = ""
                        self._cursor = len(self._draft)
                    elif self._selected_task is not None:
                        if self._selected_task in self._task_ids():
                            self.tasks.focus(self._selected_task)
                            self._selected_task = None
                    else:
                        msg = self._draft.strip()
                        self._draft = ""
                        self._cursor = 0
                        self._slash_idx = 0
                        self._slash_dismissed = False
                        self._history_idx = None
                        self._history_saved = ""
                        if msg:
                            self._record_history(msg)
                            if self._can_run_while_busy(msg):
                                self._immediate_commands.append(msg)
                            else:
                                self._queued.append(msg)
                    i += 1
                elif ch == "\t":
                    if self._selected_queued is None:
                        matches = _match_slash_commands(self._draft)
                        if matches:
                            cmd = matches[self._slash_idx % len(matches)][0]
                            self._draft = cmd
                            self._cursor = len(self._draft)
                            self._slash_idx = 0
                            self._slash_dismissed = False
                            self._history_idx = None
                            self._history_saved = ""
                    i += 1
                elif ch in ("\x7f", "\x08"):
                    if self._selected_task is not None:
                        self._selected_task = None
                    elif self._cursor > 0:
                        self._draft = self._draft[:self._cursor - 1] + self._draft[self._cursor:]
                        self._cursor -= 1
                        self._slash_idx = 0
                        self._slash_dismissed = False
                        self._history_idx = None
                        self._history_saved = ""
                    i += 1
                elif ch == "\x16":
                    # Ctrl-V: attach the clipboard's image, if it holds one
                    pasted = self._clipboard_placeholder()
                    if pasted:
                        self._draft = self._draft[:self._cursor] + pasted + self._draft[self._cursor:]
                        self._cursor += len(pasted)
                    i += 1
                elif ch == "\x0f":
                    # Ctrl-O: flush any draft and immediately interject queued messages into the running agent
                    if self._selected_queued is not None:
                        self._commit_selected_queued(delete_if_empty=True)
                        self._selected_queued = None
                        self._draft = self._saved_draft
                        self._saved_draft = ""
                    msg = self._draft.strip()
                    self._draft = ""
                    self._cursor = 0
                    self._slash_idx = 0
                    self._slash_dismissed = False
                    self._history_idx = None
                    self._history_saved = ""
                    if msg:
                        self._record_history(msg)
                        self._queued.append(msg)
                    with self._input_lock:
                        # Only for what the request then takes in: interrupted for nothing, it would fail
                        if taken_in(self._queued, self._pastes.expand):
                            self._steer_now.set()
                    i += 1
                elif ch == "\x18":
                    # Ctrl-X: stop the shell or monitor that's shown, and nothing when none is
                    self.tasks.current.stop_picked()
                    i += 1
                elif ch == "\x15":
                    self._draft = ""
                    self._cursor = 0
                    self._slash_idx = 0
                    self._slash_dismissed = False
                    self._history_idx = None
                    self._history_saved = ""
                    i += 1
                elif ch == "\x01":
                    self._cursor = 0
                    i += 1
                elif ch == "\x05":
                    self._cursor = len(self._draft)
                    i += 1
                elif ch == "\x1b":
                    if data[i + 1:i + 2] == "\x1b" and i + 3 < len(data) and data[i + 2] in ("[", "O") and data[i + 3] in ("A", "B"):
                        self._last_esc_at = 0.0
                        self._move_selected_queued(-1 if data[i + 3] == "A" else 1)
                        i += 4
                    elif i + 1 >= len(data) or data[i + 1] == "\x1b":
                        now = time.monotonic()
                        double_esc = (now - self._last_esc_at) <= 1.0
                        dismissed = False
                        if self._selected_queued is not None:
                            self._selected_queued = None
                            self._draft = self._saved_draft
                            self._saved_draft = ""
                            self._cursor = len(self._draft)
                            dismissed = True
                        elif self._view.dismiss_btw():
                            dismissed = True
                        elif self._selected_task is not None:
                            self._selected_task = None
                            dismissed = True
                        elif (
                            self._history_idx is None
                            and not self._slash_dismissed
                            and self._draft.startswith("/")
                            and " " not in self._draft
                            and _match_slash_commands(self._draft)
                        ):
                            self._slash_dismissed = True
                            dismissed = True
                        if double_esc and not dismissed:
                            self._reset_input()
                        else:
                            self._last_esc_at = now
                        i += 1
                    elif data[i + 1] in ("[", "O"):
                        self._last_esc_at = 0.0
                        start = i
                        i += 2
                        while i < len(data) and not ("@" <= data[i] <= "~"):
                            i += 1
                        if i < len(data):
                            i += 1
                        seq = data[start:i]
                        if seq in ("\x1b[A", "\x1bOA"):
                            if self._selected_task is not None:
                                self._select_task(-1)
                            elif (
                                self._history_idx is None
                                and self._selected_queued is None
                                and not self._slash_dismissed
                                and _match_slash_commands(self._draft)
                            ):
                                self._slash_idx -= 1
                            elif self._selected_queued is not None or (self._queued and self._history_idx is None):
                                self._select_queued(-1)
                                self._cursor = len(self._draft)
                            else:
                                self._browse_history(-1)
                        elif seq in ("\x1b[B", "\x1bOB"):
                            # The plain terminal loop can't show a shell or monitor
                            to_background = self._textual_app is not None
                            if (
                                self._history_idx is None
                                and self._selected_queued is None
                                and not self._slash_dismissed
                                and _match_slash_commands(self._draft)
                            ):
                                self._slash_idx += 1
                            elif self._selected_queued is not None:
                                self._select_queued(1)
                                self._cursor = len(self._draft)
                            elif self._history_idx is not None:
                                self._browse_history(1)
                            elif self._selected_task is not None:
                                self._select_task(1)
                            elif self.tasks.current.view is not None and self.tasks.current.next_view(to_background):
                                pass        # with several tasks too, or there'd be no way back
                            elif len(self._task_ids()) > 1:
                                self._select_task(1)
                            elif self.tasks.current.next_view(to_background):
                                pass
                            else:
                                self._select_queued(1)
                                self._cursor = len(self._draft)
                        elif seq in ("\x1b[D", "\x1bOD"):
                            self._cursor = max(0, self._cursor - 1)
                        elif seq in ("\x1b[C", "\x1bOC"):
                            self._cursor = min(len(self._draft), self._cursor + 1)
                        elif seq in ("\x1b[H", "\x1bOH"):
                            self._cursor = 0
                        elif seq in ("\x1b[F", "\x1bOF"):
                            self._cursor = len(self._draft)
                        elif seq == "\x1b[3~":
                            if self._cursor < len(self._draft):
                                self._draft = self._draft[:self._cursor] + self._draft[self._cursor + 1:]
                                self._slash_idx = 0
                                self._slash_dismissed = False
                                self._history_idx = None
                                self._history_saved = ""
                        elif seq in ("\x1b[1;5A", "\x1b[5A", "\x1b[1;3A"):
                            self._move_selected_queued(-1)
                        elif seq in ("\x1b[1;5B", "\x1b[5B", "\x1b[1;3B"):
                            self._move_selected_queued(1)
                    else:
                        i += 1
                elif ch >= " ":
                    if self._selected_task is not None and ch == "x":
                        self._stop_selected_task()
                    elif self._selected_task is not None and ch == "d":
                        self._dismiss_selected_task()
                    else:
                        if self._selected_task is not None:
                            self._selected_task = None
                        self._draft = self._draft[:self._cursor] + ch + self._draft[self._cursor:]
                        self._cursor += 1
                        self._slash_idx = 0
                        self._slash_dismissed = False
                        self._history_idx = None
                        self._history_saved = ""
                    i += 1
                else:
                    i += 1

    def _drain_interjections(self) -> list[str]:
        """Pop non-command queued messages to interject into the running agent."""
        with self._input_lock:
            self._steer_now.clear()
            if not self._queued or self._selected_queued is not None:
                return []
            keep: deque[str] = deque()
            out: list[str] = []
            while self._queued:
                msg = self._queued.popleft()
                if msg.startswith(("/", "!")):
                    keep.append(msg)
                else:
                    out.append(self._pastes.expand(msg))
            self._queued = keep
            return out
