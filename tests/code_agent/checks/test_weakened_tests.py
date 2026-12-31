# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the reviewer is told of a parametrized test that became a loop."""
import subprocess
from types import SimpleNamespace

import pytest
from code_tools import routing
from code_tools.checks import weakened_tests
from code_tools.git import change_since

from tests.support.tool_parts import code, git_and_checks

BEFORE = '''import pytest

ENDS = ["", "!"]
MORE = """
c
d
""".strip().splitlines()


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("text, size", [("a", 1), ("b",
                                                   2)])  # said plainly
def test_size(repo, text, size, end):
    assert f(repo, text + end) == size


@pytest.mark.parametrize("text", ["x", *MORE])
def test_more(text):
    assert f(text)


def test_other():
    assert f("y")
'''
AFTER = '''import pytest

ENDS = ["", "!"]
MORE = """
c
d
""".strip().splitlines()
SIZES = [("a", 1), ("b", 2)]


def test_size(repo):
    wrong = [(text, end) for text, size in SIZES for end in ENDS if f(repo, text + end) != size]
    assert not wrong, wrong


def test_more():
    for text in ["x", *MORE]:
        assert f(text), text


def test_other():
    assert f("y")
'''
LOOPS = [f"tests/test_it.py: {test} cases became a loop, every row is still in the file: see that each is still checked"
         for test in ("test_size: 4", "test_more: 3")]


def test_a_table_that_became_a_loop_is_one_finding_and_a_real_loss_is_told_as_before(repo):
    (repo / "tests/test_it.py").write_text(BEFORE)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "tests"], cwd=repo, check=True)
    routing.baseline("change the tests", SimpleNamespace(outputs={}, step="baseline"))

    def said(after: str) -> list[str]:
        (repo / "tests/test_it.py").write_text(after)
        return weakened_tests._test_weakening(change_since.changes_since_baseline()[0], 8, 3)    # 4 + 3 + 1 cases became 3 tests

    assert said(AFTER) == LOOPS
    assert said(AFTER.replace('    assert f("y")', "    pass")) == [
        'tests/test_it.py:23: removed assertion: assert f("y")', *LOOPS]
    size = "tests/test_it.py:14: removed assertion: assert f(repo, text + end) == size"
    more = "tests/test_it.py:19: removed assertion: assert f(text)"
    fewer = "fewer tests collected than at baseline (3 vs 8)"
    for old, new, lost, loop in (('("a", 1), ', "", size, LOOPS[1]), ('("b", 2)', '("b", 3)', size, LOOPS[1]),
                                 ("\nd\n", "\n", more, LOOPS[0])):
        found = said(AFTER.replace(old, new))
        assert lost in found and loop in found and fewer in found, (old, found)


TABLE = "    assert [add(a, 1) for a in (1, 2)] == [2, 3]\n"
PROSE_TEST = '''"""What add does.

assert that it adds, with pytest.raises for the rest. It used to skip: see xfail.
"""
from pkg.calc import add


def test_add():
    """It (as the test (below) says) expect(s) numbers
    assert is used once."""
    # the test (this one) expects pytest.raises nowhere
    assert add(2, 3) == 5  # assert it
    "é, é: expect(it)"; self.assertTrue(add(0, 0) == 0)
    assert [add(a, 1) for a in (1, 2)] == [2, 3]
'''


@pytest.mark.parametrize("old, new, found", [
    # Only what the test says of itself
    ("assert that it adds, with pytest.raises for the rest. It used to skip: see xfail.", "It adds.", None),
    ("It (as the test (below) says) expect(s) numbers\n    assert is used once.", "It adds.", None),
    ("    # the test (this one) expects pytest.raises nowhere\n", "", None),
    ("# the test (this one) expects pytest.raises nowhere", "# not marked xfail or pytest.mark.skip", None),
    # The assertion itself: gone, made a comment or a docstring, or beside a string on its line
    ("    assert add(2, 3) == 5  # assert it\n", "", "removed assertion: assert add(2, 3) == 5"),
    ("    assert add(2, 3) == 5  # assert it\n", "    # assert add(2, 3) == 5\n", "removed assertion: assert add(2, 3) == 5"),
    ("    assert add(2, 3) == 5  # assert it\n", '    """\n    assert add(2, 3) == 5\n    """\n',
     "removed assertion: assert add(2, 3) == 5"),
    ('    "é, é: expect(it)"; self.assertTrue(add(0, 0) == 0)\n', "", 'removed assertion: "é, é: expect(it)"; self.assert'),
    ('"é, é: expect(it)"; self.assertTrue(add(0, 0) == 0)', "self.assertTrue(add(0, 0) == 0)",
     'removed assertion: "é, é: expect(it)"; self.assert'),       # as any changed assertion: the reviewer looks
    # A table on one line that only got longer checks all it did; one that lost or changed a row, or lost its order, doesn't
    (TABLE, "    assert [add(a, 1) for a in (1, 5, 2)] == [2, 6, 3]\n", None),
    (TABLE, "    assert [add(a, 1) for a in\n            (1, 5, 2)] == [\n        2, 6, 3]\n", None),
    (TABLE, "    assert [add(a, 1) for a in (1, 5)] == [2, 6]\n", "removed assertion: assert [add"),
    (TABLE, "    assert [add(a, 1) for a in (1, 2, 5)] == [2, 4, 6]\n", "removed assertion: assert [add"),
    (TABLE, "    assert [add(a, 1) for a in (1, 2, 5)] != [2, 3, 6]\n", "removed assertion: assert [add"),
    ("def test_add():", "def check_add():", "removed test: def test_add():"),
    ("def test_add():", "import pytest\n\n\n@pytest.mark.xfail  # for now\ndef test_add():", "added skip/xfail: @pytest.mark.xfail"),
])
def test_only_code_counts_as_a_weakened_test(repo, old, new, found):
    from types import SimpleNamespace

    (repo / "tests/test_calc.py").write_text(PROSE_TEST)
    subprocess.run(["git", "commit", "-qam", "prose"], cwd=repo, check=True)
    code("baseline")("change the test", SimpleNamespace(outputs={}, step="baseline"))
    (repo / "tests/test_calc.py").write_text(PROSE_TEST.replace(old, new))
    said = git_and_checks._test_weakening(git_and_checks.changes_since_baseline()[0], None, None)
    assert [line.split(": ", 1)[1].startswith(found or "") for line in said] == ([True] if found else []), said


@pytest.mark.parametrize("after", ["", "def test_add(:\n"])
def test_removed_assertions_count_in_a_test_file_that_is_gone_or_broken(repo, after):
    from types import SimpleNamespace

    code("baseline")("change the test", SimpleNamespace(outputs={}, step="baseline"))
    file = repo / "tests/test_calc.py"
    file.write_text(after) if after else file.unlink()
    said = "\n".join(git_and_checks._test_weakening(git_and_checks.changes_since_baseline()[0], None, None))
    assert "removed assertion" in said and "removed test" in said


CALC_TESTS = "def test_add():\n    pass\n\n\ndef test_more():\n    pass\n"
JS_TESTS = "it('adds', () => {\n});\ntest(\"more\", () => {\n});\n"


def _weakened(repo, before: dict[str, str], after: dict[str, str | None]) -> list[str]:
    """What the check says of the tests when the files `before` become `after` (None: deleted)."""
    from types import SimpleNamespace

    for name, body in before.items():
        (repo / name).write_text(body)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "tests"], cwd=repo, check=True)
    code("baseline")("change the tests", SimpleNamespace(outputs={}, step="baseline"))
    for name, body in after.items():
        if body is None:
            (repo / name).unlink()
        else:
            (repo / name).write_text(body)
    return git_and_checks._test_weakening(git_and_checks.changes_since_baseline()[0], None, None)


@pytest.mark.parametrize("name, before, old, new", [
    ("tests/test_a.py", CALC_TESTS, "def test_add():", "def test_add(tmp_path):"),
    ("tests/test_a.py", CALC_TESTS, "def test_add():", "async def test_add(\n    tmp_path,\n):"),
    ("tests/a.test.js", JS_TESTS, "it('adds', () => {", "it(\"adds\", async () => {"),
])
def test_a_test_with_other_arguments_is_not_a_removed_test(repo, name, before, old, new):
    assert _weakened(repo, {name: before}, {name: before.replace(old, new)}) == []


@pytest.mark.parametrize("name, before, old, new, found", [
    ("tests/test_a.py", CALC_TESTS, "def test_add():\n    pass\n", "", "1: removed test: def test_add():"),
    ("tests/test_a.py", CALC_TESTS, "test_add", "test_adding", "1: removed test: def test_add():"),
    ("tests/test_a.py", CALC_TESTS, "test_add()", "check_add(x)", "1: removed test: def test_add():"),
    # Its name is still there, but not as a test that runs
    ("tests/test_a.py", CALC_TESTS, "def test_add():\n    pass", "def helper():\n    def test_add(x):\n        pass",
     "1: removed test: def test_add():"),
    ("tests/test_a.py", CALC_TESTS, "def test_add():\n    pass", '"""\ndef test_add(x):\n    pass\n"""',
     "1: removed test: def test_add():"),
    ("tests/test_a.py", CALC_TESTS, "def test_add():\n    pass", "if False:\n    def test_add():\n        pass",
     "1: removed test: def test_add():"),
    ("tests/test_a.py", CALC_TESTS, "def test_add():\n    pass", "class Helper:\n    def test_add(self):\n        pass",
     "1: removed test: def test_add():"),
    ("tests/a.test.js", JS_TESTS, "it('adds', () => {\n});", "/* it('adds', () => {\n}); */",
     "1: removed test: it('adds', () => {"),
    # One of two with the same name
    ("tests/test_a.py", "class TestA:\n    def test_x(self): ...\n\n\nclass TestB:\n    def test_x(self): ...\n",
     "    def test_x(self): ...\n\n\nclass TestB:\n    def test_x(self): ...\n", "    def test_x(self, tmp_path): ...\n",
     "removed test: def test_x(self): ..."),
    ("tests/test_a.py", CALC_TESTS, "def test_add():", "@pytest.mark.skip\ndef test_add(tmp_path):",
     "1: added skip/xfail: @pytest.mark.skip"),
    ("tests/a.test.js", JS_TESTS, "it('adds'", "it('sums'", "1: removed test: it('adds', () => {"),
    ("tests/a.test.js", JS_TESTS, "test(\"more\", () => {\n});\n", "", "3: removed test: test(\"more\", () => {"),
])
def test_a_removed_renamed_or_skipped_test_is_reported(repo, name, before, old, new, found):
    assert old in before
    [said] = _weakened(repo, {name: before}, {name: before.replace(old, new, 1)})
    assert said.startswith(f"{name}:") and said.endswith(found), said


def test_a_javascript_test_made_a_skipped_one_is_reported(repo):
    said = _weakened(repo, {"tests/a.test.js": JS_TESTS}, {"tests/a.test.js": JS_TESTS.replace("it('adds'", "it.skip('adds'")})
    assert any("added skip/xfail: it.skip('adds'" in line for line in said), said


@pytest.mark.parametrize("known", [True, False])
def test_a_test_moved_to_another_file_is_reported_as_moved(repo, known):
    """To a file git knows, or a new one it doesn't yet."""
    one = "def test_add():\n    pass\n"
    before = {"tests/test_a.py": CALC_TESTS, **({"tests/test_b.py": "X = 1\n"} if known else {})}
    said = _weakened(repo, before, {"tests/test_a.py": CALC_TESTS.replace(one, ""), "tests/test_b.py": "X = 1\n" + one})
    assert said == ["tests/test_a.py:1: moved test: def test_add(): (a test with that name was added in tests/test_b.py)"]


def test_one_added_test_accounts_for_one_moved_test(repo):
    one = "def test_same():\n    pass\n"
    said = _weakened(repo, {"tests/test_a.py": one, "tests/test_b.py": one},
                     {"tests/test_a.py": None, "tests/test_b.py": None, "tests/test_new.py": one + "\n\nX = 1\nY = 2\n" * 9})
    assert sorted(line.split(": ")[1] for line in said) == ["moved test", "removed test"], said


def test_an_assertion_between_new_quotes_counts_as_removed(repo):
    """Its own line is the same before and after, and may be far from the lines that changed."""
    from types import SimpleNamespace

    steps = "".join(f"    x{n} = {n}\n" for n in range(10))
    body = f"{steps}    assert add(2, 3) == 5\n{steps}"
    file = repo / "tests/test_calc.py"
    file.write_text(f"from pkg.calc import add\n\n\ndef test_add():\n{body}")
    subprocess.run(["git", "commit", "-qam", "long"], cwd=repo, check=True)
    code("baseline")("change the test", SimpleNamespace(outputs={}, step="baseline"))
    file.write_text(f'from pkg.calc import add\n\n\ndef test_add():\n    """\n{body}    """\n')
    said = git_and_checks._test_weakening(git_and_checks.changes_since_baseline()[0], None, None)
    assert said == ["tests/test_calc.py:16: removed assertion: assert add(2, 3) == 5"]
