# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the terminal chat's mixins expect of the class they're mixed into.

InputMixin, TaskRunnerMixin, BtwMixin, CommandsMixin and AskMixin are only ever used together, in
`TerminalChat` (chat.py), and each reaches attributes and methods that TerminalChat or a sibling mixin
defines. `ChatHost` names them once, for the type checker: the attributes are bare annotations and the
methods exist only under TYPE_CHECKING, so at run time this class adds nothing that could shadow the
real definitions (it comes last in TerminalChat's method resolution order anyway).
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from rich.console import Console

    from modulus.core.resources.attachments import ImageStore
    from modulus.core.resources.runtime.terminal.activity import Activity
    from modulus.core.resources.runtime.terminal.paste import _PasteStore
    from modulus.core.resources.runtime.terminal.task import Task, TaskManager
    from modulus.core.resources.runtime.terminal.view_state import TerminalViewState
    from modulus.core.resources.runtime.terminal_protocols import TerminalReports


class ChatHost:
    # Set in TerminalChat.__init__ (some are properties there, over the task or view state)
    source: Any
    node: str
    console: Console
    read: Callable[[], str | None]
    session_id: str
    reports_to: str | None
    show_thinking: bool
    interactive: bool
    reports: TerminalReports
    spent: dict[str, Any]
    tasks: TaskManager
    _input_lock: threading.RLock
    _view: TerminalViewState
    _pastes: _PasteStore
    _images: ImageStore
    _immediate_commands: deque[str]
    _history: list[str]
    _in_watch: bool
    _steer_now: threading.Event
    _active_activity: Activity | None
    _textual_app: Any
    _on_inbox_deliver: Any

    if TYPE_CHECKING:
        @property
        def deployment(self) -> Any: ...

        # TerminalChat (chat.py)
        def send(self, text: str) -> Any: ...
        def run_request(self, task: Task, text: str) -> Any: ...
        def _announce_restart(self, again: bool = False) -> None: ...
        def _drain_task_interjections(self, task: Task) -> list[str]: ...
        def _update_task_reports(self, message: str = "", *, force: bool = False) -> None: ...
        def _auto_limits(self) -> tuple[int, float, int]: ...
        def _ensure_task_inbox(self, task: Task) -> Any: ...
        def _make_task_spawner(self, task: Task) -> Any: ...
        def _make_task_asker(self, task: Task) -> Any: ...
        def put_kept_questions(self, task: Task, again: bool = False) -> int: ...
        def drop_kept_questions(self, task: Task) -> None: ...
        def _notify_session_bus_tasks(self) -> None: ...
        def _save_session_tasks(self, snippet: str | None = None) -> None: ...
        def _limit(self, event: Any, console: Any = None) -> bool: ...
        def _count(self, activity: Activity, task: Task | None = None) -> None: ...
        def _watch(self, event: Any, start: Any, task: Task | None = None, task_console: Any = None) -> Any: ...

        # AskMixin (ask.py)
        def _choose(self, choices: list[str], read_key: Any = None, write: Any = None,
                    allow_other: bool = True) -> str | None: ...

        # BtwMixin (btw.py)
        def btw_command(self, question: str) -> None: ...

        # CommandsMixin (commands.py)
        def handle(self, text: str, task: Any = None) -> bool: ...
        def run_shell(self, command: str, timeout: float = 120.0, task: Any = None) -> None: ...

        # TaskRunnerMixin (task_runner.py)
        def _task_ids(self) -> list[int]: ...
        def _select_task(self, delta: int) -> bool: ...
        def _stop_selected_task(self) -> bool: ...
        def _dismiss_selected_task(self) -> bool: ...
        def _restore_tasks(self) -> None: ...
        def parallel_command(self, raw_arg: str) -> None: ...
        def hooks_command(self) -> None: ...
        def watchers_command(self, raw_arg: str) -> None: ...
