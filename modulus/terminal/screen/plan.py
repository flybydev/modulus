# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The agent's plan on screen: a checklist under the status line that changes in place, one dim line for a plan that no
running request wrote, and the whole plan in the box /plan opens. It comes from the running request's `plan` events
(Activity), or from the function the chat's terminal node names (listening.py).

A model wrote it, so it's drawn as text: markup in it stays as it is, and control characters are taken out.
"""

import re
from typing import Any

from rich.console import Group, RenderableType
from rich.markdown import Markdown
from rich.table import Table
from rich.text import Text

from modulus.terminal.screen.formatting import ACCENT, DONE, clip_cells

CHECKLIST_ROWS = 6
NO_PLAN = "No plan yet: an agent writes one for work with several steps"
# The mark of a step, its style, and the style of its text
MARKS = {"doing": ("●", ACCENT, "bold"), "todo": ("○", "dim", ""), "done": ("✓", DONE, "dim")}
# Escape sequences, then the control characters but tab and newline
_CONTROL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def as_plan(found: Any) -> dict[str, Any]:
    """A plan as an event or the node's function gives it: {"items": [{"text", "status"}], "text"}, each step on a line."""
    found = found if isinstance(found, dict) else {}
    items = [{"text": " ".join(_CONTROL.sub("", str(item.get("text") or "")).split()),
              "status": item["status"] if item.get("status") in MARKS else "todo"}
             for item in found.get("items") or [] if isinstance(item, dict)]
    return {"items": items, "text": _CONTROL.sub("", str(found.get("text") or "")).strip()}


def of_task(chat: Any, task: Any) -> dict[str, Any]:
    """The plan of a task of the chat. `now` says whether the request that's running wrote it, or an earlier one."""
    written = getattr(getattr(task, "activity", None), "plan", None)
    kept = getattr(getattr(chat, "listening", None), "plans", {}).get(getattr(task, "session_id", None))
    return {**(kept or as_plan(None)), "now": False} if written is None else {**written, "now": True}


def _left(plan: dict[str, Any]) -> list[tuple[int, dict[str, str]]]:
    """The steps that aren't done, with their numbers."""
    return [(n, item) for n, item in enumerate(plan["items"], 1) if item["status"] != "done"]


def _count(plan: dict[str, Any]) -> str:
    return f"plan {len(plan['items']) - len(_left(plan))}/{len(plan['items'])}" if plan["items"] else "plan"


def line(plan: dict[str, Any], room: int) -> list[Text]:
    """The dim line for a plan with steps left, when there's a row for it."""
    return [Text(f"  {_count(plan)} · /plan", style="dim")] if _left(plan) and room > 0 else []


def checklist(plan: dict[str, Any], width: int, room: int) -> list[Text]:
    """
    The plan in at most `room` rows, or none when that's too few: how many steps are done, then the others with their
    numbers. Without a row for each, those in progress come before those to do, and the last row counts the rest.
    """
    left, room = _left(plan), min(room, CHECKLIST_ROWS)
    if not left:
        return []
    done = len(plan["items"]) - len(left)
    head = [Text.assemble(("  ✓ ", DONE), (f"{done} done", "dim"))] if done else []
    shown = left
    if len(head) + len(left) > room:
        if room < 2:
            return []
        if room < 3:
            head = []
        first = sorted(left, key=lambda step: step[1]["status"] != "doing")[:room - len(head) - 1]
        shown = [step for step in left if step in first]
    rows = []
    for number, item in shown:
        mark, style, words = MARKS[item["status"]]
        label = f"{number}. "
        rows.append(Text.assemble((f"  {mark} ", style), (label + clip_cells(item["text"], width - 4 - len(label)), words)))
    if len(shown) < len(left):
        rows.append(Text(f"  … {len(left) - len(shown)} more to do · /plan", style="dim"))
    return head + rows


def box(plan: dict[str, Any]) -> tuple[str, str, RenderableType]:
    """The title, the border's style and the content of the box that /plan opens."""
    return _count(plan), ACCENT, whole(plan)


def whole(plan: dict[str, Any]) -> RenderableType:
    """The plan's text, if it has one, and every step in full, wrapped under its own start."""
    if not (plan["items"] or plan["text"]):
        return Text(NO_PLAN, style="dim")
    parts: list[RenderableType] = [Markdown(plan["text"], code_theme="ansi_dark", hyperlinks=False)] if plan["text"] else []
    if parts and plan["items"]:
        parts.append(Text(""))
    steps = Table.grid(padding=(0, 1))
    steps.add_column(no_wrap=True)
    steps.add_column(no_wrap=True, justify="right")
    steps.add_column(overflow="fold")
    for number, item in enumerate(plan["items"], 1):
        mark, style, words = MARKS[item["status"]]
        steps.add_row(Text(mark, style=style), Text(f"{number}.", style=words), Text(item["text"], style=words))
    return Group(*parts, steps) if plan["items"] else Group(*parts)
