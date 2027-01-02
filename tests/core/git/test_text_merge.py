# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The three-way merge that brings a new template version into a file the person edited."""

from collections import Counter
from difflib import SequenceMatcher

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from modulus.core.git.text_merge import merge3

BASE = b"a\nb\nc\nd\ne\n"


@pytest.mark.parametrize("mine, theirs, merged", [
    (b"A\nb\nc\nd\ne\n", b"a\nb\nc\nd\nE\n", b"A\nb\nc\nd\nE\n"),          # apart
    (b"a\nB\nc\nd\ne\n", b"a\nb\nC\nC2\nd\ne\n", b"a\nB\nC\nC2\nd\ne\n"),  # side by side, one line for line
    (b"a\nB\nc\nd\ne\n", b"a\nb\nnew\nc\nd\ne\n", b"a\nB\nnew\nc\nd\ne\n"),
    (b"a\nX\nc\nd\ne\n", b"a\nX\nc\nd\nE\n", b"a\nX\nc\nd\nE\n"),          # the same change in both, and one more
    (b"a\nc\nd\ne\n", b"a\nb\nc\nd\ne\nf\n", b"a\nc\nd\ne\nf\n"),          # a deletion stays one
    (b"a\nb\nc\nd\ne", b"a\nb\nc\nd\ne\nf\n", b"a\nb\nc\nd\ne\nf\n"),      # no newline at the end
    (b"a\nB\nc\nd\ne\n", b"a\nY\nc\nd\ne\n", None),                        # the same line
    (b"a\nb\nc\nd\ne\nm\n", b"a\nb\nc\nd\ne\nt\n", None),                  # added in the same place
    (b"a\nc\nd\ne\n", b"a\nb\nnew\nc\nd\ne\n", None),                      # added where the other deleted
    (b"mine\n", b"a\nb\nc\nd\nE\n", None),
])
def test_merges_changes_apart_and_gives_up_on_a_collision(mine, theirs, merged):
    assert merge3(BASE, mine, theirs) == merged
    assert merge3(BASE, theirs, mine) == merged


def test_neighbouring_changes_can_count_as_a_collision():
    mine, theirs = b"a\nB\nc\nd\ne\n", b"a\nb\nC\nd\ne\n"
    assert merge3(BASE, mine, theirs) == b"a\nB\nC\nd\ne\n" and merge3(BASE, mine, theirs, adjacent=False) is None


texts = st.lists(st.sampled_from([b"a", b"b", b"c", b"d", b""]), max_size=8).map(
    lambda lines: b"".join(line + b"\n" for line in lines))


def _edits(base, copy):
    """The base's lines `copy` leaves out, by number, and the lines it adds: each with its place in the base."""
    steps = [step for step in SequenceMatcher(None, base, copy, autojunk=False).get_opcodes() if step[0] != "equal"]
    return ({n for _, i1, i2, _, _ in steps for n in range(i1, i2)},
            {(i1, i2, n): line for _, i1, i2, j1, j2 in steps for n, line in enumerate(copy[j1:j2])})


@given(texts, texts, texts, st.booleans())
@example(b"a\nb\n", b"b\na\n", b"b\na\nb\n", True)      # both put b first, which goes in once; theirs kept the other b
def test_a_merge_never_loses_a_line_either_copy_added(base, mine, theirs, adjacent):
    merged = merge3(base, mine, theirs, adjacent)
    if merged is not None:
        lines, result = base.splitlines(), merged.splitlines()
        edits = [_edits(lines, copy.splitlines()) for copy in (mine, theirs)]
        kept = {n: line for n, line in enumerate(lines) if all(n not in gone for gone, _ in edits)}
        # Every line both kept and every line added is there, and no other. The same change in both is one change
        assert edits[0][1].keys() & edits[1][1].keys() <= {at for at, line in edits[0][1].items() if edits[1][1].get(at) == line}
        assert Counter(result) == Counter([*kept.values(), *(edits[0][1] | edits[1][1]).values()])
        for _, added in edits:
            # What one copy added is among the lines both kept where it put it
            placed = sorted([((n, n + 1, 0), line) for n, line in kept.items()] + list(added.items()))
            rest = iter(result)
            assert all(line in rest for _, line in placed)
    # With one side unchanged, the merge is the other
    assert merge3(base, base, theirs, adjacent) == theirs and merge3(base, mine, base, adjacent) == mine
    assert merge3(base, mine, mine, adjacent) == mine
