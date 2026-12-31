# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus pr`: inspect a GitHub PR's failing checks, optionally fix locally, and push only with explicit confirmation."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

from modulus.cli.output import print_error
from modulus.core.git.github_pr import (
    PRError,
    PRInfo,
    build_fix_prompt,
    commits_ahead_of_upstream,
    current_git_branch,
    git_status_porcelain,
    git_status_summary,
    inspect_pr,
    push_branch,
    upstream_ref,
)
from modulus.core.models.flow import clean_title
from modulus.core.project import home

# A terminal's escape sequences, also in their one-character forms (0x80 to 0x9f). One that's never ended stops at the
# end of its line, so it can't take the rest of a log with it.
_ESCAPES = re.compile(
    r"(?:\x1b[\]PX^_]|[\x9d\x90\x98\x9e\x9f])[^\x07\x1b\x9c\r\n]*(?:\x07|\x1b\\|\x9c)?"   # OSC (titles, links), DCS and such
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]?"                                              # CSI: colours, cursor movements
    r"|\x1b[ -/]*[0-~]?")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _line(text: str) -> str:
    """A title, name or link from GitHub, or a commit or branch from git, as one line that can't control the terminal."""
    return clean_title(_lines(text)) or ""


def _lines(text: str) -> str:
    """A log, or what gh or git printed, without what controls the terminal: its line breaks and tabs stay."""
    return _CONTROLS.sub("", _ESCAPES.sub("", text).replace("\r\n", "\n").replace("\r", "\n"))


def _repo_cwd() -> Path:
    return Path(os.environ.get("MODULUS_CWD") or ".")


def pr_command(
    pr: str | None = None,
    *,
    repo: str | None = None,
    fix: bool = False,
    push: bool = False,
    max_cost: float | None = None,
    profile: str | None = None,
    log_lines: int = 200,
    output_format: str = "text",
    project: str | None = None,
    confirm_fn: Callable[[str], bool] | None = None,
) -> bool:
    """Inspect a GitHub PR, optionally run the code agent to fix failing checks, and push only if explicitly confirmed."""
    text = output_format != "json"
    cwd = _repo_cwd()
    try:
        if push and not fix:
            raise PRError("--push requires --fix (review local changes before pushing)")
        if push and not text:
            raise PRError("--push requires interactive text mode for explicit confirmation")
        info = inspect_pr(pr, repo=repo, cwd=cwd, log_lines=log_lines)
        if not fix or not info.failing_checks:
            if text:
                _describe(info)
            else:
                print(json.dumps({**info.to_dict(), "fixed": False, "pushed": False}))
            return True

        branch = current_git_branch(cwd)
        if info.head_branch and branch != info.head_branch:
            raise PRError(f"Current branch is {branch!r}, but PR #{info.number} is on {info.head_branch!r}. "
                          f"Run `gh pr checkout {info.number}` first.")
        if not _fix(info, project, output_format, max_cost, profile):
            return False
        status = git_status_summary(cwd)
        if text and status:
            print("\nLocal changes after fix:")
            print(_lines(status))
        if push:
            _push(info, cwd, confirm_fn)
        elif text:
            print(f"\nNot pushed (review your changes, commit, and push {info.head_branch!r} when ready; never merges).")
        return True
    except PRError as exc:
        print_error(_lines(str(exc)), sys.stdout if text else sys.stderr)
        return False


def _describe(info: PRInfo) -> None:
    """The PR and its failing checks, each with the start of its log."""
    if not info.failing_checks:
        print(f"PR #{info.number} ({_line(info.title)}): no failing checks.")
        return
    print(f"PR #{info.number}: {_line(info.title)} ({_line(info.head_branch)} -> {_line(info.base_branch)})")
    print(f"URL: {_line(info.url)}")
    print(f"Failing checks ({len(info.failing_checks)}):")
    for check in info.failing_checks:
        print(f"  - {_line(check.name)} [{_line(check.state)}]" + (f" ({_line(check.link)})" if check.link else ""))
        if check.log:
            for line in _lines(check.log).splitlines()[:40]:
                print(f"      {line}")
    print(f"\nRun `modulus pr {info.number} --fix` to have the code agent fix these locally (never merges).")


def _fix(info: PRInfo, project: str | None, output_format: str, max_cost: float | None, profile: str | None) -> bool:
    """Have the code agent of `project` (the home project by default) fix the failing checks here. False when it failed."""
    from modulus.cli.commands.code import CODING_CHAT, code

    prompt = build_fix_prompt(info)
    target_project = Path(project).resolve() if project else home()
    target_project.mkdir(parents=True, exist_ok=True)
    prev_cwd = Path.cwd()
    os.chdir(target_project)
    try:
        return code(prompt=prompt, output_format=output_format, max_cost=max_cost, profile=profile, flow=CODING_CHAT)
    finally:
        os.chdir(prev_cwd)


def _push(info: PRInfo, cwd: Path, confirm_fn: Callable[[str], bool] | None) -> None:
    """Push the PR's branch once the person has seen its commits and said yes. PRError when it can't be."""
    if git_status_porcelain(cwd):
        raise PRError("Refusing to push: working tree has uncommitted changes. Review and commit your changes first.")
    upstream = upstream_ref(cwd)
    ahead_count, ahead_log = commits_ahead_of_upstream(cwd)
    head, upstream = _line(info.head_branch), _line(upstream)
    if ahead_count <= 0:
        raise PRError(f"Refusing to push: 0 commits ahead of {upstream}.")
    if confirm_fn is None and not sys.stdin.isatty():
        raise PRError("Refusing to push in non-interactive mode: explicit go-ahead required.")

    print(f"\nCommits to push to {upstream} ({ahead_count}):")
    if ahead_log:
        for commit in ahead_log.split("\n"):
            print(_line(commit))
    question = f"Push branch '{head}' to '{upstream}' (will NOT merge PR #{info.number})? [y/N]: "
    if not (confirm_fn or _said_yes)(question):
        print("Push cancelled.")
        return
    out = push_branch(info.head_branch, base_branch=info.base_branch, cwd=cwd, confirmed=True)
    print(f"Pushed '{head}' to '{upstream}'." + (f"\n{_lines(out)}" if out else ""))


def _said_yes(question: str) -> bool:
    try:
        return input(question).strip().lower() in ("y", "yes")
    except EOFError:
        return False
