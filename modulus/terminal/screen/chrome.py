# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What is drawn around the input box, from top to bottom: the queued messages, the box with the draft, the menu of
matching commands, the line of keys that apply, the task list and the /btw box. It's the same under a running reply
(Activity) and in an idle chat (ModulusTerminalApp).
"""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeAlias

from rich.console import Console, Group
from rich.panel import Panel
from rich.rule import Rule
from rich.text import Text

from modulus.core.resources.llm.prices import money
from modulus.terminal.screen.formatting import ACCENT, _match_slash_commands, _segments_to_text, clip, duration

if TYPE_CHECKING:
    from modulus.terminal.screen.textual_app import _TextualConsoleProxy
    from modulus.terminal.tasks.task import _TaskConsole

# The console may be a stand-in that forwards to a rich Console: a task's (it keeps the task's transcript) or
# the Textual app's
AnyConsole: TypeAlias = "Console | _TaskConsole | _TextualConsoleProxy"

# Supplies what's in the input box: (draft, queued), optionally followed by the selected queued message and a dict
# of the rest of the chrome's state (cursor, tasks, /btw ...)
InputBox = Callable[[], "tuple[str, list[str], *tuple[Any, ...]]"]

# How many queued messages, matching commands and tasks show at a time
QUEUED_ROWS = 3
COMMAND_ROWS = 6
TASK_ROWS = 5

# The mark of a task in the task list and its color, by the task's status; any other status has failed
TASK_MARKS = {"running": ("●", "cyan"), "waiting": ("?", "yellow"), "done": ("✓", "green"), "idle": ("○", "dim")}


def input_chrome(console: AnyConsole, box: tuple[Any, ...]) -> tuple[list[Any], dict[str, int] | None]:
    """The rows for an InputBox's `box`, and how much of the /btw box scrolls (see `_btw_box`), if it does."""
    draft, queued = box[0], box[1]
    selected = box[2] if len(box) > 2 else None
    meta = box[3] if len(box) > 3 and isinstance(box[3], dict) else {}
    if selected is not None and not (0 <= selected < len(queued)):
        selected = None
    tasks = meta.get("tasks") or []
    parts = _queued_rows(console, queued, selected)
    parts += _draft_rows(draft, queued, selected, meta)
    if meta.get("history_pos") is None and selected is None and not meta.get("slash_dismissed", False):
        parts += _command_rows(console, draft, int(meta.get("slash_idx", 0)))
    mode = meta.get("mode")
    room = max(console.width - (len(mode) + 3 if mode else 0), 10)
    parts.append(hint_line(clip(_keys_hint(queued, selected, tasks, meta.get("selected_task")), room), mode))
    if tasks:
        parts += _task_rows(console, tasks, meta.get("selected_task"), meta.get("focused_task"))
    if not meta.get("btw"):
        return parts, None
    panel, layout = _btw_box(console, meta["btw"], parts)
    return [*parts, panel], layout


def hint_line(hint: str, mode: str | None) -> Text:
    """The line under the input box: the chat's mode, when its flow declares one, then the keys that apply."""
    return Text.assemble((mode, "bold"), (f" · {hint.strip()}", "dim")) if mode else Text(hint, style="dim")


def _window(count: int, chosen: int | None, rows: int) -> tuple[int, int]:
    """Which part of a list to show in `rows` rows, as (start, end): the beginning, or what's around the chosen one."""
    start = 0 if chosen is None or count <= rows else max(0, min(chosen - rows // 2, count - rows))
    return start, min(count, start + rows)


def _queued_rows(console: AnyConsole, queued: list[str], selected: int | None) -> list[Any]:
    rows: list[Any] = []
    start, end = _window(len(queued), selected, QUEUED_ROWS)
    if start > 0:
        rows.append(Text(f"  … {start} earlier queued", style="dim"))
    for idx in range(start, end):
        clipped = clip(queued[idx].replace("\n", " "), max(console.width - 12, 10))
        if idx == selected:
            rows.append(Text.assemble(("▸ queued: ", f"bold {ACCENT}"), (clipped, "")))
        else:
            rows.append(Text.assemble(("  queued: ", "dim bold"), (clipped, "dim")))
    if end < len(queued):
        rows.append(Text(f"  … and {len(queued) - end} more queued", style="dim"))
    return rows


def _draft_rows(draft: str, queued: list[str], selected: int | None, meta: dict[str, Any]) -> list[Any]:
    """The draft between two lines, with its cursor, or its selection highlighted (the cursor is at one end of that)."""
    cursor = max(0, min(int(meta.get("cursor", len(draft))), len(draft)))
    history_pos, span = meta.get("history_pos"), meta.get("selection")
    label = (f"edit [{selected + 1}/{len(queued)}]> ", f"bold {ACCENT}") if selected is not None else ("> ", "bold")
    if span or cursor < len(draft):
        start, end = (max(0, span[0]), min(len(draft), span[1])) if span else (cursor, cursor + 1)
        line = Text.assemble(label, (draft[:start], ""), (draft[start:end], "reverse"), (draft[end:], ""))
    else:
        line = Text.assemble(label, (draft, ""), ("█", "dim"))
    top = Rule(style="dim") if history_pos is None else Rule(title=f"History {history_pos[0]}/{history_pos[1]}", style="dim")
    return [top, line, Rule(style="dim")]


def _command_rows(console: AnyConsole, draft: str, chosen: int) -> list[Any]:
    """The commands that match the draft, with the part that matches in bold."""
    rows: list[Any] = []
    matches = _match_slash_commands(draft)
    for idx, (command, what, start, end) in enumerate(matches[:COMMAND_ROWS]):
        row = Text.assemble(("  ▸ ", f"bold {ACCENT}") if idx == chosen % len(matches) else ("    ", "dim"),
                            command[:start], (command[start:end], "bold"), command[end:])
        if what:
            row.append("  " + clip(what, max(console.width - 28, 10)), style="dim")
        rows.append(row)
    return rows


def _keys_hint(queued: list[str], selected: int | None, tasks: list[dict[str, Any]], selected_task: int | None) -> str:
    """The keys that do something now."""
    if selected is not None:
        return "  enter saves · ↑/↓ select · ctrl/alt+↑/↓ reorder · esc cancel"
    if selected_task is not None:
        return "  ↑/↓ select task · enter focus · x stop · d dismiss · esc back"
    if queued:
        return "  enter queues message · ↑/↓ edit queued · ctrl+o sends now · ctrl+c stops"
    if tasks:
        return "  enter queues message · alt+←/→ switch task · ↓ tasks · ctrl+o sends now · ctrl+c stops"
    return "  enter queues message · ctrl+o sends now · ctrl+c stops reply"


def _task_rows(console: AnyConsole, tasks: list[dict[str, Any]], selected: int | None, focused: int | None) -> list[Any]:
    rows: list[Any] = [Text("  tasks:", style="dim")]
    chosen = next((i for i, t in enumerate(tasks) if t.get("id") == selected), None)
    start, end = _window(len(tasks), chosen, TASK_ROWS)
    if start > 0:
        rows.append(Text(f"    … {start} earlier", style="dim"))
    rows += [_task_row(t, max(console.width - 36, 10), t.get("id") == selected,
                       bool(t.get("focused")) or t.get("id") == focused) for t in tasks[start:end]]
    if end < len(tasks):
        rows.append(Text(f"    … and {len(tasks) - end} more", style="dim"))
    return rows


def _task_row(t: dict[str, Any], room: int, selected: bool, focused: bool) -> Text:
    """One task: its mark and number, how it's going, what it's about, and whether it's the one that's shown."""
    status = t.get("status", "idle")
    mark, style = TASK_MARKS.get(status, ("✕", "red"))
    row = Text()
    row.append("  ▸ " if selected else "    ", style=f"bold {ACCENT}" if selected else "dim")
    row.append(f"{mark} ", style=style)
    row.append(f"#{t.get('id')} ", style=f"bold {ACCENT}" if selected else "bold")
    if status == "idle":
        state = "idle"
    elif status == "waiting":
        state = "needs approval"
    else:
        state = status if t.get("elapsed") is None else f"{status} {duration(float(t['elapsed']))}"
        if status == "running" and t.get("doing"):
            state += f" · {t['doing']}"
        elif status != "running" and t.get("cost"):
            # What a finished task cost stays in its row, since its answer's footer scrolls away
            state += f" · {money(float(t['cost']))}"
    row.append(f"[{state}] ", style=style)
    label = (t.get("title") or t.get("prompt") or "").replace("\n", " ")
    if label:
        row.append(clip(label, room), style="" if selected else "dim")
    if focused:
        row.append(" [focused]", style=f"bold {ACCENT}")
    return row


def _btw_box(console: AnyConsole, btw: dict[str, Any], above: list[Any]) -> tuple[Panel, dict[str, int] | None]:
    """
    The box with a /btw question's answer, as high as fits under the rows `above` it. For an answer that doesn't fit,
    also its layout for the app's wheel and keys: how many lines it has, and how many lines and rows the box shows.
    """
    status = btw.get("status", "running")
    title = f"[btw] {clip(btw.get('question', ''), max(console.width - 24, 10))}"
    subtitle, layout = "esc to dismiss", None
    if status == "running":
        title += " (running)"
        body: Any = Text("Thinking…", style="dim")
    else:
        title += f" ({duration(float(btw.get('elapsed', 0.0)))})"
        answer = (btw.get("answer") or "").strip() or ("(no output)" if status == "done" else "failed")
        lines = console.render_lines(Text(answer), console.options.update(width=max(console.width - 6, 20)), pad=False)
        total, most = len(lines), _btw_lines(console, above)
        if total > most:
            top = max(0, min(int(btw.get("scroll", 0)), total - most))
            lines = lines[top:top + most]
            subtitle = f"lines {top + 1}-{top + len(lines)} of {total} · wheel or shift+↑/↓ to scroll · esc to dismiss"
            layout = {"total": total, "window": most, "rows": most + 2}
        body = Group(*(_segments_to_text(line) for line in lines)) if lines else Text("")
    border = {"running": "cyan", "done": "green"}.get(status, "red")
    return Panel(body, title=title, subtitle=subtitle, border_style=border, padding=(0, 1)), layout


def _btw_lines(console: AnyConsole, above: list[Any]) -> int:
    """How many lines of an answer the /btw box has room for."""
    rows_above = len(console.render_lines(Group(*above), console.options.update(width=console.width), pad=False))
    # The dock is capped at 85% of the screen (#bottom-dock) and leaves three rows to the transcript, so the box must
    # fit in that or its bottom border and subtitle are clipped
    dock_rows = min(console.height - 3, int(console.height * 0.85))
    return max(2, min(20, dock_rows - rows_above - 2))
