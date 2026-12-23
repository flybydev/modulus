# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import math
import re
from typing import Any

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
            out.append(f"\\{byte:03o}")
        else:
            out.append(ch)
    return "(" + "".join(out) + ")"


def _rgb(color, stroke=False) -> str:
    r, g, b = color
    op = "RG" if stroke else "rg"
    return f"{r:.3f} {g:.3f} {b:.3f} {op}"


class Page:
    """One page's drawing operators. y is measured from the top of the page, like the layout."""

    def __init__(self):
        self.ops: list[str] = []

    def text(self, x, y, text, font=REGULAR, size: float = 10, color=BLACK):
        """Text whose baseline is at y."""
        self.ops.append(f"BT /{font} {size:.2f} Tf {_rgb(color)} {x:.2f} {PAGE_H - y:.2f} Td {_literal(text)} Tj ET")

    def text_right(self, x_right, y, text, font=REGULAR, size: float = 10, color=BLACK):
        self.text(x_right - text_width(clean(text), font, size), y, text, font, size, color)

    def text_center(self, x_center, y, text, font=REGULAR, size: float = 10, color=BLACK):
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


def wrap(text: str, width: float, font=REGULAR, size: float = 10) -> list[str]:
    """Lines of `text` that fit in `width` (long words are broken)."""
    lines: list[str] = []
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


def _rich_words(text: str) -> list[tuple[str, str, bool]]:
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


def wrap_rich(text: str, width: float, size: float = 10) -> list[list[tuple[str, str]]]:
    """Lines of (text, font) runs, wrapped to `width`."""
    lines: list[list[tuple[str, str]]] = []
    for paragraph in str(text).split("\n"):
        line: list[tuple[str, str]] = []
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

