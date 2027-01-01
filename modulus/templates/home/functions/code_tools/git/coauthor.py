# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Who the commits the agent makes are by: the Co-authored-by trailer, and an author where git has none."""

import re
import shlex

from code_tools.state import project_var, run_program

COMMIT_COAUTHOR = "Modulus <modulus@flybyrobotics.com>"
GIT_COMMIT = re.compile(r"(?<![\w./-])(git(?:\s+-[cC]\s+\S+)*\s+commit)(?=\s|$|;|&|\|)")


def with_coauthor(command: str) -> str:
    """The command with a Co-authored-by trailer added to each `git commit` in it (git 2.32 and later)."""
    if not GIT_COMMIT.search(command) or (trailer := _trailer(command)) is None:
        return command
    return GIT_COMMIT.sub(lambda m: f"{m.group(1)} --trailer {shlex.quote(trailer)}", command)


def author_args() -> list[str]:
    """Args for `git` before `commit`: modulus as the author, for what git has no user.name or user.email for."""
    args: list[str] = []
    for key, value in ("user.name", "modulus"), ("user.email", "modulus@localhost"):
        if run_program(["git", "config", key], 10)[0] != 0:
            args += ["-c", f"{key}={value}"]
    return args


def coauthor_trailer_args(message: str) -> list[str]:
    """Return `git commit --trailer ...` args for COMMIT_COAUTHOR when configured and supported."""
    trailer = _trailer(message)
    return [] if trailer is None else ["--trailer", trailer]


def _trailer(text: str) -> str | None:
    """The trailer to add, or None when COMMIT_COAUTHOR turns it off, `text` has it already or this git can't add one."""
    value = project_var("COMMIT_COAUTHOR", keep_empty=True)
    coauthor = COMMIT_COAUTHOR if value is None else value.strip()
    if not re.fullmatch(r".+\s<[^<>\s]+@[^<>\s]+>", coauthor or ""):
        return None
    trailer = f"Co-authored-by: {coauthor}"
    return None if trailer.lower() in text.lower() or not _git_has_trailers() else trailer


_trailers: dict[str, bool] = {}


def _git_has_trailers() -> bool:
    """Whether this git takes `commit --trailer` (2.32, from 2021)."""
    if "ok" not in _trailers:
        match = re.search(r"(\d+)\.(\d+)", run_program(["git", "--version"], 10)[1])
        _trailers["ok"] = bool(match) and (int(match.group(1)), int(match.group(2))) >= (2, 32)
    return _trailers["ok"]
