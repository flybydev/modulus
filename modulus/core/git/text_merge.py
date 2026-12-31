# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A three-way merge of text files by lines, in Python so it needs no git: `merge3` applies the changes two copies made
to the file they both started from. It gives up on a collision rather than choosing a side, so a merge never drops a
line either copy added.
"""

from difflib import SequenceMatcher
from typing import NamedTuple


class _Change(NamedTuple):
    """Lines start to end of the base, replaced by `lines` (an insertion when start is end)."""
    start: int
    end: int
    lines: list[bytes]

    @property
    def line_for_line(self) -> bool:
        return self.start < self.end and len(self.lines) == self.end - self.start


def _lines(data: bytes) -> list[bytes]:
    """The lines with their ends. A last line without one gets it, so what's added after it stays a line of its own."""
    lines = data.split(b"\n")
    if not lines[-1]:
        lines.pop()
    return [line + b"\n" for line in lines]


def _changes(base: list[bytes], new: list[bytes]) -> list[_Change]:
    matcher = SequenceMatcher(None, base, new, autojunk=False)
    return [_Change(i1, i2, new[j1:j2]) for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal"]


def _collide(first: _Change, second: _Change, adjacent: bool) -> bool:
    """Whether two changes, in the order they start, touch the same place in the base."""
    if first.end != second.start:
        return first.end > second.start
    # Side by side: what goes first is only certain when one of them replaces its lines one by one
    return not (adjacent and (first.line_for_line or second.line_for_line))


def merge3(base: bytes, mine: bytes, theirs: bytes, adjacent: bool = True) -> bytes | None:
    """
    `mine` with the changes from `base` to `theirs` made too, or None when the two change the same lines. Changes to
    lines next to each other are merged when their order is certain; `adjacent` False counts them as a collision, as
    git does (for code, where neighbouring lines tend to depend on each other).
    """
    original = _lines(base)
    changes = [(change, side) for side, copy in enumerate((mine, theirs)) for change in _changes(original, _lines(copy))]
    changes.sort(key=lambda item: (item[0].start, item[0].end))
    merged: list[bytes] = []
    at = 0
    last: tuple[_Change, int] | None = None
    for change, side in changes:
        if last is not None:
            if change == last[0]:
                continue    # both made the same change
            if side != last[1] and _collide(last[0], change, adjacent):
                return None
        merged += original[at:change.start] + change.lines
        at = change.end
        last = change, side
    return b"".join(merged + original[at:])
