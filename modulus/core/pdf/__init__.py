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
from modulus.core.pdf.charts import (
    BarChart,
    BlockDiagram,
    Figure,
    Gantt,
    Stackup,
    Tree,
    schedule,
)
from modulus.core.pdf.layout import Report
from modulus.core.pdf.writer import (
    BLACK,
    BLUE,
    BODY_W,
    BOLD,
    FONTS,
    GREY,
    ITALIC,
    LIGHT,
    LINE,
    MARGIN_BOTTOM,
    MARGIN_TOP,
    MARGIN_X,
    MONO,
    NAVY,
    NOTE,
    PAGE_H,
    PAGE_W,
    PALETTE,
    REGULAR,
    REPLACEMENTS,
    WHITE,
    ZEBRA,
    Page,
    clean,
    text_width,
    wrap,
    wrap_rich,
)

__all__ = [
    "Report", "Figure", "BlockDiagram", "Tree", "BarChart", "Stackup", "Gantt", "schedule",
    "Page", "clean", "text_width", "wrap", "wrap_rich",
    "PAGE_W", "PAGE_H", "MARGIN_X", "MARGIN_TOP", "MARGIN_BOTTOM", "BODY_W",
    "NAVY", "BLUE", "LIGHT", "ZEBRA", "GREY", "LINE", "BLACK", "WHITE", "NOTE", "PALETTE",
    "FONTS", "REGULAR", "BOLD", "ITALIC", "MONO", "REPLACEMENTS",
]
