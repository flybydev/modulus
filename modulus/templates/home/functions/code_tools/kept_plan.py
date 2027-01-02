# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The plan the chat shows for a conversation: the coder's todo list, and the text of a plan the person approved (@plan).
It's kept apart from the list the coder itself is shown (todos.py), which is one per workspace and starts empty with every
request: what an earlier request left unfinished is for the person to see, and must not hold up an unrelated one.
"""

import json
import threading
from pathlib import Path
from typing import Any

from code_tools.conversation_files import conversation_file, drop_old, read_kept
from modulus.core.resources.inbox import is_automatic
from modulus.core.state.files import write_atomic

# In the home project, kept as long as nothing touches it for this long (conversation_files.py)
PLANS = Path(".modulus") / "plans"
STATUSES = {" ": "todo", ">": "doing", "x": "done"}

_lock = threading.Lock()


def as_items(lines: list[str]) -> list[dict[str, str]]:
    """A todo list's lines ("[>] Add the check") as the chat takes them (report_plan)."""
    return [{"text": line[4:], "status": STATUSES.get(line[1:2], "todo")} for line in lines]


def read_plan(session: str | None, root: Path | str = ".") -> dict[str, Any]:
    """A conversation's plan: {"items": [...], "text": the approved plan in Markdown}."""
    kept = read_kept(conversation_file(Path(root) / PLANS, session))
    return {"items": kept.get("items") or [], "text": kept.get("text") or ""}


def unfinished(plan: dict[str, Any]) -> bool:
    return any(item["status"] != "done" for item in plan["items"])


def _write(file: Path, plan: dict[str, Any]) -> None:
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(file, json.dumps(plan))
        drop_old(file.parent)
    except OSError:
        pass    # it's only shown: the agent goes on without


def keep(items: list[dict[str, str]] | None = None, text: str | None = None) -> None:
    """Keep what changed of the plan of the conversation whose request runs here, and show the plan."""
    from modulus.core.resources.agent import current_request, report_plan

    session = getattr(current_request(), "session_id", None)
    with _lock:
        file, plan = conversation_file(PLANS, session), read_plan(session)
        if items is not None:
            # A first list that shares no step with the one an earlier request left is another plan, without its text
            left = read_kept(file).get("left")
            if left and not {item["text"] for item in items} & {item["text"] for item in plan["items"]}:
                plan["text"] = ""
            plan["items"] = items
        if text is not None:
            plan["text"] = text.strip()
        if file is not None:
            _write(file, plan)
    report_plan(**plan)


def new_request(ctx: Any, fresh: bool) -> None:
    """
    A request begins: a plan that's finished goes, and so does any for a `fresh` start (@plan). One with steps left
    stays, since the request may be a follow-up. A message that no person wrote clears nothing.
    """
    root, session = getattr(ctx, "root", None) or ".", getattr(ctx, "session_id", None)
    file = conversation_file(Path(root) / PLANS, session)
    if file is None or is_automatic(getattr(ctx, "request", "") or ""):
        return
    with _lock:
        plan = read_plan(session, root)
        if fresh or not unfinished(plan):
            file.unlink(missing_ok=True)
        else:
            _write(file, {**plan, "left": True})
