# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import math
from collections.abc import Sequence
from typing import Any

from modulus.core.pdf.writer import (
    BLACK,
    BLUE,
    BOLD,
    GREY,
    LINE,
    NAVY,
    PALETTE,
    REGULAR,
    WHITE,
    ZEBRA,
    Page,
    clean,
    text_width,
    wrap,
)

# ----------------------------
# Figures
# ----------------------------

class Figure:
    height = 200.0

    def draw(self, page: Page, x: float, y: float, w: float) -> None:
        raise NotImplementedError


def _box(page, x, y, w, h, title, detail="", color=BLUE, title_size=8.5):
    page.rect(x, y, w, h, fill=WHITE, stroke=color, width=1.1)
    page.rect(x, y, w, 15, fill=color)
    title_lines = wrap(title, w - 8, BOLD, title_size)[:1]
    page.text_center(x + w / 2, y + 10.5, title_lines[0], BOLD, title_size, WHITE)
    for i, line in enumerate(wrap(detail, w - 8, REGULAR, 7)[: max(0, int((h - 19) // 8.5))]):
        page.text_center(x + w / 2, y + 25 + i * 8.5, line, REGULAR, 7, BLACK)


def _edge_point(cx, cy, w, h, tx, ty):
    """Where the line from a box's centre towards (tx, ty) leaves the box."""
    dx, dy = tx - cx, ty - cy
    if dx == 0 and dy == 0:
        return cx, cy
    scale = min((w / 2) / abs(dx) if dx else float("inf"), (h / 2) / abs(dy) if dy else float("inf"))
    return cx + dx * scale, cy + dy * scale


class BlockDiagram(Figure):
    """Blocks around a central one (the part being integrated), with labelled links between them."""

    def __init__(self, blocks: Sequence[dict[str, str]], links: Sequence[dict[str, str]], center: str | None = None):
        self.blocks = [b for b in blocks if b.get("id")][:12]
        self.links = links
        self.center = center or (self.blocks[0]["id"] if self.blocks else None)
        self.height = 330.0

    def draw(self, page, x, y, w):
        page.rect(x, y, w, self.height, fill=(0.985, 0.988, 0.995), stroke=LINE)
        bw, bh = 118.0, 56.0
        others = [b for b in self.blocks if b["id"] != self.center]
        positions = {}
        cx, cy = x + w / 2, y + self.height / 2
        positions[self.center] = (cx, cy)
        rx, ry = w / 2 - bw / 2 - 14, self.height / 2 - bh / 2 - 14
        for i, block in enumerate(others):
            angle = -math.pi / 2 + 2 * math.pi * i / max(1, len(others))
            positions[block["id"]] = (cx + rx * math.cos(angle), cy + ry * math.sin(angle))
        for link in self.links:
            a, b = positions.get(link.get("from")), positions.get(link.get("to"))
            if not a or not b:
                continue
            x1, y1 = _edge_point(a[0], a[1], bw + (24 if link.get("from") == self.center else 0), bh, b[0], b[1])
            x2, y2 = _edge_point(b[0], b[1], bw + (24 if link.get("to") == self.center else 0), bh, a[0], a[1])
            page.arrow(x1, y1, x2, y2, GREY, 0.9)
            label = clean(link.get("label", ""))[:28]
            if label:
                lw = text_width(label, REGULAR, 6.5) + 6
                mx, my = (x1 + x2) / 2, (y1 + y2) / 2
                page.rect(mx - lw / 2, my - 6, lw, 10, fill=WHITE)
                page.text_center(mx, my + 1.5, label, REGULAR, 6.5, GREY)
        for i, block in enumerate(self.blocks):
            px, py = positions[block["id"]]
            wide = 24 if block["id"] == self.center else 0
            color = NAVY if block["id"] == self.center else PALETTE[i % len(PALETTE)]
            _box(page, px - (bw + wide) / 2, py - bh / 2, bw + wide, bh, block.get("label", block["id"]),
                 block.get("detail", ""), color)


class Tree(Figure):
    """A tree drawn left to right, like a power tree: each node names its parent."""

    def __init__(self, nodes: Sequence[dict[str, str]]):
        self.nodes = [n for n in nodes if n.get("id")][:16]
        ids = {n["id"] for n in self.nodes}
        self.children: dict[str | None, list[dict[str, str]]] = {}
        for node in self.nodes:
            parent = node.get("parent") if node.get("parent") in ids else None
            self.children.setdefault(parent, []).append(node)
        self.leaves = max(1, self._count(None))
        self.depth = self._depth(None)
        self.height = max(120.0, 22 + self.leaves * 50.0)

    def _count(self, parent, seen=None) -> int:
        seen = seen or set()
        kids = [k for k in self.children.get(parent, []) if k["id"] not in seen]
        if parent is not None and not kids:
            return 1
        seen |= {k["id"] for k in kids}
        return sum(self._count(k["id"], seen) for k in kids) or 1

    def _depth(self, parent, level=0, seen=None) -> int:
        seen = seen or set()
        kids = [k for k in self.children.get(parent, []) if k["id"] not in seen]
        seen |= {k["id"] for k in kids}
        return max([level] + [self._depth(k["id"], level + 1, seen) for k in kids])

    def draw(self, page, x, y, w):
        page.rect(x, y, w, self.height, fill=(0.985, 0.988, 0.995), stroke=LINE)
        columns = max(1, self.depth)
        bw = min(140.0, (w - 20) / columns - 26)
        bh = 40.0
        step = (w - 20 - bw) / max(1, columns - 1) if columns > 1 else 0
        slot = [y + 11]
        placed: dict[str, tuple[float, float]] = {}

        def place(parent, level, seen):
            kids = [k for k in self.children.get(parent, []) if k["id"] not in seen]
            seen |= {k["id"] for k in kids}
            spans = []
            for kid in kids:
                top = slot[0]
                place(kid["id"], level + 1, seen)
                if slot[0] == top:
                    slot[0] += 50
                mid = (top + slot[0]) / 2
                placed[kid["id"]] = (x + 10 + (level * step), mid - bh / 2 - 4)
                spans.append(kid)
            return spans

        place(None, 0, set())
        for node in self.nodes:
            parent = node.get("parent")
            if node["id"] in placed and parent in placed:
                (px, py), (cx, cy) = placed[parent], placed[node["id"]]
                elbow = px + bw + (cx - px - bw) / 2
                page.line(px + bw, py + bh / 2, elbow, py + bh / 2, GREY, 0.9)
                page.line(elbow, py + bh / 2, elbow, cy + bh / 2, GREY, 0.9)
                page.arrow(elbow, cy + bh / 2, cx, cy + bh / 2, GREY, 0.9)
        for i, node in enumerate(self.nodes):
            if node["id"] in placed:
                bx, by = placed[node["id"]]
                _box(page, bx, by, bw, bh, node.get("label", node["id"]), node.get("detail", ""),
                     NAVY if not node.get("parent") else PALETTE[i % len(PALETTE)])


class BarChart(Figure):
    """Horizontal bars with their values, and an optional limit line (a regulator's rating, a maximum)."""

    def __init__(self, items: Sequence[tuple[str, float]], unit: str = "", limit: float | None = None,
                 limit_label: str = ""):
        self.items = [(clean(label)[:34], float(value)) for label, value in items][:14]
        self.unit, self.limit, self.limit_label = unit, limit, limit_label
        self.height = 40.0 + 22 * max(1, len(self.items))

    def draw(self, page, x, y, w):
        page.rect(x, y, w, self.height, fill=(0.985, 0.988, 0.995), stroke=LINE)
        label_w = 150.0
        chart_x, chart_w = x + label_w + 10, w - label_w - 70
        top = max([v for _, v in self.items] + [self.limit or 0, 1e-9])
        for i, (label, value) in enumerate(self.items):
            by = y + 14 + i * 22
            page.text_right(chart_x - 8, by + 11, label, REGULAR, 8, BLACK)
            bar = chart_w * max(0.0, value) / top
            page.rect(chart_x, by + 2, max(bar, 0.5), 13, fill=PALETTE[i % len(PALETTE)])
            page.text(chart_x + bar + 5, by + 11.5, f"{value:,.4g} {self.unit}".strip(), BOLD, 7.5, BLACK)
        if self.limit:
            lx = chart_x + chart_w * self.limit / top
            page.line(lx, y + 8, lx, y + self.height - 18, (0.75, 0.15, 0.15), 1.1, dash=(3, 2))
            page.text_center(lx, y + self.height - 7, f"{self.limit_label} {self.limit:,.4g} {self.unit}".strip(),
                             BOLD, 7, (0.75, 0.15, 0.15))


class Stackup(Figure):
    """A PCB's layers, top to bottom, with what each one is for."""

    COLORS = {"copper": (0.80, 0.50, 0.20), "signal": (0.80, 0.50, 0.20), "plane": (0.65, 0.40, 0.15),
              "ground": (0.65, 0.40, 0.15), "power": (0.75, 0.45, 0.18), "prepreg": (0.55, 0.70, 0.45),
              "core": (0.45, 0.62, 0.38), "dielectric": (0.55, 0.70, 0.45), "mask": (0.20, 0.50, 0.30)}

    def __init__(self, layers: Sequence[dict[str, Any]]):
        self.layers = list(layers)[:14]
        self.height = 24.0 + sum(18 if self._is_copper(layer) else 24 for layer in self.layers)

    def _is_copper(self, layer):
        return str(layer.get("kind", "")).lower() in ("copper", "signal", "plane", "ground", "power")

    def draw(self, page, x, y, w):
        cy = y + 12
        for layer in self.layers:
            kind = str(layer.get("kind", "dielectric")).lower()
            h = 18 if self._is_copper(layer) else 24
            color = self.COLORS.get(kind, (0.7, 0.7, 0.7))
            page.rect(x + 10, cy, w * 0.42, h - 2, fill=color)
            page.text(x + 16, cy + h / 2 + 2, clean(layer.get("name", ""))[:40], BOLD, 7.5, WHITE)
            page.text(x + w * 0.42 + 20, cy + h / 2 + 2, clean(layer.get("detail", ""))[:90], REGULAR, 7.5, BLACK)
            cy += h


class Gantt(Figure):
    """Tasks on a week scale. Each starts when the tasks it depends on are done."""

    def __init__(self, tasks: Sequence[dict[str, Any]]):
        self.tasks = schedule(tasks)[:24]
        self.weeks = max([t["start"] + t["weeks"] for t in self.tasks] + [1])
        self.height = 34.0 + 15 * max(1, len(self.tasks))

    def draw(self, page, x, y, w):
        label_w = 170.0
        chart_x, chart_w = x + label_w, w - label_w - 6
        unit = chart_w / self.weeks
        step = max(1, int(math.ceil(self.weeks / 20)))
        for week in range(0, int(math.ceil(self.weeks)) + 1, step):
            gx = chart_x + week * unit
            page.line(gx, y + 14, gx, y + self.height - 4, (0.88, 0.89, 0.91), 0.5)
            page.text_center(gx, y + 10, f"W{week}", REGULAR, 6.5, GREY)
        phases = list(dict.fromkeys(t.get("phase", "") for t in self.tasks))
        for i, task in enumerate(self.tasks):
            ty = y + 18 + i * 15
            if i % 2 == 0:
                page.rect(x, ty, w, 15, fill=ZEBRA)
            page.text(x + 4, ty + 10.5, clean(f"{task['id']}  {task['name']}")[:42], REGULAR, 7, BLACK)
            color = PALETTE[phases.index(task.get("phase", "")) % len(PALETTE)]
            page.rect(chart_x + task["start"] * unit, ty + 3, max(task["weeks"] * unit, 2), 9, fill=color)


def schedule(tasks: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tasks with a `start` week: after every task they depend on (unknown dependencies are ignored)."""
    by_id = {str(t.get("id")): dict(t) for t in tasks if t.get("id") is not None}
    done: dict[str, float] = {}

    def start_of(task_id, seen=()):
        task = by_id[task_id]
        if task_id in done:
            return task["start"]
        depends = [str(d) for d in (task.get("depends") or []) if str(d) in by_id and str(d) not in seen]
        try:
            weeks = max(0.1, float(task.get("weeks") or 1))
        except (TypeError, ValueError):
            weeks = 1.0
        task["weeks"] = weeks
        task["start"] = max([start_of(d, seen + (task_id,)) + by_id[d]["weeks"] for d in depends] + [0.0])
        done[task_id] = task["start"]
        return task["start"]

    for task_id in by_id:
        start_of(task_id)
    return sorted(by_id.values(), key=lambda t: (t["start"], str(t["id"])))

