# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The agent's todo list for a task: the tool that writes it, and where it's kept for each workspace."""

import re
import subprocess
from pathlib import Path
from typing import Annotated

from code_tools import kept_plan
from code_tools.editing.diagnostics import tells_errors
from code_tools.state import workspace
from modulus.core.git.run import git
from modulus.core.resources.tool import function

TODO_LINE = re.compile(r"^\s*\[( |>|x|X)\]\s*(.+)$")
_todos: dict[Path, list[str]] = {}


@function("Write your todo list for this task: the whole list each time. Mark each item \"[ ] \" to do, "
          "\"[>] \" in progress (one at a time), or \"[x] \" done. Use it for work with 3 or more steps, and "
          "keep it current as you go.")
@tells_errors
def todo_write(items: Annotated[list[str], "Every item, like \"[x] Read the parser\", \"[>] Add the check\", \"[ ] Run the tests\""]) -> str:
    from modulus.core.resources.agent import report_current_step

    parsed = []
    for item in items:
        match = TODO_LINE.match(item)
        if not match:
            raise ValueError(f"start each item with [ ], [>] or [x]: {item!r}")
        parsed.append((match.group(1).lower(), match.group(2).strip()))
    if sum(1 for mark, _ in parsed if mark == ">") > 1:
        raise ValueError("mark one item in progress ([>]) at a time")
    save_todos(workspace(), [f"[{mark}] {text}" for mark, text in parsed])
    done = sum(1 for mark, _ in parsed if mark == "x")
    now = next((text for mark, text in parsed if mark == ">"), None)
    report_current_step(now)
    kept_plan.keep(items=kept_plan.as_items(_todos[workspace()]))
    head = f"{done}/{len(parsed)} done" + (f" · now: {now}" if now else "")
    return head + "\n" + "\n".join(_todos[workspace()])


def _todo_file(root: Path) -> Path | None:
    """Where a workspace's todo list is kept on disk: in its git folder, which lasts exactly as long as the
    workspace (a flow's worktree included) and is never committed. None outside a git repository."""
    try:
        out = git(root, "rev-parse", "--absolute-git-dir", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    folder = out.stdout.strip()
    return Path(folder) / "modulus-todos.json" if out.returncode == 0 and folder else None


def save_todos(root: Path, items: list[str]) -> None:
    """Keep a workspace's todo list in memory and on disk, so a resumed or restarted request still has it."""
    import json
    _todos[root] = items
    file = _todo_file(root)
    if file is None:
        return
    try:
        if items:
            file.write_text(json.dumps(items), encoding="utf-8")
        else:
            file.unlink(missing_ok=True)
    except OSError:
        pass


def load_todos(root: Path) -> list[str]:
    """A workspace's todo list: from memory, or from disk after a restart."""
    import json
    if root in _todos:
        return _todos[root]
    file = _todo_file(root)
    try:
        items = json.loads(file.read_text(encoding="utf-8")) if file is not None and file.is_file() else []
    except (OSError, ValueError):
        items = []
    items = [str(i) for i in items] if isinstance(items, list) else []
    _todos[root] = items
    return items
