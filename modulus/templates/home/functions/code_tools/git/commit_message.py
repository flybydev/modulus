# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What a commit message is made from and checked against: text in, text out (commit_step.py runs git and the flow steps).

- `read_diff` splits a git diff into changed files, and `digest` fits them into the commit agent's input with a share
  for every file, so a large change isn't described by its first and last files.
- `unwrap`, `shorten`, `find_label` and `without_labels` repair a message that is nearly right.
- `find_denial` finds a message that says nothing was built, of a change with code in it.
- `describe` writes a message from the diff alone, for when the agent's can't be used. It reads definitions, config keys
  and headings line by line, in any language: a name it misses makes the message less specific, never wrong.
"""

import posixpath
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import lru_cache

from modulus.core.git.hunks import Hunk, parse

# ----------------------------
# The changed files
# ----------------------------


@dataclass
class Changed:
    """One file of a change."""

    path: str
    kind: str = "code"          # "code", "test" or "doc"
    status: str = "M"           # as git's: A added, D deleted, R renamed, M modified
    old_path: str = ""          # where a renamed file was
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def added(self) -> int:
        return sum(h.added for h in self.hunks)

    @property
    def removed(self) -> int:
        return sum(h.removed for h in self.hunks)

    @property
    def name(self) -> str:
        return posixpath.basename(self.path)

    def stat(self) -> str:
        note = {"A": "new file, ", "D": "deleted, ", "R": f"renamed from {self.old_path}, "}.get(self.status, "")
        return f"{self.path} ({note}+{self.added} -{self.removed})"


def _same_path(header: str) -> str:
    """The path in "diff --git a/X b/X", for a file with no other line naming it (a binary, a mode change)."""
    rest = header.removeprefix("diff --git ").replace('"', "")
    return rest[2:2 + (len(rest) - 5) // 2]


def read_diff(diff: str, kind_of: Callable[[str], str]) -> list[Changed]:
    """The files of a `git diff`, binary and renamed ones too, the most telling first (see by_weight)."""
    files: list[Changed] = []
    for section in re.split(r"(?m)^(?=diff --git )", diff):
        if not section.startswith("diff --git "):
            continue
        head = re.split(r"(?m)^(?:@@|--- )", section, maxsplit=1)[0]
        parsed = parse(section)
        file = Changed(_same_path(head.splitlines()[0]), hunks=[h for part in parsed for h in part.hunks])
        if parsed:
            file.path = parsed[0].path.strip('"').removeprefix("b/").removeprefix("a/") if '"' in parsed[0].path \
                else parsed[0].path
        if moved := re.search(r"(?m)^rename from (.+)\nrename to (.+)$", head):
            file.status, file.old_path, file.path = "R", moved[1].strip('"'), moved[2].strip('"')
        elif re.search(r"(?m)^new file mode", head):
            file.status = "A"
        elif re.search(r"(?m)^deleted file mode", head):
            file.status = "D"
        file.kind = kind_of(file.path)
        files.append(file)
    return by_weight(files)


def new_file(path: str, text: str, kind_of: Callable[[str], str]) -> Changed:
    """A file git doesn't know yet, as `read_diff` would give it once it's added."""
    lines = text.splitlines()
    hunks = [Hunk(f"@@ -0,0 +1,{len(lines)} @@", [f"+{line}" for line in lines])] if lines else []
    return Changed(path, kind_of(path), "A", hunks=hunks)


def by_weight(files: Iterable[Changed]) -> list[Changed]:
    """Code before tests and docs, and the most changed first."""
    return sorted(files, key=lambda f: (f.kind != "code", -(f.added + f.removed), f.path))


# ----------------------------
# What a line defines
# ----------------------------

_SECTIONED = {".toml", ".ini", ".cfg", ".conf", ".properties"}
_DATA = {".toml", ".yaml", ".yml", ".json", ".jsonc", ".ini", ".cfg", ".conf", ".properties", ".env"}
_PROSE = {".md", ".markdown", ".mdx", ".rst", ".txt", ".adoc", ".org", ".prompt"}
_STYLES = {".css", ".scss", ".sass", ".less"}
_TYPED = {".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".java", ".m", ".mm", ".dart"}
# Words that hold definitions of their own: a method changed in one is named, not the class around it
_HOLDERS = {"class", "struct", "interface", "trait", "impl", "module", "namespace", "protocol", "object", "defmodule",
            "extension", "enum", "record"}
_MODIFIERS = (r"(?:(?:export|default|public|private|protected|static|async|abstract|final|pub(?:\([^)]*\))?|unsafe"
              r"|override|inline|data|sealed|partial|internal|open|extern|suspend|declare|const)\s+)*")
_DEFINITION = re.compile(
    rf"^\s*{_MODIFIERS}(def|defp|class|function\*?|func|fn|fun|struct|interface|trait|impl|enum|type|module|namespace"
    r"|protocol|object|record|extension|defmodule)\s+(?:\([^)]*\)\s*)?(?:self\.)?([A-Za-z_$][\w$.]*[?!]?)"
    r"(?=\s*(?:[(:{<;=\[]|$)|\s+(?:extends|implements|struct|interface|where|for|do|is|returns)\b)")
_ARROW = re.compile(rf"^\s*{_MODIFIERS}(?:let|var|const)?\s*([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?"
                    r"(?:\([^)]*\)|[\w$]+)\s*(?::[^=]+)?=>")
_METHOD = re.compile(r"^\s*(?!return\b|else\b|new\b|throw\b)(?:[A-Za-z_][\w<>\[\],.?*&:]*\s+[*&]*)+([A-Za-z_]\w*)\s*\([^;]*$")
_SHELL_FUNCTION = re.compile(r"^([A-Za-z_][\w-]*)\s*\(\)\s*\{")
_CONSTANT = re.compile(r"^(?:export\s+)?(?:(?:const|let|var|final|static)\s+)?(_?[A-Z][A-Z0-9_]{2,})\s*(?::[^=]+)?=(?!=)")
_SQL = re.compile(r"^\s*create\s+(?:or\s+replace\s+)?(?:temp(?:orary)?\s+)?(?:unique\s+)?(?:table|view|index|function"
                  r"|procedure|trigger|type)\s+(?:if\s+not\s+exists\s+)?[\"`\[]?([\w.]+)", re.IGNORECASE)
_SECTION = re.compile(r"^\s*\[+([^\[\]]+)\]+\s*(?:#.*)?$")
_KEY = re.compile(r"^\s*(?:-\s+)?[\"']?([A-Za-z_][\w.-]*)[\"']?\s*[:=](?:\s|$|[\"'\[{\d])")
_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*$")
_BOLD_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\*\*(.+?)[.:]?\*\*")
# How much of a line is looked at and shown: a minified file has lines without end
LINE_CHARS = 300
_SELECTOR = re.compile(r"^\s*([.#@&:]?[\w-][^{};]*?)\s*\{")


def _suffix(path: str) -> str:
    return posixpath.splitext(path)[1].lower()


def _defined(line: str, suffix: str) -> tuple[str, bool] | None:
    """The name a line defines, and whether what's defined inside it has a name of its own to give."""
    line = line[:LINE_CHARS]
    if suffix in _PROSE:
        if title := _HEADING.match(line) or _BOLD_ITEM.match(line):
            words = re.sub(r"[*`\"]", "", title[1]).strip()
            return (f'"{words}"', True) if words else None
        return None
    if suffix in _DATA:
        section = _SECTION.match(line) if suffix in _SECTIONED else None
        if section and section[1].strip():
            return section[1].strip(), True
        key = _KEY.match(line)
        return (key[1], True) if key else None
    if suffix in _STYLES:
        rule = _SELECTOR.match(line)
        return (rule[1], False) if rule else None
    if definition := _DEFINITION.match(line):
        return definition[2], definition[1] in _HOLDERS
    for pattern in (_ARROW, _SHELL_FUNCTION, _CONSTANT, _SQL, *([_METHOD] if suffix in _TYPED else [])):
        if named := pattern.match(line):
            return named[1], False
    return None


def _side(file: Changed, sign: str) -> tuple[dict[str, int], dict[str, int]]:
    """
    One side of a file's diff ("+" the new one, "-" the old one): what its changed lines define, and what they change
    inside. Each name comes with how many changed lines are its own.
    """
    defined: dict[str, int] = {}
    inside: dict[str, int] = {}
    suffix = _suffix(file.path)
    for hunk in file.hunks:
        # What the current line is in, the outermost first: (indentation, name, holds named things, is itself changed)
        around: list[tuple[int, str, bool, bool]] = []
        context = hunk.header.split("@@", 2)[-1].strip()
        found = _defined(context, suffix) if context else None
        # Git cuts a long line there, which may leave half a name at its end
        if found and not (len(context) > 70 and context.endswith(found[0])):
            around.append((-1 if suffix in _DATA else 0, found[0], found[1], False))
        for raw in hunk.lines:
            if raw[:1] not in (" ", sign):
                continue
            line, changed = raw[1:], raw[:1] == sign
            text = line.strip()
            if not text:
                continue
            found = _defined(line, suffix)
            indent = len(line) - len(line.lstrip())
            if found and suffix in _SECTIONED and text[0] == "[":
                indent = -1
            if suffix in _PROSE:
                if found:
                    around = []
            elif text[0] not in ")]}" and text != "end":
                while around and around[-1][0] >= indent:
                    around.pop()
            # A method of a new class, or a helper inside a function, belongs to what's around it
            owner = next((a for a in around if a[3] or not a[2]), None)
            if found:
                if owner is None and changed:
                    defined.setdefault(found[0], 0)
                around.append((indent, *found, changed))
                owner = owner or around[-1]
            owner = owner or (around[-1] if around else None)
            if changed and owner is not None:
                counts = defined if owner[1] in defined else inside
                counts[owner[1]] = counts.get(owner[1], 0) + 1
    return defined, inside


@dataclass
class Facts:
    """The names a file's change adds, removes and changes, each kind with the most changed first."""

    added: dict[str, int]
    removed: dict[str, int]
    changed: dict[str, int]


def facts(file: Changed) -> Facts:
    new, new_inside = _side(file, "+")
    old, old_inside = _side(file, "-")
    changed: dict[str, int] = {}
    for counts in (new_inside, old_inside, {n: c for n, c in new.items() if n in old},
                   {n: c for n, c in old.items() if n in new}):
        for name, count in counts.items():
            if (name in new) == (name in old):
                changed[name] = changed.get(name, 0) + count

    def ranked(counts: dict[str, int]) -> dict[str, int]:
        return dict(sorted(counts.items(), key=lambda item: -item[1]))
    return Facts(ranked({n: c for n, c in new.items() if n not in old}),
                 ranked({n: c for n, c in old.items() if n not in new}), ranked(changed))


# ----------------------------
# The commit agent's input
# ----------------------------

STAT_FILES = 200
_SHARE = {"code": 3, "test": 1, "doc": 1}


def _folders(files: Iterable[Changed]) -> dict[str, int]:
    """How many of the files each top folder has, the most first."""
    counts: dict[str, int] = {}
    for file in files:
        folder = file.path.split("/", 1)[0] + "/" if "/" in file.path else "the top folder"
        counts[folder] = counts.get(folder, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: -item[1]))


def stat(files: list[Changed]) -> str:
    """A line per file, and past STAT_FILES how many more each folder has."""
    lines = [file.stat() for file in files[:STAT_FILES]]
    lines += [f"{count} more in {folder}" for folder, count in _folders(files[STAT_FILES:]).items()]
    return "\n".join(lines)


def _clipped(line: str) -> str:
    return line if len(line) <= LINE_CHARS else line[:LINE_CHARS] + "..."


def _excerpt(file: Changed, room: int) -> str:
    """A file's diff in `room` characters: whole when it fits, else its most telling hunks without their context."""
    head = f"--- {file.stat()}"
    whole = "\n".join([head, *(_clipped(line) for h in file.hunks for line in (h.header, *h.lines))])
    if len(whole) <= room:
        return whole
    suffix = _suffix(file.path)

    def telling(hunk: Hunk) -> tuple[int, int]:
        return (min(3, sum(1 for line in hunk.lines if line[:1] in "+-" and _defined(line[1:], suffix))),
                hunk.added + hunk.removed)
    left = room - len(head) - 30        # and the note on what was left out
    share = max(left // max(1, min(len(file.hunks), 6)), 200)
    kept: dict[int, str] = {}
    for at in sorted(range(len(file.hunks)), key=lambda n: telling(file.hunks[n]), reverse=True):
        hunk, allowed = file.hunks[at], min(share, left)
        lines = [_clipped(line) for line in hunk.lines if line[:1] in "+-" and line[1:].strip()]
        chosen, used = [_clipped(hunk.header)], len(_clipped(hunk.header)) + 1
        for n, line in enumerate(lines):
            # Its first lines, then only what the rest defines
            if used + len(line) + 1 > allowed or used > allowed * 0.6 and not _defined(line[1:], suffix):
                continue
            chosen.append(line)
            used += len(line) + 1
        if len(chosen) > 1:
            kept[at] = "\n".join(chosen)
            left -= used
        if left < 80:
            break
    out = [head, *(kept[at] for at in sorted(kept))]
    if len(out) > 1 or room > len(head) + 30:
        out.append("(more changed lines left out)")
    return "\n".join(out)


def digest(files: list[Changed], budget: int) -> str:
    """
    The diff in about `budget` characters, with a share for every file: small files whole, and what they don't use goes
    to the larger ones, code before tests and docs. Past the files a budget can say something about, `stat` names them.
    """
    shown = [file for file in files if file.hunks][:max(1, budget // 150)]
    sizes = {id(f): sum(len(line) + 1 for h in f.hunks for line in (h.header, *h.lines)) + len(f.stat()) + 5
             for f in shown}
    parts: dict[int, str] = {}
    left, shares = budget, sum(_SHARE[f.kind] for f in shown)
    for file in sorted(shown, key=lambda f: sizes[id(f)] / _SHARE[f.kind]):
        parts[id(file)] = _excerpt(file, left * _SHARE[file.kind] // shares)
        left = max(0, left - len(parts[id(file)]) - 1)
        shares -= _SHARE[file.kind]
    return "\n".join(parts[id(file)] for file in shown)


# ----------------------------
# Repairs
# ----------------------------

_FENCED = re.compile(r"\A(?P<before>.*?)^[ \t]*```[\w-]*[ \t]*\n(?P<inside>.*?)\n?^[ \t]*```[ \t]*$(?P<after>.*)\Z",
                     re.MULTILINE | re.DOTALL)
# A line that only leads up to the message. One that ends in a full stop may be the message's own subject
_PREAMBLE = re.compile(r"(?:sure|certainly|of course|okay|ok|here(?:'s|’s| is| are)|below is|this is"
                       r"|(?:the |a |my )?(?:suggested |proposed |git )*commit message)\b.*:"
                       r"|(?:sure|certainly|of course|okay|ok)(?: thing)?[!.]"
                       r"|(?:here(?:'s|’s| is)|below is) (?:the|a|your|my)\b.{0,20}\bcommit message\b.*[!.]", re.IGNORECASE)
_LABELLED = re.compile(r"(?:\*\*)?(?:subject|commit message|title)(?: line)?(?::\*\*|(?:\*\*)?:)\s+(?=\S)", re.IGNORECASE)


def unwrap(raw: str) -> str:
    """A message without what a model puts around it: a preamble, a code fence, "Subject:", quotes or bold."""
    text = raw.strip()
    fenced = _FENCED.match(text)
    if fenced and fenced["inside"].strip() and (
            all(_PREAMBLE.fullmatch(line.strip()) for line in fenced["before"].splitlines() if line.strip())):
        text = fenced["inside"].strip()
    elif re.match(r"```[\w-]*\n", text):        # a fence that never closes
        text = text.split("\n", 1)[1].strip()
    first, _, rest = text.partition("\n")
    first = _LABELLED.sub("", first.strip(), count=1)
    if rest.strip() and _PREAMBLE.fullmatch(first):
        return unwrap(rest)
    if (heading := re.match(r"#{1,6}\s+(.+)", first)) and len(heading[1].split()) >= 3:
        first = heading[1]
    if around := re.fullmatch(r"(\*\*|__|[\"'`])(.+)\1", first):
        first = around[2] if around[1] not in around[2] else first
    # Without a blank line after it, git takes the body for more of the subject
    return f"{first.strip()}\n\n{rest.strip()}" if rest.strip() else first.strip()


def shorten(subject: str, limit: int) -> str | None:
    """A subject cut where a clause ends so that it fits, or None when too little would be left."""
    ends = [m.start() for m in re.finditer(r"[,;]\s|\s\(|\s[-–—]+\s|\s(?:so|because|which|rather than|instead of)\s", subject)]
    for end in sorted(ends, reverse=True):
        cut = re.sub(r"\s+(?:and|or|but)$", "", subject[:end].rstrip())
        if len(cut) <= limit and len(cut.split()) >= 4:
            return cut
    return None


# What the work was called while it was done. Only wordings that can hardly mean anything else: "Add item 4 to the menu"
# or "Split part 2 of the form" is a good subject in some repository
_NUMBERED = r"(?:item|part|task|step|phase|round|point|finding)\s+#?\d+"
_LABELS = [re.compile(pattern) for pattern in (
    rf"(?i)\((?:{_NUMBERED}|worker [a-z])\)",
    rf"(?i:^\s*(?:[-*]\s+)?{_NUMBERED}(?=\s*(?::|\s[-–—]\s)))",
    rf"(?i:\b(?:implement|finish|complete|do|address|close)(?:s|es|ed|ing)?\s+{_NUMBERED})(?=\s*(?:[.,;:)]|$))",
    rf"(?i:\b{_NUMBERED}\s+of\s+(?:the|this|my|your)\s+(?:brief|plan|request|job|todo list|roadmap))",
    r"\b[Ww]orker [A-Z]\b(?!\w)",
    r"(?i:\breview(?:er)?(?:'s|’s)?(?:[ -]round)?[ -](?:findings?|fix(?:es)?|feedback|comments)\b)",
    r"(?i:\breview round\b)",
    r"(?i:\bthe (?:coordinator's )?brief\b)(?=\s*(?:[.,;:)]|$)|\s+(?:asks?|asked|says|said|wants?|calls?)\b)",
)]


@lru_cache(maxsize=4)
def _words(text: str) -> str:
    """Text in lower case with names taken apart: reviewComments and review_comments are both "review comments"."""
    return re.sub(r"[\s_-]+", " ", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)).lower()


def find_label(message: str, diff: str = "") -> str | None:
    """An internal label in a message, or None. One whose words the diff has too is what the change is about."""
    for line in message.splitlines():
        for pattern in _LABELS:
            for found in pattern.finditer(line):
                label = found[0].strip(" ()-*")
                core = re.search(rf"(?i){_NUMBERED}", label)
                if _words(core[0] if core else label).rstrip("s") not in _words(diff):
                    return label
    return None


def find_fields(message: str, fields: Iterable[str], diff: str) -> str:
    """
    Which of the names in the commit agent's input a message has although the diff doesn't, or "": it's then the agent's
    thinking about its task, as in d7b422c ("since type_prefixes is false").
    """
    named = [name for name in fields if name not in diff and re.search(rf"\b{re.escape(name)}\b", message)]
    return _listed(named) if named else ""


_BRACKETED = re.compile(rf"(?i)\s*\((?:{_NUMBERED}|worker [a-z])\)")


def without_labels(message: str, diff: str = "") -> str | None:
    """A message without its internal labels: None when the subject can't do without one."""
    subject, _, body = message.partition("\n")
    if find_label(subject, diff):
        bare = _BRACKETED.sub("", subject)
        bare = re.sub(rf"(?i)^\s*{_NUMBERED}\s*(?::|[-–—])\s*", "", bare).strip()
        if len(bare.split()) < 2 or find_label(bare, diff):
            return None
        subject = bare[0].upper() + bare[1:]
    lines = []
    for line in body.splitlines():
        if find_label(line, diff):
            line = _BRACKETED.sub("", line)
            line = " ".join(s for s in re.split(r"(?<=[.!?])\s+", line) if not find_label(s, diff))
        lines.append(line)
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return f"{subject}\n\n{body}" if body else subject


# ----------------------------
# A message the diff contradicts
# ----------------------------

# Where a claim about this commit ends: "no code changes for users" and "nothing changed since" are about something else
_CLAIM_ENDS = (r"(?=\s*(?:[.:;,)]|$)|\s+yet\b|\s+(?:in|by|with)\s+(?:this|the)\s+(?:commit|change|patch|diff)\b"
               r"|\s+(?:here|so far)\s*(?:[.:;,)]|$))")
_THIS = r"(?:this|the) (?:commit|change|patch)"
_DENIALS = [re.compile(pattern, re.IGNORECASE) for pattern in (
    rf"\bno (?:source |production )?code (?:is|was|has been) (?:changed|modified|touched|added|written){_CLAIM_ENDS}",
    rf"(?:^|[,;:(]\s*|\b(?:and|but|there are|there were|{_THIS} (?:has|makes|contains)) )no (?:source |production )?code "
    rf"changes{_CLAIM_ENDS}",
    rf"(?:^|[,;:(]\s*|\b(?:and|but) )nothing (?:is|was|has been) (?:built|implemented|changed){_CLAIM_ENDS}",
    rf"^(?:(?:it|this|{_THIS}) (?:is|was|has) )?not (?:yet )?(?:been )?(?:built|implemented){_CLAIM_ENDS}",
    r"\bonly (?:the|a) (?:design|plan|proposal) (?:is|was) (?:proposed|described|added|included|written)\b",
    rf"\b{_THIS} (?:is|proposes|has only|contains only) (?:only |just )?(?:the|a) (?:design|proposal)\b",
    rf"(?:^|[,;:(]\s*)(?:design|proposal) only{_CLAIM_ENDS}",
)]
# Words that make it a condition, or somebody else's claim, rather than this commit's
_NOT_A_CLAIM = re.compile(r"\b(?:if|when|whenever|where|unless|until|once|while|after|because|that|which|says?|said|claims?"
                          r"|claiming|saying)\b", re.IGNORECASE)
# A line that can only be code: comments and docstrings can change in a commit without code changes
_CODE_LINE = re.compile(r"^\s*(?:return|raise|yield|import|break|continue|else:|try:|from \S+ import)\b"
                        r"|[\w\])\"']\s*[-+*/|&:]?=\s*\S|[;{}]\s*$|\)\s*:\s*$|^\s*[\w.]+\(.*\)\s*$")
_COMMENT = re.compile(r"^\s*(?:#|//|/?\*|<!--|--\s|;|%)")


def _changes_code(file: Changed) -> bool:
    """Whether a file's change has program code in it: not settings, prose, lock files, comments or an unknown format."""
    suffix = _suffix(file.path)
    if file.kind != "code" or not suffix or suffix in _DATA | _PROSE | _STYLES or file.name.lower() in _LOCK_FILES:
        return False
    lines = (line[1:LINE_CHARS] for hunk in file.hunks for line in hunk.lines if line[:1] in ("+", "-"))
    return any(not _COMMENT.match(line) and (_defined(line, suffix) or _CODE_LINE.search(line)) for line in lines)


def find_denial(message: str, files: Iterable[Changed]) -> str | None:
    """
    What is wrong with a message that says nothing was built, or no code changed, when `files` have code changes; None
    when it says no such thing. Words the change itself has are what it's about, as for `find_label`.
    """
    code = [file for file in files if _changes_code(file)]
    if not code:
        return None
    for paragraph in re.split(r"\n\s*\n|\n(?=\s*(?:[-*+]|\d+[.)])\s)", message):
        for sentence in re.split(r"(?<=[.!?;])\s+", " ".join(re.sub(r"^\s*[-*+]\s", "", paragraph).split())):
            for pattern in _DENIALS:
                found = pattern.search(sentence)
                if not found or _NOT_A_CLAIM.search(sentence[:found.start()]):
                    continue
                claim = found[0].strip(" ,;:(")
                if any(_words(claim) in _words(line) for file in files for hunk in file.hunks for line in hunk.lines):
                    continue
                names = _listed([file.name for file in code[:3]])
                return (f"it says \"{claim}\", but this commit changes code in {names} "
                        f"(+{sum(f.added for f in code)} -{sum(f.removed for f in code)}): say what it does")
    return None


# ----------------------------
# A message from the diff
# ----------------------------

_LOCK_FILES = {"uv.lock", "poetry.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "cargo.lock", "gemfile.lock",
               "composer.lock", "go.sum", "pdm.lock", "pipfile.lock", "bun.lock"}
_VERSION = r"v?(\d+\.\d+[\w.+-]*)"
_VERSION_LINE = re.compile(rf"\s*(?:<version>|(?:(?:export|const|let|var)\s+)*[\"']?(?:version|appVersion|__version__)[\"']?"
                           rf"\s*[:=]\s*)[\"']?{_VERSION}(?:[\"']?[,;]?|</version>)\s*(?:#.*)?", re.IGNORECASE)
# A file that holds nothing but the version
_VERSION_FILES = {"version", "version.txt", ".version"}
_BARE_VERSION = re.compile(rf"\s*{_VERSION}\s*")
BODY_FILES, BODY_NAMES, BODY_TESTS = 10, 5, 2


def _new_version(files: list[Changed]) -> str | None:
    """The version a change sets, when that's all it does besides its lock files and documentation."""
    versions: set[tuple[str, str]] = set()
    for file in files:
        bare = file.name.lower() in _VERSION_FILES
        if file.name.lower() in _LOCK_FILES or file.kind == "doc" and not bare:
            continue
        pattern = _BARE_VERSION if bare else _VERSION_LINE
        for hunk in file.hunks:
            old = [line[1:] for line in hunk.lines if line.startswith("-")]
            new = [line[1:] for line in hunk.lines if line.startswith("+")]
            pairs = [(pattern.fullmatch(a[:LINE_CHARS]), pattern.fullmatch(b[:LINE_CHARS])) for a, b in zip(old, new)]
            if len(old) != len(new) or not all(a and b and x.replace(a[1], b[1]) == y
                                               for (a, b), x, y in zip(pairs, old, new)):
                return None
            versions |= {(a[1], b[1]) for a, b in pairs if a and b}
        if not file.hunks:
            return None
    return versions.pop()[1] if len(versions) == 1 else None


def _listed(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _named(file: Changed, limit: int) -> str | None:
    """A subject naming what a file's change adds, removes or changes, whichever most of its lines do."""
    found = facts(file)
    ways = [("Add", "to", found.added), ("Change", "in", found.changed), ("Remove", "from", found.removed)]
    for verb, where, names in sorted(ways, key=lambda way: -sum(way[2].values())):
        # Not a one-line constant beside a class of a hundred lines
        main = [n for n, c in names.items() if 10 * c >= max(names.values())][:3]
        for count in range(len(main), 0, -1):
            for end in (f" {where} {file.name}", ""):
                subject = f"{verb} {_listed(main[:count])}{end}"
                if len(subject) <= limit:
                    return subject
    return None


def _of_files(files: list[Changed], limit: int) -> str:
    """A subject for a change with no names to give: the file, or the folder the files are in."""
    kinds = {file.status for file in files}
    verb = "Add" if kinds == {"A"} else "Remove" if kinds == {"D"} else "Change"
    if len(files) == 1 and files[0].status == "R":
        file = files[0]
        moved = posixpath.basename(file.old_path) == file.name
        choices = [f"Move {file.name} to {posixpath.dirname(file.path) or 'the top folder'}" if moved
                   else f"Rename {posixpath.basename(file.old_path)} to {file.name}", f"Rename {file.name}"]
    elif len(files) <= 2:
        choices = [f"{verb} {_listed([f.path for f in files])}", f"{verb} {_listed([f.name for f in files])}"]
    else:
        folder = posixpath.commonpath([posixpath.dirname(f.path) for f in files])
        choices = [f"{verb} {len(files)} files in {folder or _listed(list(_folders(files))[:2])}"]
    return next((c for c in choices if len(c) <= limit), f"{verb} {len(files)} file{'s' if len(files) > 1 else ''}")


def _bullet(file: Changed) -> str:
    if file.status == "D":
        return f"- {file.path}: removed"
    found = facts(file)
    said = [f"moved from {file.old_path}"] if file.status == "R" else ["new"] if file.status == "A" else []
    most = BODY_TESTS if file.kind == "test" else BODY_NAMES
    for verb, names in (("adds", found.added), ("removes", found.removed), ("changes", found.changed)):
        if names:
            more = f" and {len(names) - most} more" if len(names) > most else ""
            said.append(f"{verb} {', '.join(list(names)[:most])}{more}")
    if not (found.added or found.removed or found.changed) and file.hunks:
        said.append(f"+{file.added} -{file.removed} lines")
    return f"- {file.path}: {'; '.join(said) or 'changed'}"


def describe(files: list[Changed], limit: int) -> str:
    """A commit message from the diff alone: a specific subject, and what each file's change adds, removes or changes."""
    if not files:
        return "Change the files of this commit"
    if version := _new_version(files):
        return f"Bump version to {version}"
    files = by_weight(files)
    main = files[0]
    subject = None
    if main.status == "A" and _suffix(main.path) in _DATA | _PROSE:
        # A new document's or settings file's own name says more than what's in it
        subject = _of_files([main], limit)
    elif main.status == "D":
        subject = _of_files([f for f in files if f.status == "D" and f.kind == main.kind], limit)
    elif main.hunks:
        # The most changed file with something to name, tests and docs only when they're all there is
        subject = next((s for f in files if f.kind == main.kind and f.status != "D" and (s := _named(f, limit))), None)
    if subject is None:
        same = [f for f in files if f.kind == main.kind]
        subject = _of_files(same if len(same) <= 2 and main.kind == "code" else files, limit)
    lines = [_bullet(file) for file in files[:BODY_FILES]]
    rest = files[BODY_FILES:]
    if rest:
        lines.append(f"- {len(rest)} more in {_listed(list(_folders(rest))[:4])}")
    return "\n".join([subject, "", *lines])
