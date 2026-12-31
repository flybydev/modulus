# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Hunks of a unified diff, for reviewing a change one piece at a time (/review in the terminal chat).

`parse` splits a diff (from the files before a change to the files now) into files and hunks, `patch` writes
chosen hunks back out as a diff, and `take_back` removes hunks from a file's current text: each hunk's new lines
are swapped for its old ones, but only where the file still holds exactly those new lines (nearby, in case
earlier hunks moved it), so nothing that changed since is overwritten.
"""

import re
from dataclasses import dataclass, field

HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# How far from its stated line a hunk's text is looked for, when the file moved under it
FUZZ = 200


@dataclass
class Hunk:
    header: str
    lines: list[str]           # each starts with " ", "-" or "+", without its newline

    @property
    def old(self) -> list[str]:
        return [line[1:] for line in self.lines if line[:1] in (" ", "-")]

    @property
    def new(self) -> list[str]:
        return [line[1:] for line in self.lines if line[:1] in (" ", "+")]

    @property
    def new_start(self) -> int:
        match = HUNK_HEADER.match(self.header)
        return int(match.group(3)) if match else 1

    @property
    def added(self) -> int:
        return sum(1 for line in self.lines if line.startswith("+"))

    @property
    def removed(self) -> int:
        return sum(1 for line in self.lines if line.startswith("-"))


@dataclass
class FileDiff:
    old_path: str | None       # None for a file the change created
    new_path: str | None       # None for a file it deleted
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def path(self) -> str:
        return self.new_path or self.old_path or ""


def _path(text: str) -> str | None:
    text = text.split("\t", 1)[0].strip()
    if text == "/dev/null":
        return None
    return text[2:] if text[:2] in ("a/", "b/") else text


def parse(diff: str) -> list[FileDiff]:
    """The files and hunks of a unified diff. Lines outside files (notes, binary-file lines) are left out."""
    files: list[FileDiff] = []
    lines = diff.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            files.append(FileDiff(_path(line[4:]), _path(lines[i + 1][4:])))
            i += 2
            continue
        if line.startswith("@@") and files:
            hunk = Hunk(line, [])
            i += 1
            while i < len(lines) and lines[i][:1] in (" ", "-", "+", "\\") and not (
                    lines[i].startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ ")):
                if not lines[i].startswith("\\"):        # "\ No newline at end of file"
                    hunk.lines.append(lines[i])
                i += 1
            files[-1].hunks.append(hunk)
            continue
        i += 1
    return [f for f in files if f.hunks]


def patch(files: list[FileDiff]) -> str:
    """Files and hunks back as a unified diff."""
    out: list[str] = []
    for f in files:
        if not f.hunks:
            continue
        out.append(f"--- {'a/' + f.old_path if f.old_path else '/dev/null'}")
        out.append(f"+++ {'b/' + f.new_path if f.new_path else '/dev/null'}")
        for hunk in f.hunks:
            out.append(hunk.header)
            out.extend(hunk.lines)
    return "\n".join(out) + ("\n" if out else "")


def take_back(text: str, hunks: list[Hunk]) -> tuple[str, list[Hunk]]:
    """
    `text` with `hunks` taken back (new lines swapped for old), and the hunks that couldn't be: their new lines
    aren't in the file any more. Later hunks are done first, so earlier ones' line numbers still hold.
    """
    ends_with_newline = text.endswith("\n") or not text
    lines = text.splitlines()
    failed: list[Hunk] = []
    for hunk in sorted(hunks, key=lambda h: h.new_start, reverse=True):
        new, at = hunk.new, hunk.new_start - 1 if hunk.new else hunk.new_start
        found = None
        for offset in range(FUZZ + 1):
            for start in (at - offset, at + offset) if offset else (at,):
                if 0 <= start <= len(lines) - len(new) and lines[start:start + len(new)] == new:
                    found = start
                    break
            if found is not None:
                break
        if found is None:
            failed.append(hunk)
            continue
        lines[found:found + len(new)] = hunk.old
    result = "\n".join(lines)
    return (result + "\n" if lines and ends_with_newline else result), failed
