# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
PDF reports (modulus.core.pdf), and the engineering calculators the home project's agents use.
"""
import re
import sys
import zlib

import pytest

from modulus.core.pdf import (BarChart, BlockDiagram, Gantt, Report, Stackup, Tree, clean, schedule, text_width,
                              wrap)
from tests.test_documents import needs_pdf


def page_text(data: bytes) -> str:
    """All the text drawn on the pages of a PDF this module wrote."""
    streams = re.findall(rb"stream\n(.*?)\nendstream", data, re.S)
    return "".join(zlib.decompress(s).decode("latin-1") for s in streams)


def sample(tmp_path, rows=80):
    report = Report("Integration Design", subtitle="A test", meta={"Document No.": "DOC-1", "Revision": "A"},
                    notice="Generated for a test.", footer="Draft")
    report.heading(1, "Scope")
    report.markdown("Some **bold** text and *italic* text.\n\n- one\n- two\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n"
                    "> A note.\n\n```json\n{\"hidden\": true}\n```\n\n```\nshown code\n```")
    report.heading(2, "Diagrams")
    report.figure(BlockDiagram([{"id": "m", "label": "Module"}, {"id": "p", "label": "Power"}],
                               [{"from": "p", "to": "m", "label": "3.3 V"}], "m"), "Blocks")
    report.figure(Tree([{"id": "a", "label": "5 V"}, {"id": "b", "label": "3.3 V", "parent": "a"}]), "Tree")
    report.figure(BarChart([("x", 10), ("y", 20)], "mW", 30, "max"), "Bars")
    report.figure(Stackup([{"name": "L1", "kind": "signal"}, {"name": "Core", "kind": "core"}]), "Stack")
    report.heading(1, "Plan")
    report.figure(Gantt([{"id": "T1", "name": "A", "weeks": 2}, {"id": "T2", "name": "B", "weeks": 1, "depends": ["T1"]}]),
                  "Schedule")
    report.table(["ID", "Task"], [[f"T{i}", f"Task {i} " + "words " * 12] for i in range(rows)])
    path = tmp_path / "r.pdf"
    return report.save(str(path)), path.read_bytes()


def test_a_report_is_a_pdf_with_contents_headers_and_page_numbers(tmp_path):
    pages, data = sample(tmp_path)
    assert data.startswith(b"%PDF-1.4") and data.rstrip().endswith(b"%%EOF")
    assert pages >= 6 and data.count(b"/Type /Page ") == pages
    text = page_text(data)
    assert "(Table of Contents)" in text and f"(Page {pages} of {pages})" in text
    assert "(DOC-1  Rev A)" in text           # the header on every page after the cover
    assert "(Figure 5. Schedule)" in text
    assert "hidden" not in text and "(shown code)" in text      # JSON blocks feed figures; they aren't printed
    assert "(Task 79 words" in text           # a long table continues across pages


def test_the_contents_give_each_sections_page(tmp_path):
    report = Report("T")
    for name in ("One", "Two", "Three"):
        report.heading(1, name)
        report.paragraph("x")
    report.save(str(tmp_path / "t.pdf"))
    text = page_text((tmp_path / "t.pdf").read_bytes())
    # Cover, contents, then one page per section
    assert re.search(r"\(1  One\) Tj ET.*?\(3\) Tj ET", text, re.S)
    assert re.search(r"\(3  Three\) Tj ET.*?\(5\) Tj ET", text, re.S)


def test_text_is_cleaned_wrapped_and_measured():
    assert clean("50 Ω, ≤ 3 V → x") == "50  Ohm, <= 3 V -> x"
    assert text_width("iii") < text_width("WWW")
    lines = wrap("word " * 40, 100)
    assert len(lines) > 5 and all(text_width(l) <= 100 for l in lines)
    assert wrap("x" * 500, 50)[0] and all(text_width(l) <= 50 for l in wrap("x" * 500, 50))


def test_tasks_start_after_what_they_depend_on():
    tasks = schedule([{"id": "B", "weeks": 2, "depends": ["A"]}, {"id": "A", "weeks": 3},
                      {"id": "C", "weeks": 1, "depends": ["A", "B", "missing"]}])
    assert [(t["id"], t["start"]) for t in tasks] == [("A", 0.0), ("B", 3.0), ("C", 5.0)]


@needs_pdf
def test_its_pages_can_be_read_back(tmp_path):
    from modulus.core.documents import read_pages
    pages, _ = sample(tmp_path, rows=10)
    text = read_pages(tmp_path / "r.pdf")
    assert len(text) == pages and "Integration Design" in text[0] and "Table of Contents" in text[1]


# ----------------------------
# Engineering calculators
# ----------------------------

@pytest.fixture
def calc(tmp_path, monkeypatch):
    from modulus.cli.commands.init import HOME_TEMPLATE
    monkeypatch.syspath_prepend(str(HOME_TEMPLATE / "functions"))
    sys.modules.pop("eng_calc", None)
    import eng_calc
    return eng_calc


def test_calculators_match_the_standards(calc):
    assert calc.calculate("(5 - 3.3) * 0.2") == "(5 - 3.3) * 0.2 = 0.34"
    with pytest.raises(ValueError):
        calc.calculate("__import__('os')")
    # IPC-2221: 1 A, 10 degC rise, 1 oz outer copper needs about 12 mil
    assert calc.trace_width(1.0)["width_mil"] == pytest.approx(11.8, abs=0.1)
    assert calc.trace_width(1.0, external=False)["width_mil"] > 25
    width = calc.microstrip_width(50, 0.2, 4.3)
    assert calc.microstrip_impedance(width["width_mm"], 0.2, 4.3)["z0_ohm"] == pytest.approx(50, abs=0.5)
    ldo = calc.ldo_dissipation(5, 3.3, 200, theta_ja=50, ambient_c=25)
    assert ldo["dissipation_mw"] == 340 and ldo["junction_c"] == 42.0
    assert calc.led_resistor(3.3, 2.0, 2)["resistor_ohm"] == 650
    assert calc.rc_filter(1000, capacitor_nf=159.15)["cutoff_hz"] == pytest.approx(1000, rel=1e-3)
    with pytest.raises(ValueError):
        calc.ldo_dissipation(3.3, 5, 100)
