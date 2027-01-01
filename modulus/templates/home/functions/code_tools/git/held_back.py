# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
New files a change doesn't commit without someone deciding: caches, what may hold secrets, dotfiles, large files and
binaries.
"""

import re

from code_tools.approvals.secret_names import SENSITIVE
from code_tools.git.change_since import CACHE_FILES, untracked_files
from code_tools.state import workspace
from modulus.core.resources.human import ask_user

# Dotfiles that are ordinary project configuration
PLAIN_DOTFILES = re.compile(r"^\.(gitignore|gitattributes|gitkeep|editorconfig|dockerignore|npmignore|prettierrc.*|"
                            r"eslintrc.*|nvmrc|node-version|python-version|tool-versions|pre-commit-config\.ya?ml|"
                            r"flake8|pylintrc|markdownlint.*|yamllint.*|clang-format|rustfmt\.toml)$")
# Text that is almost always a credential
SECRET_TEXT = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{30,}|"
                         r"\bsk-(ant-)?[A-Za-z0-9_-]{20,}|\bxox[abpr]-[A-Za-z0-9-]{10,}|\bAIza[0-9A-Za-z_-]{35}\b")
# A match that names itself as made up (a test's fixture, a docs example) rather than a random credential
PLACEHOLDER_SECRET = re.compile(r"fake|dummy|example|placeholder|secret|test|redacted|x{6,}|0{6,}|123456|abcdef",
                                re.IGNORECASE)


def secret_line(text: str) -> int | None:
    """The line of the first likely credential in `text`, skipping obvious placeholders; None if there's none."""
    for match in SECRET_TEXT.finditer(text):
        if match.group(0).startswith("-----BEGIN") or not PLACEHOLDER_SECRET.search(match.group(0)):
            return text.count("\n", 0, match.start()) + 1
    return None


# New files at least this big are left out of a commit unless the person says otherwise (bytes)
LARGE_NEW_FILE = 1_000_000


def files_to_hold_back(files: list[str]) -> dict[str, str]:
    """
    New files a change shouldn't commit without someone deciding, with why: caches ("cache"), files that may
    hold secrets, dotfiles, large files and binaries. Agents write these as a side effect (a test run's
    caches, a rendered chart, a downloaded dataset, a .env to run something) and `git add -A` would commit them.
    """
    root = workspace()
    held: dict[str, str] = {}
    for rel in files:
        path = root / rel
        name = rel.rsplit("/", 1)[-1]
        if CACHE_FILES.search(rel):
            held[rel] = "cache"
            continue
        if SENSITIVE.search(rel):
            held[rel] = "may hold secrets"
            continue
        if name.startswith(".") and not PLAIN_DOTFILES.match(name):
            held[rel] = "a dotfile"
            continue
        try:
            size = path.stat().st_size
            if size >= LARGE_NEW_FILE:
                held[rel] = f"{size // 1000} KB"
                continue
            head = path.read_bytes()
        except OSError:
            continue
        if b"\0" in head[:8000] or head.startswith(b"\x89PNG"):
            held[rel] = "binary"
        elif (line := secret_line(head.decode("utf-8", errors="replace"))) is not None:
            held[rel] = f"looks like it holds a secret on line {line}"
    return held


LEAVE_OUT, COMMIT_TOO = "leave them out", "commit them too"


def gate_new_files() -> tuple[list[str], dict[str, str], str]:
    """
    Which new files to leave out of this commit: caches always, and the rest of files_to_hold_back unless the person
    (when someone can answer) picks the choice that commits them. Any other answer leaves them all out: "commit none of
    them" and "commit only a.py" aren't that choice. Returns (caches, others with why, what to say of such an answer).
    """
    from modulus.core.resources.human import can_ask_now

    held = files_to_hold_back(untracked_files())
    caches = [f for f, why in held.items() if why == "cache"]
    others = {f: why for f, why in held.items() if why != "cache"}
    note = ""
    if others and can_ask_now():
        listing = ", ".join(f"{f} ({why})" for f, why in list(others.items())[:20])
        more = f" and {len(others) - 20} more" if len(others) > 20 else ""
        choice = ask_user(f"This change made new files that usually aren't committed: {listing}{more}. Leave them out "
                          f"of the commit (they're copied to your working tree, uncommitted), or commit them too?",
                          [LEAVE_OUT, COMMIT_TOO])
        picked = choice.strip().lower()
        if picked == COMMIT_TOO:
            others = {}
        elif picked != LEAVE_OUT:
            note = (f"The answer \"{' '.join(choice.split())}\" is neither \"{LEAVE_OUT}\" nor \"{COMMIT_TOO}\", so all of "
                    f"them were left out.")
    return caches, others, note
