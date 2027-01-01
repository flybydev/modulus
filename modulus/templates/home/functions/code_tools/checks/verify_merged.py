# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The check of a merge: static checks and the whole suite on the merged tree, and whether what fails there fails on the
origin branch too.
"""

import json
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from code_tools.checks.running_tests import (
    failing_again,
    full_suite_turn,
    known_failures,
    no_tests_ran,
    parallel_option,
    run_tests_in,
    test_command,
    tests_fact,
    why_never_ran,
    why_not_compared,
)
from code_tools.checks.static_checks import check_commands, parse_check_findings, run_check
from code_tools.state import baselines, project_var, workspace
from code_tools.stopping import stop_check
from modulus.core.git.branches import CheckUnfinished
from modulus.core.git.run import git
from modulus.core.text import clip_middle


@contextmanager
def _origin_copy(root: Path) -> Iterator[Callable[[], Path | None]]:
    """Gives a function that returns a worktree of the origin branch's tip (HEAD^1 in `root`), made on first use."""
    import tempfile

    origin_scratch: list[Path] = []

    def _origin_tree() -> Path | None:
        if origin_scratch:
            return origin_scratch[0]
        head1 = git(root, "rev-parse", "HEAD^1")
        if head1.returncode != 0 or not head1.stdout.strip():
            return None
        tmp = Path(tempfile.mkdtemp(prefix="modulus-origin-base-"))
        add = git(root, "worktree", "add", "--detach", "--quiet", str(tmp), head1.stdout.strip())
        if add.returncode != 0:
            shutil.rmtree(tmp, ignore_errors=True)
            return None
        origin_scratch.append(tmp)
        return tmp

    try:
        yield _origin_tree
    finally:
        for tmp in origin_scratch:
            git(root, "worktree", "remove", "--force", str(tmp))
            shutil.rmtree(tmp, ignore_errors=True)


def verify_merged_tree(folder: str, changed: list[str]) -> str | None:
    """
    Why the merged tree in `folder` is broken, or None. Parses the changed TOML and JSON files first (a
    duplicate key is a parse error), then runs the static checks and the tests (see _test_merged), counting only
    failures that the origin branch's tip (HEAD^1 in `folder`) doesn't already have. Raises CheckUnfinished when that
    can't be told, because a check or the tests couldn't finish.
    """
    import tomllib

    root = Path(folder)
    for name in changed:
        path = root / name
        if not path.is_file() or path.suffix not in (".toml", ".json"):
            continue
        try:
            if path.suffix == ".toml":
                tomllib.loads(path.read_text(encoding="utf-8"))
            else:
                json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            return f"{name} doesn't parse after the merge: {exc}"

    with _origin_copy(root) as _origin_tree:
        commands, _ = check_commands()
        for command in commands:
            try:
                code, out = run_check(command, root, stop_check())
            except TimeoutError as exc:
                raise CheckUnfinished(f"on the merged tree, {command} {exc}") from None
            if code != 0:
                findings = parse_check_findings(out)
                if findings:
                    if not set(findings) - known_failures():
                        continue
                    origin_dir = _origin_tree()
                    if origin_dir is not None:
                        try:
                            _, orig_out = run_check(command, origin_dir, stop_check())
                        except TimeoutError as exc:
                            raise CheckUnfinished(
                                f"{command} finds problems on the merged tree, and it can't be told whether the origin "
                                f"branch has them too: there it {exc}\n{clip_middle(out.strip(), 3000)}") from None
                        new_findings = sorted(set(findings) - set(parse_check_findings(orig_out)) - known_failures())
                        if not new_findings:
                            continue
                return f"{command} fails on the merged tree:\n{clip_middle(out.strip(), 3000)}"
        return _test_merged(root, _origin_tree)


def verify_rest(folder: str, changed: list[str]) -> str | None:
    """
    What the check left to the merge, for a change that lands as it was checked (the origin branch hasn't moved, or it's
    applied with the person's uncommitted files): only the tests, since the static checks ran on these files.
    """
    with _origin_copy(Path(folder)) as origin_tree:
        return _test_merged(Path(folder), origin_tree)


def _test_merged(root: Path, origin_tree: Callable[[], Path | None]) -> str | None:
    """
    Why the tests fail on the merged tree in `root` and not on the origin branch, or None: one run of the whole suite.
    Tests that fail run again by name, there and on the merged tree: one that passes the second time is flaky, and is
    kept for the answer (see flaky_note).
    """
    tests = test_command()
    if not tests:
        return None
    whole = tests + parallel_option(tests)
    info = baselines.setdefault(workspace(), {})
    with full_suite_turn():
        # What it is until it has ended: a merge out of time leaves here
        info["merge_tests"] = {"scope": "full", "status": "stopped"}
        result = run_tests_in(root, whole, " (on the merged result)")
    try:
        problem = None if result["ok"] else _merge_failures(root, tests, whole, result, origin_tree)
    except CheckUnfinished:
        info["merge_tests"] = tests_fact("full", result, passed=False)
        info.pop("merge_run", None)
        raise
    info["merge_tests"] = tests_fact("full", result, passed=problem is None)
    info.pop("merge_run", None)
    if problem is None:
        old = "" if result["ok"] or no_tests_ran(result) else " (nothing that fails is new, or it passed when run again)"
        info["merge_run"] = f"Checked at the merge, the whole suite on the result: `{tests}`: {result['summary']}{old}"
    return problem


def _merge_failures(root: Path, tests: str, whole: str, result: dict,
                    origin_tree: Callable[[], Path | None]) -> str | None:
    """
    What a failed full run on the merged tree says against the change, or None (see _test_merged). Raises CheckUnfinished
    when no failure can be laid at the change's door, and none can be ruled out.
    """
    if result.get("unfinished"):
        # Nothing to compare: not even that the origin branch's tests can't finish either makes this a pass
        raise CheckUnfinished(f"it can't be told whether the tests pass on the merged tree. {result['output'][-2000:]}")
    never_ran = why_never_ran(result)
    new_failing = sorted(set(result["failing"]) - known_failures())
    if result["failing"] and not new_failing:
        return None
    # The check compared nothing when it left the whole suite to this run: what it lets through, this does too
    due = bool(baselines.get(workspace(), {}).get("full_run_due"))
    every_failure_counts = due and (project_var("TEST_BASELINE") or "true").lower() == "false"
    not_told = ""
    if result["failing"] and not every_failure_counts:
        origin_dir = origin_tree()
        # Only when every test ran, and these failed: after a run that ended early (-x, a file that
        # doesn't import), a rerun that passes says nothing about the tests that never ran
        if "pytest" in tests and result["code"] == 1 and not result.get("stopped_early") and all(
                (root / name.split("::")[0]).is_file() for name in new_failing):
            there = [name for name in new_failing
                     if origin_dir is not None and (origin_dir / name.split("::")[0]).is_file()]
            no_word_there: dict[str, str] = {}
            old = failing_again(origin_dir, tests, there, " (the failing tests, on the origin branch)",
                                 no_word_there)[0] if origin_dir is not None and there else set()
            left = [name for name in new_failing if name not in old]
            if not left:
                return None
            no_word: dict[str, str] = {}
            again, unknown, output = failing_again(root, tests, left, " (once more on the merged result)", no_word)
            broken = [name for name in left if name in again | unknown]
            flaky = [name for name in left if name not in broken]
            if flaky:
                baselines.setdefault(workspace(), {})["merge_flaky"] = flaky
            if not broken:
                return None
            # Only what was seen is said to fail, or not to: a rerun that couldn't finish shows neither
            undecided = {name: no_word_there[name] for name in broken if name in no_word_there and name not in no_word}
            seen = [name for name in broken if name not in no_word and name not in undecided]
            more = f" and {len(seen) - 20} more" if len(seen) > 20 else ""
            said = [f"these tests fail on the merged tree and not on the origin branch: {', '.join(seen[:20])}{more}"
                    ] if seen else []
            if undecided:
                said.append(f"tests fail on the merged tree, and {why_not_compared(undecided, 'on the origin branch')}")
            if no_word:
                said.append(f"it can't be told whether these tests, which failed on the merged tree, pass there when run "
                            f"again: {', '.join(sorted(no_word)[:20])} ({'; '.join(dict.fromkeys(no_word.values()))})")
            told = "; ".join(said) + f"\n{output[-2000:]}"
            if not seen:
                raise CheckUnfinished(told)
            return told
        if origin_dir is not None:
            with full_suite_turn():
                origin_result = run_tests_in(origin_dir, whole, " (on the origin branch)")
            new_failing = sorted(set(result["failing"]) - set(origin_result["failing"]) - known_failures())
            if not new_failing:
                return None
            if origin_result.get("unfinished"):
                not_told = why_not_compared({"": origin_result["summary"]}, "on the origin branch")
    elif due and not every_failure_counts:
        # No names for what failed (not pytest): a suite that fails on the origin branch too isn't the change's doing
        origin_dir = origin_tree()
        if origin_dir is not None:
            with full_suite_turn():
                there_too = run_tests_in(origin_dir, whole, " (on the origin branch)")
            if there_too.get("unfinished"):
                not_told = why_not_compared({"": there_too["summary"]}, "on the origin branch")
            elif never_ran and why_never_ran(there_too):
                raise CheckUnfinished(f"on the merged tree {never_ran}. It's the same on the origin branch.\n"
                                      f"{result['output'][-2000:]}")
            elif not there_too["ok"] and not never_ran:
                return None
    if never_ran:
        told = f"on the merged tree {never_ran}{'; ' + not_told if not_told else ''}\n{result['output'][-2000:]}"
    else:
        told = (f"the tests fail on the merged tree ({result['summary']}{'; ' + not_told if not_told else ''}): "
                + ", ".join(new_failing[:20]) + "\n" + result["output"][-2000:])
    if not_told:
        raise CheckUnfinished(told)
    return told


def flaky_note() -> str:
    """The tests the merge's re-check found flaky, said once for the answer ("" when there are none)."""
    flaky = baselines.get(workspace(), {}).pop("merge_flaky", [])
    if not flaky:
        return ""
    more = f" and {len(flaky) - 20} more" if len(flaky) > 20 else ""
    return (f"Flaky tests, which failed in the full run on the merged result and passed when run again: "
            f"{', '.join(flaky[:20])}{more}")
