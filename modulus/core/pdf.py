# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
PDF reports without any library: a cover page, numbered sections that start on new pages, a table of
contents, paragraphs (with **bold**), lists, tables that continue across pages, notes, and vector
figures (block diagrams, trees, bar charts, stack-ups, Gantt charts), with a header and "Page N of M".

    report = Report("Design", subtitle="...", meta={"Document No.": "X-1", "Revision": "A"})
    report.heading(1, "Scope")
    report.markdown("Some **text**.\\n\\n- a point\\n\\n| a | b |\\n|---|---|\\n| 1 | 2 |")
    report.figure(BarChart([("MCU", 120), ("GNSS", 600)], unit="mW"), "Power by load")
    report.save("design.pdf")

Text uses the PDF's built-in Helvetica and Courier, so characters outside Windows-1252 are replaced
(Ω becomes "Ohm", ≤ becomes "<=").
"""
import datetime
import math
import re
import zlib
from typing import Any, Dict, List, Optional, Sequence, Tuple

PAGE_W, PAGE_H = 612.0, 792.0          # US Letter, in points
MARGIN_X, MARGIN_TOP, MARGIN_BOTTOM = 54.0, 72.0, 60.0
BODY_W = PAGE_W - 2 * MARGIN_X

NAVY = (0.12, 0.23, 0.37)
BLUE = (0.20, 0.42, 0.66)
LIGHT = (0.92, 0.95, 0.98)
ZEBRA = (0.97, 0.97, 0.98)
GREY = (0.45, 0.47, 0.50)
LINE = (0.75, 0.78, 0.82)
BLACK = (0.10, 0.10, 0.12)
WHITE = (1, 1, 1)
NOTE = {"note": ((0.91, 0.95, 1.0), BLUE), "warning": ((1.0, 0.96, 0.88), (0.80, 0.50, 0.05)),
        "risk": ((1.0, 0.92, 0.92), (0.75, 0.15, 0.15)), "ok": ((0.91, 0.97, 0.92), (0.15, 0.55, 0.25))}
PALETTE = [(0.20, 0.42, 0.66), (0.85, 0.47, 0.20), (0.25, 0.60, 0.40), (0.55, 0.35, 0.65),
           (0.75, 0.25, 0.30), (0.20, 0.60, 0.65), (0.60, 0.55, 0.20), (0.40, 0.40, 0.45)]

# Character widths (per 1000 units of font size) of the standard fonts, for ASCII
_HELVETICA = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556,
              556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611, 778,
              722, 278, 500, 667, 556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278,
              278, 278, 469, 556, 333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
              556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584]
_HELVETICA_BOLD = [278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556,
                   556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611, 975, 722, 722, 722, 722, 667, 611,
                   778, 722, 278, 556, 722, 611, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611,
                   333, 278, 333, 584, 556, 333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889,
                   611, 611, 611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584]
FONTS = {"F1": "Helvetica", "F2": "Helvetica-Bold", "F3": "Helvetica-Oblique", "F4": "Courier"}
REGULAR, BOLD, ITALIC, MONO = "F1", "F2", "F3", "F4"

REPLACEMENTS = {"Ω": " Ohm", "≤": "<=", "≥": ">=", "→": "->", "←": "<-", "≈": "~", "×": "x", "√": "sqrt",
                "Δ": "delta ", "α": "alpha", "β": "beta", "θ": "theta", "λ": "lambda", "π": "pi", "σ": "sigma",
                "ε": "e", "∑": "sum", "∞": "inf", "≠": "!=", "⎿": "", "\t": "    ", " ": " ", " ": " ",
                " ": " ", "​": "", "✓": "OK", "✗": "X", "⚠": "!", "●": "•", "▪": "•"}


def clean(text: Any) -> str:
    """Text the standard fonts can show: Windows-1252, with common symbols spelled out."""
    text = str(text)
    for char, replacement in REPLACEMENTS.items():
        text = text.replace(char, replacement)
    return text.encode("cp1252", errors="replace").decode("cp1252")


def text_width(text: str, font: str = REGULAR, size: float = 10) -> float:
    if font == MONO:
        return 0.6 * size * len(text)
    table = _HELVETICA_BOLD if font == BOLD else _HELVETICA
    total = 0
    for ch in text:
        code = ord(ch)
        total += table[code - 32] if 32 <= code < 127 else 556
    return total * size / 1000


def _literal(text: str) -> str:
    data = clean(text).encode("cp1252", errors="replace")
    out = []
    for byte in data:
        ch = chr(byte)
        if ch in "\\()":
            out.append("\\" + ch)
        elif byte < 32 or byte > 126:
            out.append("\\%03o" % byte)
        else:
            out.append(ch)
    return "(" + "".join(out) + ")"


def _rgb(color, stroke=False) -> str:
    return "%.3f %.3f %.3f %s" % (*color, "RG" if stroke else "rg")


class Page:
    """One page's drawing operators. y is measured from the top of the page, like the layout."""

    def __init__(self):
        self.ops: List[str] = []

    def text(self, x, y, text, font=REGULAR, size=10, color=BLACK):
        """Text whose baseline is at y."""
        self.ops.append(f"BT /{font} {size:.2f} Tf {_rgb(color)} {x:.2f} {PAGE_H - y:.2f} Td {_literal(text)} Tj ET")

    def text_right(self, x_right, y, text, font=REGULAR, size=10, color=BLACK):
        self.text(x_right - text_width(clean(text), font, size), y, text, font, size, color)

    def text_center(self, x_center, y, text, font=REGULAR, size=10, color=BLACK):
        self.text(x_center - text_width(clean(text), font, size) / 2, y, text, font, size, color)

    def rect(self, x, y, w, h, fill=None, stroke=None, width=0.6):
        ops = [f"{width:.2f} w"]
        if fill:
            ops.append(_rgb(fill))
        if stroke:
            ops.append(_rgb(stroke, True))
        ops.append(f"{x:.2f} {PAGE_H - y - h:.2f} {w:.2f} {h:.2f} re {'B' if fill and stroke else 'f' if fill else 'S'}")
        self.ops.append("q " + " ".join(ops) + " Q")

    def line(self, x1, y1, x2, y2, color=LINE, width=0.6, dash=None):
        dash_op = f"[{dash[0]} {dash[1]}] 0 d " if dash else ""
        self.ops.append(f"q {width:.2f} w {dash_op}{_rgb(color, True)} {x1:.2f} {PAGE_H - y1:.2f} m "
                        f"{x2:.2f} {PAGE_H - y2:.2f} l S Q")

    def arrow(self, x1, y1, x2, y2, color=GREY, width=0.9, size=5.5):
        self.line(x1, y1, x2, y2, color, width)
        angle = math.atan2(y2 - y1, x2 - x1)
        left = (x2 - size * math.cos(angle - 0.4), y2 - size * math.sin(angle - 0.4))
        right = (x2 - size * math.cos(angle + 0.4), y2 - size * math.sin(angle + 0.4))
        self.ops.append(f"q {_rgb(color)} {x2:.2f} {PAGE_H - y2:.2f} m {left[0]:.2f} {PAGE_H - left[1]:.2f} l "
                        f"{right[0]:.2f} {PAGE_H - right[1]:.2f} l f Q")


def wrap(text: str, width: float, font=REGULAR, size=10) -> List[str]:
    """Lines of `text` that fit in `width` (long words are broken)."""
    lines: List[str] = []
    for paragraph in clean(text).split("\n"):
        words, line = paragraph.split(" "), ""
        for word in words:
            candidate = word if not line else line + " " + word
            if text_width(candidate, font, size) <= width:
                line = candidate
                continue
            if line:
                lines.append(line)
            while text_width(word, font, size) > width and len(word) > 1:
                cut = len(word)
                while cut > 1 and text_width(word[:cut], font, size) > width:
                    cut -= 1
                lines.append(word[:cut])
                word = word[cut:]
            line = word
        lines.append(line)
    return lines


def _rich_words(text: str) -> List[Tuple[str, str]]:
    """Words with their font: **bold**, *italic* and `code` in a line of text."""
    words = []
    for part in re.split(r"(\*\*[^*]+\*\*|`[^`]+`|(?<![*\w])\*[^*\s][^*]*\*(?![*\w]))", clean(text)):
        if not part:
            continue
        if part.startswith("**") and part.endswith("**"):
            font, part = BOLD, part[2:-2]
        elif part.startswith("`") and part.endswith("`"):
            font, part = MONO, part[1:-1]
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            font, part = ITALIC, part[1:-1]
        else:
            font = REGULAR
        pieces = part.split(" ")
        for i, piece in enumerate(pieces):
            words.append((piece, font, i < len(pieces) - 1 or part.endswith(" ")))
    return words


def wrap_rich(text: str, width: float, size=10) -> List[List[Tuple[str, str]]]:
    """Lines of (text, font) runs, wrapped to `width`."""
    lines: List[List[Tuple[str, str]]] = []
    for paragraph in str(text).split("\n"):
        line: List[Tuple[str, str]] = []
        used = 0.0
        for word, font, space_after in _rich_words(paragraph):
            if not word:
                continue
            w = text_width(word, font, size)
            space = text_width(" ", REGULAR, size) if line else 0
            if line and used + space + w > width:
                lines.append(line)
                line, used, space = [], 0.0, 0
            line.append((("" if not line else " ") + word, font))
            used += space + w
        lines.append(line)
    return lines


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

    def __init__(self, blocks: Sequence[Dict[str, str]], links: Sequence[Dict[str, str]], center: Optional[str] = None):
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

    def __init__(self, nodes: Sequence[Dict[str, str]]):
        self.nodes = [n for n in nodes if n.get("id")][:16]
        ids = {n["id"] for n in self.nodes}
        self.children: Dict[Optional[str], List[Dict[str, str]]] = {}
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
        placed: Dict[str, Tuple[float, float]] = {}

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

    def __init__(self, items: Sequence[Tuple[str, float]], unit: str = "", limit: Optional[float] = None,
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

    def __init__(self, layers: Sequence[Dict[str, Any]]):
        self.layers = list(layers)[:14]
        self.height = 24.0 + sum(18 if self._is_copper(l) else 24 for l in self.layers)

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

    def __init__(self, tasks: Sequence[Dict[str, Any]]):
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


def schedule(tasks: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Tasks with a `start` week: after every task they depend on (unknown dependencies are ignored)."""
    by_id = {str(t.get("id")): dict(t) for t in tasks if t.get("id") is not None}
    done: Dict[str, float] = {}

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


# ----------------------------
# The report
# ----------------------------

class Report:
    def __init__(self, title: str, subtitle: str = "", meta: Optional[Dict[str, str]] = None,
                 approvals: Sequence[str] = ("Prepared by", "Reviewed by", "Approved by"),
                 notice: str = "", footer: str = ""):
        self.title, self.subtitle = title, subtitle
        self.meta = meta or {}
        self.approvals = approvals
        self.notice = notice
        self.footer = footer
        self.items: List[Tuple] = []

    # -- content --

    def heading(self, level: int, text: str):
        self.items.append(("heading", max(1, min(3, level)), text))

    def paragraph(self, text: str, size: float = 9.5):
        self.items.append(("para", text, size))

    def bullets(self, items: Sequence[str], numbered: bool = False):
        self.items.append(("bullets", list(items), numbered))

    def table(self, header: Sequence[str], rows: Sequence[Sequence[Any]], widths: Optional[Sequence[float]] = None,
              size: float = 7.5):
        self.items.append(("table", list(header), [list(r) for r in rows], widths, size))

    def note(self, title: str, text: str, kind: str = "note"):
        self.items.append(("note", kind, title, text))

    def figure(self, figure: Figure, caption: str):
        self.items.append(("figure", figure, caption))

    def code(self, text: str):
        self.items.append(("code", text))

    def page_break(self):
        self.items.append(("break",))

    def markdown(self, text: str, base_level: int = 2):
        """Add Markdown: #-headings (from base_level), paragraphs, - and 1. lists, | tables |, > notes, ``` code."""
        lines = str(text or "").replace("\r", "").split("\n")
        i = 0
        para: List[str] = []

        def flush():
            if para:
                self.paragraph(" ".join(p.strip() for p in para))
                para.clear()

        while i < len(lines):
            line = lines[i].rstrip()
            stripped = line.strip()
            if not stripped:
                flush(); i += 1
                continue
            if stripped.startswith("```"):
                flush()
                block = []
                i += 1
                while i < len(lines) and not lines[i].strip().startswith("```"):
                    block.append(lines[i]); i += 1
                if not block or not re.match(r"^\s*[\[{]", block[0]):   # JSON for figures isn't shown
                    self.code("\n".join(block))
                i += 1
                continue
            heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
            if heading:
                flush()
                self.heading(min(3, base_level + len(heading.group(1)) - 1), heading.group(2).strip("# "))
                i += 1
                continue
            if stripped.startswith("|"):
                flush()
                rows = []
                while i < len(lines) and lines[i].strip().startswith("|"):
                    cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                    if not all(re.fullmatch(r":?-{2,}:?", c) or not c for c in cells):
                        rows.append(cells)
                    i += 1
                if rows:
                    width = max(len(r) for r in rows)
                    rows = [r + [""] * (width - len(r)) for r in rows]
                    self.table(rows[0], rows[1:])
                continue
            if re.match(r"^([-*•]|\d+[.)])\s+", stripped):
                flush()
                numbered = bool(re.match(r"^\d+[.)]", stripped))
                entries = []
                while i < len(lines) and (re.match(r"^\s*([-*•]|\d+[.)])\s+", lines[i]) or
                                          (lines[i].startswith("  ") and lines[i].strip() and entries)):
                    item = re.sub(r"^\s*([-*•]|\d+[.)])\s+", "", lines[i])
                    if re.match(r"^\s*([-*•]|\d+[.)])\s+", lines[i]):
                        entries.append(item.strip())
                    else:
                        entries[-1] += " " + item.strip()
                    i += 1
                self.bullets(entries, numbered)
                continue
            if stripped.startswith(">"):
                flush()
                quote = []
                while i < len(lines) and lines[i].strip().startswith(">"):
                    quote.append(lines[i].strip().lstrip("> ").strip()); i += 1
                self.note("Note", " ".join(quote))
                continue
            para.append(stripped)
            i += 1
        flush()

    # -- layout --

    def save(self, path: str) -> int:
        """Write the PDF. Returns its number of pages."""
        # Two passes: the first finds the page of each heading, for the table of contents
        first = _Layout(self, toc_pages=None)
        second = _Layout(self, toc_pages=first.heading_pages)
        data = second.pdf()
        with open(path, "wb") as f:
            f.write(data)
        return len(second.pages)


class _Layout:
    def __init__(self, report: Report, toc_pages: Optional[Dict[int, int]]):
        self.report = report
        self.pages: List[Page] = []
        self.heading_pages: Dict[int, int] = {}
        self.toc_pages = toc_pages
        self.y = 0.0
        self.figure_number = 0
        self.table_number = 0
        self.headings: List[Tuple[int, str, str]] = []
        self._number = [0, 0, 0]
        for item in report.items:
            if item[0] == "heading":
                self.headings.append((item[1], self._numbered(item[1]), item[2]))
        self._number = [0, 0, 0]
        self._cover()
        self._toc()
        for index, item in enumerate(report.items):
            getattr(self, "_" + item[0])(index, *item[1:])
        self._decorate()

    def _numbered(self, level: int) -> str:
        self._number[level - 1] += 1
        for deeper in range(level, 3):
            self._number[deeper] = 0
        return ".".join(str(n) for n in self._number[:level])

    def new_page(self):
        self.pages.append(Page())
        self.y = MARGIN_TOP

    @property
    def page(self) -> Page:
        return self.pages[-1]

    def room(self, height: float) -> None:
        if self.y + height > PAGE_H - MARGIN_BOTTOM:
            self.new_page()

    # -- cover and contents --

    def _cover(self):
        r = self.report
        self.new_page()
        p = self.page
        p.rect(0, 0, PAGE_W, 150, fill=NAVY)
        p.rect(0, 150, PAGE_W, 5, fill=BLUE)
        p.text(MARGIN_X, 60, r.meta.get("Organization", "ENGINEERING DESIGN DOCUMENT").upper(), BOLD, 9, (0.75, 0.82, 0.92))
        for i, line in enumerate(wrap(r.title, BODY_W, BOLD, 24)[:3]):
            p.text(MARGIN_X, 98 + i * 28, line, BOLD, 24, WHITE)
        y = 200
        for line in wrap(r.subtitle, BODY_W, REGULAR, 13)[:4]:
            p.text(MARGIN_X, y, line, REGULAR, 13, NAVY)
            y += 18
        y += 16
        rows = [(k, v) for k, v in r.meta.items() if k != "Organization"]
        for i, (key, value) in enumerate(rows):
            p.rect(MARGIN_X, y, BODY_W, 20, fill=ZEBRA if i % 2 == 0 else WHITE)
            p.text(MARGIN_X + 8, y + 13.5, key, BOLD, 9, NAVY)
            p.text(MARGIN_X + 150, y + 13.5, clean(value)[:80], REGULAR, 9, BLACK)
            y += 20
        p.line(MARGIN_X, y, MARGIN_X + BODY_W, y, LINE)
        y += 28
        p.text(MARGIN_X, y, "APPROVALS", BOLD, 9, NAVY)
        y += 8
        columns = [("Role", 130), ("Name", 150), ("Signature", 140), ("Date", BODY_W - 420)]
        x = MARGIN_X
        p.rect(MARGIN_X, y, BODY_W, 18, fill=NAVY)
        for name, width in columns:
            p.text(x + 6, y + 12.5, name, BOLD, 8.5, WHITE)
            x += width
        y += 18
        for role in r.approvals:
            p.rect(MARGIN_X, y, BODY_W, 26, stroke=LINE)
            p.text(MARGIN_X + 6, y + 16.5, role, REGULAR, 8.5, BLACK)
            y += 26
        if r.notice:
            y += 24
            lines = wrap(r.notice, BODY_W - 24, REGULAR, 8.5)
            h = 22 + 11 * len(lines)
            fill, edge = NOTE["warning"]
            p.rect(MARGIN_X, y, BODY_W, h, fill=fill)
            p.rect(MARGIN_X, y, 4, h, fill=edge)
            p.text(MARGIN_X + 14, y + 14, "NOTICE", BOLD, 8.5, edge)
            for i, line in enumerate(lines):
                p.text(MARGIN_X + 14, y + 27 + i * 11, line, REGULAR, 8.5, BLACK)

    def _toc(self):
        self.new_page()
        self.page.text(MARGIN_X, self.y + 16, "Table of Contents", BOLD, 18, NAVY)
        self.y += 34
        for level, number, text in self.headings:
            if level > 2:
                continue
            self.room(16)
            indent = 0 if level == 1 else 18
            font, size = (BOLD, 10) if level == 1 else (REGULAR, 9)
            label = clean(f"{number}  {text}")[:90]
            page_no = str((self.toc_pages or {}).get(number, 0) or "")
            self.page.text(MARGIN_X + indent, self.y + 11, label, font, size, BLACK)
            dots_from = MARGIN_X + indent + text_width(label, font, size) + 6
            dots_to = MARGIN_X + BODY_W - text_width(page_no or "00", REGULAR, size) - 6
            if dots_to > dots_from:
                self.page.text(dots_from, self.y + 11, "." * int((dots_to - dots_from) / text_width(".", REGULAR, 8)),
                               REGULAR, 8, (0.7, 0.7, 0.7))
            self.page.text_right(MARGIN_X + BODY_W, self.y + 11, page_no, font, size, BLACK)
            self.y += 16 if level == 1 else 14

    # -- items --

    def _heading(self, index, level, text):
        number = self._numbered(level)
        if level == 1:
            if self.y > MARGIN_TOP + 1:
                self.new_page()
            self.heading_pages[number] = len(self.pages)
            self.page.text(MARGIN_X, self.y + 20, f"{number}", BOLD, 20, BLUE)
            self.page.text(MARGIN_X + 34, self.y + 20, clean(text)[:70], BOLD, 18, NAVY)
            self.y += 30
            self.page.rect(MARGIN_X, self.y, BODY_W, 2, fill=BLUE)
            self.y += 16
        else:
            size = 12.5 if level == 2 else 10.5
            self.room(size + 17 + self._first_part_of(index + 1))    # never alone at the bottom of a page
            self.heading_pages[number] = len(self.pages)
            self.y += 8
            self.page.text(MARGIN_X, self.y + size, clean(f"{number}  {text}")[:95], BOLD, size, NAVY if level == 2 else BLUE)
            self.y += size + 9

    def _first_part_of(self, index) -> float:
        """How much of the item after a heading must fit on the same page as it."""
        if index >= len(self.report.items):
            return 0.0
        item = self.report.items[index]
        if item[0] == "figure":
            return min(item[1].height + 30, PAGE_H - MARGIN_TOP - MARGIN_BOTTOM - 60)
        if item[0] == "table":
            return 60.0
        if item[0] == "note":
            return 50.0
        return 40.0

    def _para(self, index, text, size):
        for line in wrap_rich(text, BODY_W, size):
            self.room(size + 4)
            x = MARGIN_X
            for run, font in line:
                self.page.text(x, self.y + size, run, font, size, BLACK)
                x += text_width(run, font, size)
            self.y += size + 3.5
        self.y += 6

    def _bullets(self, index, items, numbered):
        size = 9.5
        for n, item in enumerate(items, 1):
            marker = f"{n}." if numbered else "•"
            lines = wrap_rich(item, BODY_W - 18, size)
            for i, line in enumerate(lines):
                self.room(size + 4)
                if i == 0:
                    self.page.text(MARGIN_X + 4, self.y + size, marker, BOLD, size, BLUE)
                x = MARGIN_X + 18
                for run, font in line:
                    self.page.text(x, self.y + size, run, font, size, BLACK)
                    x += text_width(run, font, size)
                self.y += size + 3.5
            self.y += 2
        self.y += 5

    def _note(self, index, kind, title, text):
        fill, edge = NOTE.get(kind, NOTE["note"])
        lines = wrap_rich(text, BODY_W - 26, 9)
        h = 24 + 12.5 * len(lines)
        if h > PAGE_H - MARGIN_TOP - MARGIN_BOTTOM:
            self._para(index, f"**{title}** {text}", 9)
            return
        self.room(h + 6)
        self.page.rect(MARGIN_X, self.y, BODY_W, h, fill=fill)
        self.page.rect(MARGIN_X, self.y, 4, h, fill=edge)
        self.page.text(MARGIN_X + 14, self.y + 15, clean(title).upper(), BOLD, 8.5, edge)
        for i, line in enumerate(lines):
            x = MARGIN_X + 14
            for run, font in line:
                self.page.text(x, self.y + 28 + i * 12.5, run, font, 9, BLACK)
                x += text_width(run, font, 9)
        self.y += h + 10

    def _code(self, index, text):
        size = 7.5
        lines = []
        for raw in str(text).split("\n"):
            lines += wrap(raw, BODY_W - 16, MONO, size) or [""]
        while lines:
            fit = max(1, int((PAGE_H - MARGIN_BOTTOM - self.y - 12) // (size + 2.5)))
            if fit < 3 and len(lines) > fit:
                self.new_page()
                continue
            chunk, lines = lines[:fit], lines[fit:]
            h = 10 + len(chunk) * (size + 2.5)
            self.page.rect(MARGIN_X, self.y, BODY_W, h, fill=(0.96, 0.96, 0.97), stroke=LINE)
            for i, line in enumerate(chunk):
                self.page.text(MARGIN_X + 8, self.y + 6 + (i + 1) * (size + 2.5) - 2, line, MONO, size, BLACK)
            self.y += h + 8
            if lines:
                self.new_page()

    def _figure(self, index, figure, caption):
        self.figure_number += 1
        self.room(figure.height + 30)
        figure.draw(self.page, MARGIN_X, self.y, BODY_W)
        self.y += figure.height + 6
        self.page.text_center(PAGE_W / 2, self.y + 9, clean(f"Figure {self.figure_number}. {caption}")[:120],
                              ITALIC, 8.5, GREY)
        self.y += 22

    def _table(self, index, header, rows, widths, size):
        columns = len(header)
        if not columns:
            return
        if widths:
            total = float(sum(widths)) or 1.0
            col_w = [BODY_W * w / total for w in widths]
        else:
            # Share the width by how much text each column holds, within limits
            lengths = [max([len(clean(header[c]))] + [len(clean(r[c])) if c < len(r) else 0 for r in rows]) for c in range(columns)]
            weights = [min(max(l, 4), 60) for l in lengths]
            col_w = [BODY_W * w / sum(weights) for w in weights]
        pad = 4.0
        line_h = size + 2.6

        def cell_lines(text, c, font):
            return wrap(str(text), col_w[c] - 2 * pad, font, size) or [""]

        def row_height(row, font):
            return max(len(cell_lines(row[c] if c < len(row) else "", c, font)) for c in range(columns)) * line_h + 2 * pad

        def draw_row(row, font, fill, color=BLACK):
            h = row_height(row, font)
            self.page.rect(MARGIN_X, self.y, BODY_W, h, fill=fill)
            x = MARGIN_X
            for c in range(columns):
                for i, line in enumerate(cell_lines(row[c] if c < len(row) else "", c, font)):
                    self.page.text(x + pad, self.y + pad + (i + 1) * line_h - 2.2, line, font, size, color)
                x += col_w[c]
            self.page.line(MARGIN_X, self.y + h, MARGIN_X + BODY_W, self.y + h, LINE, 0.4)
            self.y += h

        self.table_number += 1
        header_h = row_height(header, BOLD)
        first = row_height(rows[0], REGULAR) if rows else 0
        self.room(header_h + first + 4)
        draw_row(header, BOLD, NAVY, WHITE)
        for n, row in enumerate(rows):
            h = row_height(row, REGULAR)
            if self.y + h > PAGE_H - MARGIN_BOTTOM:
                self.new_page()
                draw_row(header, BOLD, NAVY, WHITE)
            draw_row(row, REGULAR, ZEBRA if n % 2 == 0 else WHITE)
        self.y += 10

    def _break(self, index):
        self.new_page()

    # -- header, footer and file --

    def _decorate(self):
        r = self.report
        total = len(self.pages)
        doc_no = r.meta.get("Document No.", "")
        revision = r.meta.get("Revision", "")
        for n, page in enumerate(self.pages, 1):
            if n > 1:
                page.text(MARGIN_X, 38, clean(r.title)[:80], BOLD, 8, NAVY)
                page.text_right(PAGE_W - MARGIN_X, 38, clean(f"{doc_no}  Rev {revision}".strip()), REGULAR, 8, GREY)
                page.line(MARGIN_X, 46, PAGE_W - MARGIN_X, 46, BLUE, 0.8)
            page.line(MARGIN_X, PAGE_H - 40, PAGE_W - MARGIN_X, PAGE_H - 40, LINE, 0.5)
            page.text(MARGIN_X, PAGE_H - 28, clean(r.footer)[:110], REGULAR, 7, GREY)
            page.text_right(PAGE_W - MARGIN_X, PAGE_H - 28, f"Page {n} of {total}", BOLD, 7.5, NAVY)

    def pdf(self) -> bytes:
        objects: List[bytes] = []

        def add(body: bytes) -> int:
            objects.append(body)
            return len(objects)

        catalog = add(b"")
        pages_id = add(b"")
        fonts = {key: add(f"<< /Type /Font /Subtype /Type1 /BaseFont /{name} /Encoding /WinAnsiEncoding >>".encode())
                 for key, name in FONTS.items()}
        font_dict = " ".join(f"/{key} {num} 0 R" for key, num in fonts.items())
        kids = []
        for page in self.pages:
            stream = zlib.compress("\n".join(page.ops).encode("latin-1"))
            content = add(b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(stream) + stream + b"\nendstream")
            kids.append(add(f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {PAGE_W:g} {PAGE_H:g}] "
                            f"/Resources << /Font << {font_dict} >> >> /Contents {content} 0 R >>".encode()))
        objects[pages_id - 1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()
        objects[catalog - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode()
        info = add(("<< /Title " + _literal(self.report.title) + " /Producer (Modulus) /CreationDate (D:"
                    + datetime.datetime.now().strftime("%Y%m%d%H%M%S") + ") >>").encode("latin-1"))
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = []
        for number, body in enumerate(objects, 1):
            offsets.append(len(out))
            out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
        xref = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
        out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
        out += b"trailer\n<< /Size %d /Root %d 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
            len(objects) + 1, catalog, info, xref)
        return bytes(out)
