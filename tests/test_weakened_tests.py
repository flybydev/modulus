# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the reviewer is told of a parametrized test that became a loop."""

import subprocess
from types import SimpleNamespace

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function

load_function(f"{HOME_TEMPLATE}/functions/code.check")    # makes code_tools importable
from code_tools import routing  # noqa: E402
from code_tools.checks import weakened_tests  # noqa: E402
from code_tools.git import change_since  # noqa: E402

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
