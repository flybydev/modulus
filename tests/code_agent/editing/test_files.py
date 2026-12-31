# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The file tools: reading, finding and editing files in the workspace, and the files that need the person's yes."""
import pytest

from modulus.core.resources.human import asking
from tests.support.tool_parts import code


def test_edits_need_a_fresh_read(repo):
    # Overwriting a file needs a read first; an exact edit doesn't, since its `old` text has to match
    with pytest.raises(ValueError, match="with read_file before changing it"):
        code("write_file")("pkg/calc.py", "def add(a, b):\n    return 0\n")
    assert code("edit_file")("pkg/calc.py", "a - b", "a - b ").startswith("Edited pkg/calc.py")
    assert "return a - b" in code("read_file")("pkg/calc.py")
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a - b  # changed\n")
    with pytest.raises(ValueError, match="changed since you read it"):
        code("edit_file")("pkg/calc.py", "a - b", "a + b")
    code("read_file")("pkg/calc.py")
    result = code("edit_file")("pkg/calc.py", "a - b", "a + b")
    assert result.startswith("Edited pkg/calc.py, line 2.") and "return a + b" in (repo / "pkg/calc.py").read_text()


def test_edits_say_where_they_landed_and_not_what_the_model_just_wrote(repo):
    (repo / "long.py").write_text("".join(f"x{n} = {n}\n" for n in range(1, 31)))
    code("read_file")("long.py")
    # The second edit is above the first and adds two lines, so the first lands lower than where it was made
    said = code("multi_edit")("long.py", [{"old": "x20 = 20\n", "new": "x20 = 0\ny = 0\n"}, {"old": "x3 = 3", "new": "x3 = 0\na = 1\nb = 2"}])
    assert str(said).startswith("Made 2 edits to long.py: lines 22-23; lines 3-5.") and "y = 0" not in said
    lines = (repo / "long.py").read_text().splitlines()
    assert lines[21:23] == ["x20 = 0", "y = 0"] and lines[2:5] == ["x3 = 0", "a = 1", "b = 2"]
    assert "+y = 0" in said.diff        # the person still sees the change


def test_edits_say_what_went_wrong(repo):
    (repo / "pkg/calc.py").write_text("x = 1\nx = 1\ny  = 2\n")
    code("read_file")("pkg/calc.py")
    with pytest.raises(ValueError, match="appears 2 times"):
        code("edit_file")("pkg/calc.py", "x = 1", "x = 3")
    with pytest.raises(ValueError, match="different whitespace"):
        code("edit_file")("pkg/calc.py", " y  = 2 \n", "y = 3")
    assert "Replaced 2 occurrences" in code("edit_file")("pkg/calc.py", "x = 1", "x = 3", replace_all=True)


def test_paths_stay_inside_the_workspace(repo):
    with pytest.raises(ValueError, match="outside the workspace"):
        code("read_file")("../outside.txt")


def test_finding_files_and_text(repo):
    assert code("list_files")("**/*.py").splitlines() == ["pkg/__init__.py", "pkg/calc.py", "tests/test_calc.py"]
    assert code("list_files")("test_*.py") == "tests/test_calc.py"
    assert code("search")("def add").startswith("pkg/calc.py\n1:")


def test_files_that_hold_secrets_need_the_persons_ok(repo):
    (repo / ".env").write_text("TOKEN=abc\n")
    with pytest.raises(ValueError, match="may hold secrets"):
        code("read_file")(".env")
    with pytest.raises(ValueError, match="may hold secrets"):
        code("run_command")("cat .env")
    with asking(lambda q, c: "yes"):
        assert "TOKEN=abc" in code("read_file")(".env")
    asked = []
    with asking(lambda q, c: asked.append(q) or "yes"):
        code("run_command")("rm .env")
    # Both: reading a secret, and a command that isn't safe on its own
    assert len(asked) == 2 and "may hold secrets" in asked[0] and "$ rm .env" in asked[1]


def test_outline_and_search_modes_find_things_without_reading_whole_files(repo):
    (repo / "pkg/shapes.py").write_text("import math\n\n\nclass Circle:\n    def area(self):\n        return 1\n\n\n"
                                        "def helper():\n    pass\n")
    (repo / "web.js").write_text("export function draw(x) {\n}\nconst go = async (y) => y;\nclass View {}\n")
    shapes = code("outline")("pkg/shapes.py")
    assert "4  class Circle:" in shapes and "5      def area(self):" in shapes and "9  def helper():" in shapes
    web = code("outline")("web.js")
    assert "export function draw" in web and "const go" in web and "class View" in web
    assert set(code("search")("def ", output_mode="files").splitlines()) == {"pkg/calc.py", "pkg/shapes.py",
                                                                              "tests/test_calc.py"}
    assert "pkg/shapes.py:2" in code("search")("def ", output_mode="count")


def test_multi_edit_applies_every_change_or_none(repo):
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a - b\n\n\ndef sub(a, b):\n    return a + b\n")
    code("read_file")("pkg/calc.py")
    with pytest.raises(ValueError, match="edit 2 of 2 didn't apply, so the file wasn't changed"):
        code("multi_edit")("pkg/calc.py", [{"old": "return a - b", "new": "return a + b"}, {"old": "nope", "new": "x"}])
    assert "return a - b" in (repo / "pkg/calc.py").read_text()
    # Each edit applies to the text as the one before left it, so the second needs context to be unique
    assert code("multi_edit")("pkg/calc.py", [{"old": "return a - b", "new": "return a + b"},
                                              {"old": "def sub(a, b):\n    return a + b", "new": "def sub(a, b):\n    return a - b"}]) \
        .startswith("Made 2 edits")
    assert (repo / "pkg/calc.py").read_text() == "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"


def test_edits_keep_windows_line_endings(repo):
    (repo / "pkg/win.py").write_bytes(b"x = 1\r\ny = 2\r\n")
    code("read_file")("pkg/win.py")
    code("edit_file")("pkg/win.py", "x = 1\ny = 2", "x = 10\ny = 20")
    assert (repo / "pkg/win.py").read_bytes() == b"x = 10\r\ny = 20\r\n"


def test_read_file_reads_pdfs_as_text_and_shows_images(repo):
    from tests.support.pdf import write_pdf

    write_pdf(repo / "spec.pdf", [["The API takes a token."], ["Page two."]])
    text = code("read_file")("spec.pdf")
    assert "The API takes a token." in text and "Page two." in text
    png = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
           b"\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")
    (repo / "shot.png").write_bytes(png)
    shown = code("read_file")("shot.png")
    assert "image, shown with this result" in shown
    assert shown.images[0].media_type == "image/png" and shown.images[0].data == png
