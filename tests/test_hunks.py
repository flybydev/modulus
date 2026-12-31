# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Hunks of a unified diff, taken back one by one (modulus.core.git.hunks, behind /review)."""

import difflib

from modulus.core.git import hunks

BEFORE = "".join(f"line {i}\n" for i in range(1, 31))


def diff(before: str, after: str, name: str = "f.py") -> str:
    return "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True), f"a/{name}", f"b/{name}"))


def test_hunks_are_parsed_and_written_back_out():
    after = BEFORE.replace("line 2\n", "line two\n").replace("line 25\n", "line 25\nextra\n")
    files = hunks.parse(diff(BEFORE, after) + "\n" + diff("", "new\n", "g.py").replace("a/g.py", "/dev/null"))
    assert [f.path for f in files] == ["f.py", "g.py"] and [len(f.hunks) for f in files] == [2, 1]
    assert files[1].old_path is None and (files[0].hunks[1].added, files[0].hunks[1].removed) == (1, 0)
    assert hunks.parse(hunks.patch(files)) == files


def test_taking_back_one_hunk_keeps_the_others_and_skips_text_that_changed_since():
    after = BEFORE.replace("line 2\n", "line two\n").replace("line 25\n", "line 25\nextra\n")
    first, second = hunks.parse(diff(BEFORE, after))[0].hunks
    text, failed = hunks.take_back(after, [second])
    assert failed == [] and "extra" not in text and "line two" in text
    # Both, from the bottom up: the file is as it was
    assert hunks.take_back(after, [first, second]) == (BEFORE, [])
    # Edited since the change: that hunk is left alone
    edited = after.replace("line two\n", "line 2 (edited)\n")
    text, failed = hunks.take_back(edited, [first])
    assert failed == [first] and text == edited
    # Moved by lines added above it since: still found
    moved = "header\n" * 3 + after
    assert hunks.take_back(moved, [second])[0] == "header\n" * 3 + after.replace("extra\n", "")
