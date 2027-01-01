# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The dashboard's figures as text: sizes, rates, bars and graphs."""
from __future__ import annotations

from collections.abc import Sequence


def format_bytes(num: float | None) -> str:
    if num is None or num < 0:
        return "n/a"
    units = ("B", "KB", "MB", "GB", "TB")
    val = float(num)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TB"


def format_rate(bps: float | None) -> str:
    if bps is None or bps < 0:
        return "—"
    return f"{format_bytes(bps)}/s"


_SPARK_BLOCKS = "▁▂▃▄▅▆▇█"


def percent_bar(pct: float | None, width: int = 10) -> str:
    if pct is None:
        return ""
    clamped = max(0.0, min(100.0, pct))
    filled = int(round((clamped / 100.0) * width))
    return "[" + ("#" * filled) + ("-" * (width - filled)) + f"] {clamped:3.0f}%"


def sparkline(
    values: Sequence[float],
    width: int = 36,
    min_val: float = 0.0,
    max_val: float | None = 100.0,
) -> str:
    """Render a right-aligned Unicode block sparkline of recent samples."""
    width = max(4, width)
    if not values:
        return "·" * width
    recent = list(values)[-width:]
    hi = max_val if max_val is not None else max(max(recent), min_val + 1.0)
    span = max(1e-9, hi - min_val)
    chars: list[str] = []
    n_blocks = len(_SPARK_BLOCKS) - 1
    for v in recent:
        norm = max(0.0, min(1.0, (float(v) - min_val) / span))
        idx = int(round(norm * n_blocks))
        chars.append(_SPARK_BLOCKS[idx])
    pad = "·" * max(0, width - len(chars))
    return pad + "".join(chars)
