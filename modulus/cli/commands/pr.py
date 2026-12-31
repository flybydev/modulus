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

from colorama import Fore, Style

from modulus.core.git.github_pr import (
    PRError,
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
    err_stream = sys.stderr if not text else sys.stdout
    cwd = _repo_cwd()

    if push and not fix:
        print(f"{Fore.RED}--push requires --fix (review local changes before pushing){Style.RESET_ALL}",
              file=err_stream)
        return False
    if push and not text:
        print(f"{Fore.RED}--push requires interactive text mode for explicit confirmation{Style.RESET_ALL}",
              file=err_stream)
        return False

    try:
        info = inspect_pr(pr, repo=repo, cwd=cwd, log_lines=log_lines)
    except PRError as exc:
        print(f"{Fore.RED}{_lines(str(exc))}{Style.RESET_ALL}", file=err_stream)
        return False

    if not info.failing_checks:
        if text:
            print(f"PR #{info.number} ({_line(info.title)}): no failing checks.")
        else:
            print(json.dumps({**info.to_dict(), "fixed": False, "pushed": False}))
        return True

    if not fix:
        if text:
            print(f"PR #{info.number}: {_line(info.title)} ({_line(info.head_branch)} -> {_line(info.base_branch)})")
            print(f"URL: {_line(info.url)}")
            print(f"Failing checks ({len(info.failing_checks)}):")
            for check in info.failing_checks:
                print(f"  - {_line(check.name)} [{_line(check.state)}]"
                      + (f" ({_line(check.link)})" if check.link else ""))
                if check.log:
                    for line in _lines(check.log).splitlines()[:40]:
                        print(f"      {line}")
            print(f"\nRun `modulus pr {info.number} --fix` to have the code agent fix these locally (never merges).")
        else:
            print(json.dumps({**info.to_dict(), "fixed": False, "pushed": False}))
        return True

    try:
        branch = current_git_branch(cwd)
    except PRError as exc:
        print(f"{Fore.RED}{_lines(str(exc))}{Style.RESET_ALL}", file=err_stream)
        return False

    if info.head_branch and branch != info.head_branch:
        print(
            f"{Fore.RED}Current branch is {branch!r}, but PR #{info.number} is on {info.head_branch!r}. "
            f"Run `gh pr checkout {info.number}` first.{Style.RESET_ALL}",
            file=err_stream,
        )
        return False

    from modulus.cli.commands.code import CODING_CHAT, code

    prompt = build_fix_prompt(info)
    target_project = Path(project).resolve() if project else home()
    target_project.mkdir(parents=True, exist_ok=True)
    prev_cwd = Path.cwd()
    os.chdir(target_project)
    try:
        ok = code(prompt=prompt, output_format=output_format, max_cost=max_cost, profile=profile, flow=CODING_CHAT)
    finally:
        os.chdir(prev_cwd)
    if not ok:
        return False

    status = git_status_summary(cwd)
    if text and status:
        print("\nLocal changes after fix:")
        print(_lines(status))

    if not push:
        if text:
            print(f"\nNot pushed (review your changes, commit, and push {info.head_branch!r} when ready; never merges).")
        return True

    try:
        dirty = git_status_porcelain(cwd)
    except PRError as exc:
        print(f"{Fore.RED}{_lines(str(exc))}{Style.RESET_ALL}", file=err_stream)
        return False
    if dirty:
        print(
            f"{Fore.RED}Refusing to push: working tree has uncommitted changes. "
            f"Review and commit your changes first.{Style.RESET_ALL}",
            file=err_stream,
        )
        return False

    try:
        upstream = upstream_ref(cwd)
        ahead_count, ahead_log = commits_ahead_of_upstream(cwd)
    except PRError as exc:
        print(f"{Fore.RED}{_lines(str(exc))}{Style.RESET_ALL}", file=err_stream)
        return False
    head, upstream = _line(info.head_branch), _line(upstream)
    if ahead_count <= 0:
        print(
            f"{Fore.RED}Refusing to push: 0 commits ahead of {upstream}.{Style.RESET_ALL}",
            file=err_stream,
        )
        return False

    if confirm_fn is None:
        if not sys.stdin.isatty():
            print(f"{Fore.RED}Refusing to push in non-interactive mode: explicit go-ahead required.{Style.RESET_ALL}",
                  file=err_stream)
            return False

        def _ask(question: str) -> bool:
            try:
                answer = input(question).strip().lower()
            except EOFError:
                return False
            return answer in ("y", "yes")

        confirm_fn = _ask

    print(f"\nCommits to push to {upstream} ({ahead_count}):")
    if ahead_log:
        for commit in ahead_log.split("\n"):
            print(_line(commit))

    if not confirm_fn(f"Push branch '{head}' to '{upstream}' (will NOT merge PR #{info.number})? [y/N]: "):
        print("Push cancelled.")
        return True

    try:
        out = push_branch(info.head_branch, base_branch=info.base_branch, cwd=cwd, confirmed=True)
    except PRError as exc:
        print(f"{Fore.RED}{_lines(str(exc))}{Style.RESET_ALL}", file=err_stream)
        return False
    print(f"Pushed '{head}' to '{upstream}'." + (f"\n{_lines(out)}" if out else ""))
    return True
