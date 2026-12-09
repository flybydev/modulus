# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import datetime
import re
import zlib
from collections.abc import Sequence
from typing import Any

from modulus.core.pdf.charts import Figure
from modulus.core.pdf.writer import (
    BLACK,
    BLUE,
    BODY_W,
    BOLD,
    FONTS,
    GREY,
    ITALIC,
    LINE,
    MARGIN_BOTTOM,
    MARGIN_TOP,
    MARGIN_X,
    MONO,
    NAVY,
    NOTE,
    PAGE_H,
    PAGE_W,
    REGULAR,
    WHITE,
    ZEBRA,
    Page,
    _literal,
    clean,
    text_width,
    wrap,
    wrap_rich,
)

# ----------------------------
# The report
# ----------------------------

class Report:
    def __init__(self, title: str, subtitle: str = "", meta: dict[str, str] | None = None,
                 approvals: Sequence[str] = ("Prepared by", "Reviewed by", "Approved by"),
                 notice: str = "", footer: str = ""):
        self.title, self.subtitle = title, subtitle
        self.meta = meta or {}
        self.approvals = approvals
        self.notice = notice
        self.footer = footer
        self.items: list[tuple] = []

    # -- content --

    def heading(self, level: int, text: str):
        self.items.append(("heading", max(1, min(3, level)), text))

    def paragraph(self, text: str, size: float = 9.5):
        self.items.append(("para", text, size))

    def bullets(self, items: Sequence[str], numbered: bool = False):
        self.items.append(("bullets", list(items), numbered))

    def table(self, header: Sequence[str], rows: Sequence[Sequence[Any]], widths: Sequence[float] | None = None,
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
        para: list[str] = []

        def flush():
            if para:
                self.paragraph(" ".join(p.strip() for p in para))
                para.clear()

        while i < len(lines):
            line = lines[i].rstrip()
            stripped = line.strip()
            if not stripped:
                flush()
                i += 1
                continue
            if stripped.startswith("```"):
                flush()
                block = []
                i += 1
                while i < len(lines) and not lines[i].strip().startswith("```"):
                    block.append(lines[i])
                    i += 1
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
                    quote.append(lines[i].strip().lstrip("> ").strip())
                    i += 1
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
    def __init__(self, report: Report, toc_pages: dict[int, int] | None):
        self.report = report
        self.pages: list[Page] = []
        self.heading_pages: dict[int, int] = {}
        self.toc_pages = toc_pages
        self.y = 0.0
        self.figure_number = 0
        self.table_number = 0
        self.headings: list[tuple[int, str, str]] = []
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
            weights = [min(max(length, 4), 60) for length in lengths]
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
        objects: list[bytes] = []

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
