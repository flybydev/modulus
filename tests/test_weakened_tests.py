# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A parametrized test that became a loop over the same rows lost nothing. Whatever else a change takes from tests is reported."""

import subprocess
from types import SimpleNamespace

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function

load_function(f"{HOME_TEMPLATE}/functions/code.permit")    # makes code_tools importable
from code_tools import git_flow  # noqa: E402

BEFORE = '''import pytest

ENDS = ["", "!"]


@pytest.mark.parametrize("text, asks", [
    ("commit it (now)", True), ("don't "
     "commit", False),  # said plainly
])
def test_asks(repo, text, asks):
    from app import f

    assert f(text) is asks


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("word, size", [("a", 1), ("b", 2), ("c", 3)])
def test_stacked(word, size, end):
    got = f(word + end)
    assert got == size, word
    assert end in word + end


def test_other():
    assert f("x")
    assert f("y")
'''
ASKS = '''CASES = [
    ("commit it (now)", True),
    ("don't commit", False),
]


def test_asks():
    from app import f

    wrong = [(text, got) for text, asks in CASES if (got := f(text)) is not asks]
    assert not wrong, wrong


'''
STACKED = '''def test_stacked():
    wrong = []
    for word, size in [("a", 1), ("b", 2), ("c", 3)]:
        for end in ENDS:
            got = f(word + end)
            if got != size or end not in word + end:
                wrong.append((word, end, got))
    assert not wrong, wrong


'''
AFTER = "import pytest\n\nENDS = [\"\", \"!\"]\n" + ASKS + STACKED + BEFORE[BEFORE.index("def test_other"):]
# 2 + 6 + 1 cases became 3 tests
COUNTS = 9, 3


def _start(repo):
    (repo / "tests/test_it.py").write_text(BEFORE)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "tests"], cwd=repo, check=True)
    git_flow.baseline("change the tests", SimpleNamespace(outputs={}, step="baseline"))


def _said(repo, after: str, counts: tuple[int, int] = COUNTS) -> list[str]:
    (repo / "tests/test_it.py").write_text(after)
    return git_flow._test_weakening(git_flow.changes_since_baseline()[0], *counts)


def test_a_table_that_became_a_loop_over_the_same_rows_is_not_reported(repo):
    _start(repo)
    assert _said(repo, AFTER) == []
    # Another way to write the same list
    for ends in ('[""] + ["!"]', '[""]\nENDS += ["!"]'):
        assert _said(repo, AFTER.replace('["", "!"]', ends)) == [], ends


def test_a_loop_that_checks_less_than_the_table_did_is_reported(repo):
    _start(repo)
    changes = {
        "a row is gone": ('    ("don\'t commit", False),\n', ""),
        "an expected value changed": ('commit", False)', 'commit", True)'),
        "a stacked list lost a row": ('ENDS = ["", "!"]', 'ENDS = [""]'),
        "a stacked list is of other rows": ('ENDS = ["", "!"]', 'ENDS = "!\\n?".replace("?", "").strip().splitlines()'),
        "the list is changed before the loop": ("def test_asks", "CASES.pop()\n\n\ndef test_asks"),
        "the assertion is gone": ("CASES if (got := f(text)) is not asks]\n    assert not wrong, wrong\n",
                                  "CASES if (got := f(text)) is not asks]\n"),
        "it no longer compares with the expected value": ("is not asks]", "is None]"),
        "a wrong case is let through": ("if (got := f(text)) is not asks]", 'if text != "x" and f(text) is not asks]'),
        "one of two assertions is gone": (" or end not in word + end", ""),
        "the list is no longer used": ("for text, asks in CASES", 'for text, asks in [("commit it (now)", True)]'),
        "it stops at the first case": ("                wrong.append((word, end, got))\n",
                                       "                wrong.append((word, end, got))\n            break\n"),
        "what is compared comes from elsewhere": ("got = f(word + end)", "got = size"),
        "the wrong cases are forgotten": ("wrong.append((word, end, got))\n", "wrong.append((word, end, got))\n    wrong = []\n"),
        "they are forgotten, and the message goes over them": (
            "wrong.append((word, end, got))\n    assert not wrong, wrong\n",
            "wrong.append((word, end, got))\n    wrong = []\n    assert not wrong, '; '.join(str(one) for one in wrong)\n"),
        "a wrong case is only sometimes collected": ("wrong.append((word, end, got))", "wrong.append(got) if end else None"),
        "another function is tested": ("def test_asks():\n    from app import f\n", "def test_asks():\n"),
        "only the last case is checked": ("            if got != size or end not in word + end:\n"
                                          "                wrong.append((word, end, got))\n    assert not wrong, wrong\n",
                                          "    assert got == size, word\n    assert end in word + end\n"),
    }
    missed = []
    for what, (old, new) in changes.items():
        assert AFTER.count(old) == 1, what
        said = _said(repo, AFTER.replace(old, new))
        if not any("fewer tests" in one for one in said):
            missed.append((what, said))
    assert not missed, missed


def test_cases_that_would_share_what_each_had_for_itself_are_not_a_loop_over_the_same():
    """What one case leaves behind could hide that the next one fails."""
    table = '@pytest.mark.parametrize("x", ["a", "b"])\n'
    loop = '    for x in ["a", "b"]:\n'
    alone = git_flow._consolidated(f"{table}def test_a(x):\n    log = []\n    run(x, log)\n    assert log\n",
                                   f"def test_a():\n{loop}        log = []\n        run(x, log)\n        assert log\n")
    assert [cases for _, cases in alone] == [2]
    assert not git_flow._consolidated(f"{table}def test_a(x):\n    log = []\n    run(x, log)\n    assert log\n",
                                      f"def test_a():\n    log = []\n{loop}        run(x, log)\n        assert log\n")
    assert not git_flow._consolidated(f"{table}def test_a(tmp_path, x):\n    assert run(x, tmp_path)\n",
                                      f"def test_a(tmp_path):\n{loop}        assert run(x, tmp_path)\n")


def test_a_real_loss_beside_a_table_that_became_a_loop_is_reported(repo):
    _start(repo)
    [said] = _said(repo, AFTER.replace('    assert f("y")\n', ""))
    assert said.endswith('removed assertion: assert f("y")')
    [said] = _said(repo, AFTER, (9, 2))
    assert said == "fewer tests collected than at baseline (2 vs 9, of which 6 are in loops now)"
