# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from rich.markdown import Markdown
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from modulus.core.resources.llm.prices import money
from modulus.core.resources.runtime.terminal.formatting import (
    ACCENT,
    _format_live_line,
    _segments_to_text,
    duration,
    tokens,
)

if TYPE_CHECKING:
    from modulus.core.resources.runtime.terminal.activity import Activity

@dataclass
class Running:
    """A step that's running, and what it's doing now."""
    flow: str
    step: str
    name: str
    is_agent: bool
    depth: int
    started: float
    tool: Optional[str] = None
    tool_args: str = ""
    tool_started: Optional[float] = None
    log: Optional[str] = None
    thinking: str = ""
    think_started: Optional[float] = None
    think_secs: Optional[float] = None
    text: str = ""
    turn: int = 0
    max_turns: int = 0
    context_used: int = 0
    output_tokens: int = 0
    # Dollars its own model calls cost (agents it hands tasks to count under their own steps)
    cost: float = 0.0


def _flush_partial(info: Dict[str, Any]) -> None:
    """Move a parallel task's streamed text into its history as lines."""
    text = info.get("partial", "")
    info["partial"] = ""
    info["history"].extend(ln for ln in text.splitlines() if ln.strip())


def _full_history(info: Dict[str, Any]) -> List[str]:
    """Every line a parallel task has produced so far, including text still streaming."""
    return list(info.get("history") or []) + [ln for ln in (info.get("partial") or "").splitlines() if ln.strip()]


def _parallel_outcome_parts(viewed_task: Dict[str, Any], p_activity: Optional["Activity"]) -> List[Any]:
    """Render a finished/stopped/errored parallel task's reply and footer identically to print_reply."""
    parts: List[Any] = []
    p_status = viewed_task.get("status", "running")
    p_elapsed = duration(float(viewed_task.get("elapsed", 0.0)))
    if p_status == "done":
        p_res = (viewed_task.get("result") or "").strip()
        parts.append(Text(""))
        grid = Table.grid(padding=(0, 1))
        grid.add_column(width=1, no_wrap=True)
        grid.add_column()
        grid.add_row(Text("⏺", style=f"bold {ACCENT}"), Markdown(p_res or "*(empty answer)*"))
        parts.append(grid)
    elif p_status == "stopped":
        p_err = (viewed_task.get("error") or "Stopped").strip()
        parts.append(Text.assemble(("⏺ ", "yellow"), (p_err, "bold yellow")))
    else:
        p_err = (viewed_task.get("error") or p_status).strip()
        parts.append(Text.assemble(("⏺ ", "red"), (p_err, "red")))
    footer = [p_elapsed]
    if p_activity is not None and hasattr(p_activity, "steps"):
        footer.append(f"{p_activity.steps} step{'s' if p_activity.steps != 1 else ''}")
        in_tok, out_tok, cost = p_activity.input_tokens, p_activity.output_tokens, p_activity.cost
    else:
        in_tok = int(viewed_task.get("input_tokens") or 0)
        out_tok = int(viewed_task.get("output_tokens") or 0)
        cost = float(viewed_task.get("cost") or 0.0)
    if in_tok:
        footer.append(f"{tokens(in_tok)} tokens sent")
    if out_tok:
        footer.append(f"{tokens(out_tok)} written")
    if cost:
        footer.append(money(cost))
    parts.append(Text("  " + " · ".join(footer), style="dim"))
    return parts
