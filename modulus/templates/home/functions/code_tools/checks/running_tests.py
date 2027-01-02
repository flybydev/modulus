# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Running a workspace's tests: the command, the machine's cores, what a run's output says, the runs already made, the
comparison with before the change, and the run_tests tool.
"""

import json
import os
import re
import shlex
import shutil
import sys
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Annotated, Any

from code_tools.checks import impact, suite_watch
from code_tools.checks.choosing_tests import files_of_tests, related_tests
from code_tools.checks.suite_watch import NO_PROGRESS
from code_tools.editing.diagnostics import tells_errors
from code_tools.git.change_since import changed_files_since_baseline, is_test_file
from code_tools.processes import run_process
from code_tools.shell.approval import ask_if_named
from code_tools.state import (
    background_processes,
    baselines,
    project_var,
    resolve_in_workspace,
    run_program,
    suite_results,
    targeted_results,
    tree_state,
    with_origin,
    workspace,
)
from code_tools.stopping import progress_reporter, stop_check
from modulus.core.resources.human import clocks_paused
from modulus.core.resources.tool import function
from modulus.core.state import machine_lock
from modulus.core.text import clip_middle

TEST_TIMEOUT = 900


def test_command() -> str | None:
    """The command that runs the workspace's tests: TEST_COMMAND if set, else one found from its files."""
    configured = os.environ.get("CODE_TEST_COMMAND") or project_var("TEST_COMMAND")
    if configured:
        return configured
    root = workspace()
    # Test files at the top or one folder down count too: a small project often has test_app.py and nothing else
    loose_tests = any(root.glob("test_*.py")) or any(root.glob("*/test_*.py")) or any(root.glob("*_test.py"))
    if (root / "pyproject.toml").is_file() or (root / "pytest.ini").is_file() or (root / "tests").is_dir() \
            or (root / "setup.py").is_file() or loose_tests:
        # The repository's own virtualenv (or its origin checkout's when running in a git worktree),
        # else pytest on the PATH, else the Python that runs Modulus
        venv = next(
            (
                str(p)
                for base in with_origin(root)
                for p in (base / ".venv/bin/python", base / "venv/bin/python")
                if p.is_file() and (p.parent / "pytest").is_file()
            ),
            None,
        )
        if venv is None and shutil.which("pytest"):
            return "pytest -q -p no:cacheprovider"
        return f"{shlex.quote(venv or sys.executable)} -m pytest -q -p no:cacheprovider"
    if (root / "package.json").is_file():
        try:
            if json.loads((root / "package.json").read_text()).get("scripts", {}).get("test"):
                return "npm test --silent"
        except ValueError:
            pass
    if (root / "go.mod").is_file():
        return "go test ./..."
    if (root / "Cargo.toml").is_file():
        return "cargo test -q"
    if (root / "Makefile").is_file() and re.search(r"^test:", (root / "Makefile").read_text(), re.MULTILINE):
        return "make test"
    return None


PYTEST_FAILED = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE)
# What failed, by name, in other test runners' output: go test, cargo test, Jest and Vitest
OTHER_FAILED = [
    re.compile(r"^\s*--- FAIL: (\S+)", re.MULTILINE),                       # go: --- FAIL: TestParse (0.00s)
    re.compile(r"^test (\S+) \.\.\. FAILED$", re.MULTILINE),                # cargo: test parser::tests::empty ... FAILED
    re.compile(r"^\s*●\s+(.+?)\s*$", re.MULTILINE),                         # jest: ● Parser › handles empty input
    re.compile(r"^\s*(?:FAIL|×|✗)\s+(\S+\.(?:test|spec)\.[jt]sx?\b.*?)\s*$", re.MULTILINE),   # vitest, jest files
]
# pytest's -x and --maxfail: the run ended before every test ran, though it exits 1 as a whole one does
PYTEST_STOPPED_EARLY = re.compile(r"^!+ .*stopping after \d+ failures", re.MULTILINE)
PYTEST_NOT_FOUND = re.compile(r"^ERROR: not found: (.+?)\s*$", re.MULTILINE)
PYTEST_SUMMARY = re.compile(r"^=*\s*(.*\d+ (?:passed|failed|error|errors|skipped|deselected).*?)\s*=*$", re.MULTILINE)
# A test's own line in pytest's verbose output: "tests/test_a.py::test_x PASSED [ 10%]", or from an xdist worker
# "[gw0] [ 10%] PASSED tests/test_a.py::test_x"
PYTEST_VERBOSE = " --verbosity=1"
# pytest-xdist's number of processes in a command: -n 4, -n4, -n auto, --numprocesses=4
PYTEST_PROCESSES = re.compile(r"(?:^|\s)(?:-n|--numprocesses)[\s=]*(\d+|auto|logical)\b")
_OUTCOME = r"(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)"
PYTEST_FINISHED = re.compile(rf"^(\S+::\S+).*? {_OUTCOME}\b", re.MULTILINE)
PYTEST_WORKER_FINISHED = re.compile(rf"^\[gw\d+\] \[ *\d+%\] {_OUTCOME} (\S+::\S+)", re.MULTILINE)


def cached_targeted_run(cmd: str, state: str, drop_flaky: bool = False, limit: float | None = None,
                         parallel: bool = False, settles: bool = False) -> dict:
    """
    Run a targeted test command or reuse the cached result for this exact tree state. Past `limit` seconds it's
    stopped, and the result is what finished; without one it has to finish (see run_tests_in). With `parallel` it runs
    on as many of RELATED_WORKERS cores as are free on the machine, and once more on one when none ran because of that.
    With `settles`, passing saves a run of the whole suite: on fewer cores it gets more time, so that a busy machine
    doesn't add full runs.
    """
    root = workspace()
    key = (root, state, cmd)
    # A run that has to finish isn't answered by one that ran out of time
    if state and key in targeted_results and not (limit is None and targeted_results[key].get("code") == 124):
        return targeted_results[key]
    wanted = _workers(RELATED_WORKERS) if parallel else processes_of(cmd)
    with share_of_cores(wanted, fixed=not parallel) as share:
        run_cmd = f"{cmd} -n {share.cores}" if parallel and share.cores > 1 else cmd
        if limit and parallel and settles:
            limit *= min(wanted / share.cores, RELATED_PATIENCE)

        def run(command: str) -> dict:
            return run_tests_in(root, command, limit=limit, so_far=True) if limit else run_tests_in(root, command)
        result = run(run_cmd)
        if run_cmd != cmd and (result["code"] == 5 or XDIST_MISMATCH in result["output"]):
            result = run(cmd)
        if drop_flaky:
            result = _drop_flaky(result)
    if state:
        targeted_results[key] = result
    return result


# pytest-xdist runs nothing when its processes don't find the same tests (names made from a set, a time or a process ID).
# When none are left to run (exit code 5), it doesn't say how many were deselected
XDIST_MISMATCH = "Different tests were collected between gw"
# pytest command -> whether pytest-xdist loads with it (see parallel_option)
_xdist: dict[str, bool] = {}


def parallel_option(command: str) -> str:
    """
    The whole suite on every core: ` -n auto` when the command is pytest and the project has pytest-xdist, unless
    TEST_PARALLEL = "off" or the command already says how. For runs of some tests it only tells whether they can run on
    several cores (see many_tests, cached_targeted_run).
    """
    if "pytest" not in command or " -n " in f" {command} " or PYTEST_PROCESSES.search(command) \
            or (project_var("TEST_PARALLEL") or "auto").lower() == "off":
        return ""
    if command not in _xdist:
        code, _ = run_program([*shlex.split(command), "-p", "xdist", "--version"], 60)
        _xdist[command] = code == 0
    return " -n auto" if _xdist[command] else ""


WAITING_FOR_SUITE = "waiting for another session's full test run"


def full_suite_turn() -> machine_lock.MachineLock:
    """
    This machine's turn to run a whole test suite: one at a time across every Modulus session, since each takes
    every core and two at once make both slow and their timing-dependent tests fail. Waits for it, outside every
    time limit, saying so. Runs of a few tests take a share of the cores instead (see share_of_cores).
    """
    from modulus.core.resources.agent import running_agent

    if running_agent() is not None:
        # Its own background run holds the turn, and it couldn't stop that one while it waits here
        for pid, entry in list(background_processes.items()):
            if entry.get("suite_in") == workspace() and entry["process"].poll() is None:
                raise ValueError(f"a full test run is already going in the background as {pid}: read_process(\"{pid}\", "
                                 f"wait=60) follows it, stop_process(\"{pid}\") stops it")
    report = progress_reporter()
    try:
        return machine_lock.hold(machine_lock.FULL_TEST_RUN, stopped=stop_check(),
                                 on_wait=lambda: report(WAITING_FOR_SUITE) if report is not None else None)
    except OSError as e:
        if report is not None:
            report(f"not taking turns with other full test runs: {e}")
        return machine_lock.MachineLock(name=machine_lock.FULL_TEST_RUN, cores=machine_lock.cores())


def processes_of(command: str) -> int:
    """
    How many processes a test command runs at once: what pytest's own -n says, else one. For another runner there's no
    telling, and most use every core.
    """
    if "pytest" not in command:
        return machine_lock.cores()
    said = PYTEST_PROCESSES.findall(command)
    if not said:
        return 1
    return max(1, int(said[-1])) if said[-1].isdigit() else machine_lock.cores()


def _workers(most: int) -> int:
    """How many cores a run of some tests asks for: up to `most`, leaving one of the machine's for others."""
    return max(1, min(most, machine_lock.cores() - 1))


def share_of_cores(wanted: int, fixed: bool = False) -> machine_lock.MachineLock:
    """
    Cores for a run of some tests, out of the ones every test run on this machine shares (see machine_lock.share). A
    `fixed` run uses `wanted` processes whatever it gets, so it waits for that many.
    """
    report = progress_reporter()

    def waiting(for_full: bool) -> None:
        if report is not None:
            report("waiting for free cores, " + ("beside a full test run" if for_full else "which other tests are using")
                   + f" (at most {machine_lock.SHARE_WAIT:g}s)")
    return machine_lock.share(wanted, least=wanted if fixed else 1, stopped=stop_check(), on_wait=waiting)


def _counts(summary: str) -> dict[str, int]:
    """How many tests passed, failed (errors too) and were skipped, from pytest's summary; {} when it's not one."""
    found = {"passed": 0, "failed": 0, "skipped": 0}
    said = re.findall(r"(\d+) (passed|failed|errors?|skipped)\b", summary)
    for number, how in said:
        found["failed" if how.startswith("error") else how] += int(number)
    return found if said else {}


def tests_fact(scope: str, result: dict | None = None, passed: bool | None = None) -> dict[str, Any]:
    """
    A test run as the `merge` event has it: its `scope` ("full", "related", or "none" when none ran), its `status`, and
    how many tests passed, failed and were skipped in it, when that's known. `passed`: it's a pass for the change, though
    tests that failed before too may be among the failed ones. A pass in which pytest found no tests is one where none ran.
    """
    if result is None or passed and no_tests_ran(result):
        return {"scope": "none"}
    stopped = result.get("unfinished") or result.get("cut") or result.get("code") == 124
    good = result["ok"] if passed is None else passed
    return {"scope": scope, "status": "stopped" if stopped else "passed" if good else "failed",
            **(result.get("counts") or {})}


def suite_result(skip_files: list[str] | None = None, skipped_count: int | None = None,
              skipped_counts: dict[str, int] | None = None) -> dict:
    """
    Run the tests on the files as they are now, or reuse the result for this exact state of the files. Without
    `skip_files`, which passed already, with `skipped_count` tests and those `skipped_counts` (see _counts).
    """
    command = test_command()
    if command is None:
        return {"command": None, "ok": True, "failing": [], "summary": "no test command found (set TEST_COMMAND)",
                "output": ""}
    state = tree_state()
    key = (workspace(), state)
    if state and key in suite_results:
        return suite_results[key]
    run_cmd = command + parallel_option(command)
    with full_suite_turn():
        now = tree_state()
        if now != state:
            # The files changed while it waited: the result is for these, and what passed before says nothing about them
            state, key, skip_files = now, (workspace(), now), None
        if skip_files and "pytest" in command:
            ignores = " ".join(f"--ignore={shlex.quote(f)}" for f in skip_files)
            run_cmd = f"{run_cmd} {ignores}"
        result = _drop_flaky(run_tests_in(workspace(), run_cmd))
    if skip_files and "pytest" in command:
        if result["code"] == 5 and not result["failing"]:
            # All tests in the suite were already run and passed in skip_files
            result["ok"] = True
            result["test_count"] = skipped_count
            result["summary"] = f"all tests already passed ({len(skip_files)} related file(s))"
        else:
            if skipped_count is not None and result.get("test_count") is not None:
                result["test_count"] = result["test_count"] + skipped_count
            result["summary"] = f"{result['summary']} (+ {len(skip_files)} related file(s) already passed)"
        rest = result.get("counts") or (dict.fromkeys(skipped_counts or {}, 0) if result["ok"] else {})
        # Known only when both runs' are
        result["counts"] = {how: number + skipped_counts[how] for how, number in rest.items()} if skipped_counts else {}
        result["command"] = command
    if state and not result.get("unfinished"):
        suite_results[key] = result
    return result


def failures(output: str) -> list[str]:
    """The names of the tests that failed, from pytest's output or another runner's."""
    found = PYTEST_FAILED.findall(output)
    if found:
        return found
    for pattern in OTHER_FAILED:
        found += [name for name in pattern.findall(output) if not name.startswith("Console")]
    return found


def no_tests_ran(result: dict) -> bool:
    """Whether pytest found no tests to run (exit code 5), which is neither a pass nor a failure of any."""
    return result["code"] == 5 and "pytest" in result["command"] and not result["ok"] and not result["failing"]


def why_never_ran(result: dict) -> str:
    """
    Why a run says nothing about the tests, and what to do about it, when it ended without running them: the command
    can't be started, or pytest stopped before its first test. "" for any other run. One that ends the same way without
    the change is no failure they share, so it's never a pass.
    """
    code = result.get("code")
    # The shell's codes for a command it can't start, and pytest's for all but passed (0), failed (1) and no tests (5)
    stopped = code in (126, 127) or "pytest" in (result["command"] or "") and code not in (None, 0, 1, 5, 124)
    if result["ok"] or result["failing"] or not stopped:
        return ""
    return (f"the tests didn't run: `{result['command']}` ended with exit code {code} and names no test that failed, so "
            f"nothing shows whether they pass. Fix what stopped it, which its output says (a missing plugin, a conftest.py "
            f"that can't be loaded), or the command itself (TEST_COMMAND)")


def _finished_tests(output: str) -> list[tuple[str, str]]:
    """The tests that finished and how ("PASSED", ...), from verbose pytest output that may end anywhere."""
    return PYTEST_FINISHED.findall(output) + [(name, how) for how, name in PYTEST_WORKER_FINISHED.findall(output)]


# What a report shows of the output of a run that ended without naming what failed
ENDING_LINES = 12
ENDING_LINE_CHARS = 160


def _ending(output: str) -> str:
    """
    The last lines of a test run's output, short enough for a report. Without the frames of tracebacks and thread
    dumps: a crash or a time limit says what happened above dozens of them.
    """
    lines = [line.rstrip() for line in output.splitlines() if line.strip() and not re.match(r'\s*File "', line)]
    return "\n".join(line[:ENDING_LINE_CHARS] for line in lines[-ENDING_LINES:])


def run_tests_in(folder: Path, command: str, label: str | None = None, limit: float | None = None,
                  so_far: bool = False) -> dict:
    """
    Run a test command in a folder, for at most `limit` seconds. Without a limit the run has to finish: pytest goes on
    for as long as its tests do (see suite_watch), outside the time limits around it, and one that's ended is
    "unfinished" in the result, which says nothing about what passes or fails. Any other command gets TEST_TIMEOUT
    seconds. With `so_far`, a verbose pytest run stopped at its limit gives the tests that finished: "cut" in the
    result, which is never ok, since the others didn't run. Takes the cores the command uses first, unless the caller
    did (share_of_cores, full_suite_turn); that wait isn't in the limit.
    """
    with share_of_cores(processes_of(command), fixed=True):
        return _run_tests_now(folder, command, label, limit, so_far)


def _no_progress() -> float:
    """TEST_NO_PROGRESS: seconds a run that has to finish may go without a test finishing."""
    try:
        seconds = float(project_var("TEST_NO_PROGRESS") or NO_PROGRESS)
    except ValueError:
        return NO_PROGRESS
    return seconds if seconds > 0 else NO_PROGRESS


def _run_tests_now(folder: Path, command: str, label: str | None, limit: float | None, so_far: bool) -> dict:
    """run_tests_in, once it has its cores."""
    import tempfile

    report = progress_reporter()
    if report is not None:
        report(f"running the tests: {command}" + (label if label is not None else (
            "" if folder == workspace() else " (on the files from before the change)")))
    # Prepend the folder under test (and its src/ layout, if any) to PYTHONPATH so a worktree
    # or baseline checkout always shadows an editable install in the origin repo's virtualenv.
    py_paths = [str(folder / "src")] if (folder / "src").is_dir() else []
    py_paths.append(str(folder))
    existing_py = os.environ.get("PYTHONPATH")
    if existing_py:
        py_paths.append(existing_py)
    test_env = {"PYTHONPATH": os.pathsep.join(py_paths)}
    watch: suite_watch.SuiteWatch | None = None
    watching: dict = {}
    seconds = TEST_TIMEOUT if limit is None else limit
    try:
        with ExitStack() as around:
            if limit is None and "pytest" in command:
                try:
                    own = around.enter_context(tempfile.TemporaryDirectory(prefix="modulus-tests-",
                                                                           ignore_cleanup_errors=True))
                    # Once it's watched the run has limits of its own: the step's must not cut it off first
                    watch = suite_watch.SuiteWatch(Path(own), TEST_TIMEOUT, _no_progress(),
                                                   on_heard=lambda: around.enter_context(clocks_paused()))
                    test_env, watching = watch.env(py_paths), {"expired": watch.expired}
                except OSError:
                    pass        # no room for its file: the run has the limit of any other command
            code, output = run_process(command, folder, seconds, stop_check(), env=test_env, leaves_nothing=True,
                                       **watching)
        if watch is not None and code != 0 and not watch.heard and suite_watch.PLUGIN in output:
            # The project's Python can't load the plugin (`python -I`, or tox, which passes on only some variables)
            return _run_tests_now(folder, command, label, TEST_TIMEOUT, so_far)
        output = output.rstrip()
        unnamed = "passed" if code == 0 else f"failed (exit code {code})"
    except TimeoutError as e:
        if watch is not None and watch.heard:
            failed = f"\nFailed before that: {', '.join(watch.failed[:20])}" if watch.failed else ""
            ending = _ending(str(e))
            return {"command": command, "ok": False, "code": 124, "unfinished": True, "failing": [],
                    "summary": f"the tests {watch.why}", "test_count": None, "ending": ending,
                    "output": f"The tests {watch.why}{failed}" + (f"\nThe end of the output:\n{ending}" if ending else ""),
                    "stopped_early": True, "not_found": []}
        finished = _finished_tests(str(e)) if so_far else []
        if finished:
            hows = [how for _, how in finished]
            counts = [f"{hows.count(how)} {how.lower()}" for how in ("FAILED", "ERROR", "PASSED", "SKIPPED", "XFAIL", "XPASS")
                      if how in hows]
            return {"command": command, "ok": False, "code": 124, "cut": True,
                    "failing": sorted({name for name, how in finished if how in ("FAILED", "ERROR")}),
                    "summary": f"stopped after {seconds:g}s, so far {', '.join(counts)}", "test_count": None,
                    "counts": _counts(", ".join(counts)),
                    "output": clip_middle(str(e).rstrip(), 6000), "stopped_early": True, "not_found": []}
        output, code = f"the tests didn't finish in {seconds:g}s", 124
        unnamed = output
    failing = sorted(set(failures(output)))
    summaries = PYTEST_SUMMARY.findall(output)
    summary = summaries[-1] if summaries else unnamed
    result = {"command": command, "ok": code == 0, "code": code, "failing": failing, "summary": summary,
              "test_count": _pytest_test_count(summary), "counts": _counts(summary) if "pytest" in command else {},
              "output": clip_middle(output, 6000),
              "ending": _ending(output) if code not in (0, 124) else "",
              "stopped_early": bool(PYTEST_STOPPED_EARLY.search(output)), "not_found": PYTEST_NOT_FOUND.findall(output)}
    if no_tests_ran(result):
        result["summary"] = "no tests ran" + (f" ({summary})" if summaries else "")
    return result


# Tests that fail are run once more by name, when there are at most this many: one that passes then failed by
# chance (timing, a loaded machine), and sending the change back for it costs a round of the whole suite
FLAKY_RERUN = 20


def _drop_flaky(result: dict) -> dict:
    """The test run's result without the failures that don't happen again when those tests run once more."""
    command = test_command()
    failing = result.get("failing") or []
    cut = bool(result.get("cut"))
    # Exit code 1 is pytest's "some tests failed": anything else (a collection error, a timeout) isn't a flake, except
    # the failures seen before a run was cut short
    if not command or "pytest" not in command or not failing or len(failing) > FLAKY_RERUN \
            or result.get("code") != 1 and not cut:
        return result
    limits: dict = {"limit": RELATED_TIMEOUT} if cut else {}
    again = run_tests_in(workspace(), f"{command} {' '.join(shlex.quote(f) for f in failing)}",
                          label=" (once more: the tests that just failed)", **limits)
    if again["code"] not in (0, 1):
        return result
    if cut:
        # pytest says why tests failed at its end, which a run cut short didn't reach
        result = {**result, "output": again["output"]}
    still = sorted(set(failing) & set(again["failing"]))
    flaky = sorted(set(failing) - set(still))
    if not flaky:
        return result
    result = {**result, "failing": still, "flaky": flaky,
              "summary": f"{result['summary']}; passed when run again: {', '.join(flaky)}"}
    if not still and not cut:
        result["ok"] = True
    return result


@contextmanager
def _snapshot_tree(current: list[str] | None = None) -> Iterator[Path | None]:
    """
    The baseline's snapshot in a temporary git worktree (None if it can't be made), with the `current` files (relative
    to the workspace) as they are now.
    """
    import tempfile

    root = workspace()
    before = baselines.get(root, {})
    folder = Path(tempfile.mkdtemp(prefix="modulus-baseline-"))
    try:
        if run_program(["git", "worktree", "add", "--detach", "--quiet", str(folder), before["snapshot"]], 120)[0] != 0:
            yield None
            return
        # The worktree holds the whole repository: a workspace that's a folder inside it is that folder there too
        base = folder / run_program(["git", "rev-parse", "--show-prefix"], 10)[1].strip()
        base.mkdir(parents=True, exist_ok=True)
        # Files git doesn't track yet aren't in the snapshot: copy the ones there were before the change
        for name in [*before.get("untracked", []), *(current or [])]:
            source, target = root / name, base / name
            if source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        yield base
    finally:
        run_program(["git", "worktree", "remove", "--force", str(folder)], 60)
        shutil.rmtree(folder, ignore_errors=True)


def _on_snapshot(command: str, current: list[str] | None = None, limit: float | None = None) -> dict | None:
    """Run a test command on the baseline's snapshot (see _snapshot_tree): None if it can't be made."""
    with _snapshot_tree(current) as base:
        return run_tests_in(base, command, limit=limit) if base is not None else None


def results_before(failing: list[str] | None = None, related: bool = False) -> dict:
    """
    The tests' results before the change, worked out only when they're needed (something fails now):
    run on the baseline's snapshot in a temporary git worktree, so the change in the workspace stays as
    it is. Results already known for that state of the files are reused. Given the pytest tests that fail
    now (a few), only those run there: whether they failed before is all a check needs, in seconds rather
    than a second run of the whole suite. With `related`, the failing tests come from a run of only the change's own
    tests, and this never runs the whole suite either: a test that isn't there before the change didn't fail there.
    When a run there couldn't finish, "undecided" has the tests it was about, each with the reason ("" for a whole run):
    they aren't known to be old failures or new ones (see not_compared). It isn't tried again for the same request.
    """
    root = workspace()
    before = baselines.get(root, {})
    if "failing" in before or not before.get("snapshot"):
        return before
    command = test_command()
    # Callers get here only after a test run that found a command
    assert command is not None
    cached = suite_results.get((root, before.get("state")))
    if cached is not None and cached["command"] == command:
        result = cached
    else:
        known: dict[str, bool] = before.setdefault("failed_before", {})
        undecided: dict[str, str] = before.setdefault("undecided", {})
        names = failing or []

        def compared() -> dict:
            was = [name for name in names if known.get(name)]
            open_ = {name: why for name, why in undecided.items() if name in names or not names}
            return {**before, "command": command, "failing": was, "ok": None if open_ else not was, "undecided": open_}
        unknown = [name for name in names if name not in known and name not in undecided]
        if related and names and "pytest" in command:
            if unknown:
                unfinished: dict[str, str] = {}
                with _snapshot_tree() as base:
                    if base is None:
                        return before
                    old = failing_again(base, command, unknown, " (the failing tests, on the files from before the "
                                                                 "change)", unfinished)[0]
                known.update({name: name in old for name in unknown if name not in unfinished})
                undecided.update(unfinished)
            return compared()
        if names and "pytest" in command and len(names) <= FLAKY_RERUN:
            if unknown:
                some = _on_snapshot(f"{command} {' '.join(shlex.quote(name) for name in unknown)}")
                # Exit codes 0 and 1: every test ran (a test the change added isn't there before, and pytest
                # then stops with a usage error: the whole suite decides)
                if some is not None and some["code"] in (0, 1):
                    for name in unknown:
                        known[name] = name in some["failing"]
                elif some is not None and some.get("unfinished"):
                    undecided.update({name: some["summary"] for name in unknown})
            if all(name in known or name in undecided for name in names):
                return compared()
        if "" not in undecided:
            with full_suite_turn():
                result = _on_snapshot(command)
            if result is None:
                return before
            if result.get("unfinished"):
                undecided[""] = result["summary"]
        if "" in undecided:
            undecided.update({name: undecided[""] for name in names if name not in known and name not in undecided})
            return compared()
    before.update(command=command, failing=result["failing"], ok=result["ok"], summary=result["summary"], undecided={})
    return before


def not_compared(names: Iterable[str], before: dict) -> dict[str, str]:
    """Those of these failing tests that results_before couldn't compare, each with the reason."""
    undecided = before.get("undecided") or {}
    return {name: undecided[name] for name in names if name in undecided and name not in before.get("failing", [])}


def why_not_compared(undecided: dict[str, str], where: str = "before the change") -> str:
    """What to say of failures that couldn't be compared."""
    named = sorted(name for name in undecided if name)
    more = f" and {len(named) - 20} more" if len(named) > 20 else ""
    which = f"these failed {where} too: {', '.join(named[:20])}{more}" if named else f"the tests failed {where} too"
    return f"it can't be told whether {which} (there, {'; '.join(dict.fromkeys(undecided.values()))})"


def many_tests(files: list[str], counts: dict[str, int]) -> bool:
    """Whether these tests are worth starting several processes for, given each test file's number of test functions."""
    return len(files_of_tests(files)) > RELATED_SERIAL or sum(counts.get(f, "::" in f) for f in files) > RELATED_SERIAL_TESTS


def _tests_named(names: list[str], counts: dict[str, int]) -> list[str]:
    """The test files and single tests that some paths stand for, named as in `counts`: a folder is the files in it."""
    found: list[str] = []
    for name in names:
        file, *test = name.split("::", 1)
        full = resolve_in_workspace(file)
        rel = full.relative_to(workspace()).as_posix()
        if full.is_dir():
            found += [f for f in counts if rel == "." or f.startswith(f"{rel}/")]
        else:
            found.append("::".join([rel, *test]))
    return list(dict.fromkeys(found))


def _targeted_tests(paths: list[str], keyword: str, changed: bool) -> str:
    """
    Run only some tests (pytest): the given files, the changed files' own tests, and/or a -k filter. On several cores
    under the check's conditions (see RELATED_SERIAL). A keyword counts as every test it chooses from: starting the
    processes for a few costs seconds, and running many on one core minutes.
    """
    command = test_command()
    if command is None:
        return "no test command found (set TEST_COMMAND)"
    if "pytest" not in command:
        return "targeted runs need pytest: call run_tests without arguments for the whole suite"
    files = list(paths)
    if changed:
        known = changed_files_since_baseline()
        if known is None:
            return "can't tell what changed without a git snapshot: pass paths instead"
        files += [f for f in related_tests(known) if f not in files]
        if not files and not keyword:
            return "no tests found for the changed files: pass paths or keyword, or run run_tests without arguments"
    for name in files:
        resolve_in_workspace(name)
    skip_slow = changed and not paths
    args = " ".join(shlex.quote(f) for f in files) + (f" -k {shlex.quote(keyword)}" if keyword else "")
    marker_arg = " -m 'not slow'" if skip_slow else ""
    cmd = f"{command}{marker_arg} {args}".strip()
    ask_if_named(cmd)
    counts = impact.test_counts(workspace())
    parallel = many_tests(_tests_named(files or ["."], counts), counts) and bool(parallel_option(command))
    # A test that fails only beside others would send the agent after a bug its change doesn't have
    result = cached_targeted_run(cmd, tree_state(), drop_flaky=parallel, limit=TEST_TIMEOUT, parallel=parallel)
    on_several = parallel and processes_of(result["command"]) > 1
    deselected_match = re.search(r"\b(\d+) deselected\b", result["output"]) if skip_slow else None
    deselected = int(deselected_match.group(1)) if deselected_match else 0
    if skip_slow and result["code"] == 5 and deselected > 0:
        result["ok"] = True
    before = baselines.get(workspace(), {})
    lines = [f"$ {result['command']}", f"Result: {result['summary']}"]
    if deselected > 0:
        lines.append(f"{deselected} slow tests skipped; run_tests with no arguments runs them")
    elif skip_slow and on_several:
        lines.append("Slow tests, if there are any, were skipped (pytest doesn't count them on several cores); run_tests "
                     "with no arguments runs them")
    if result.get("flaky"):
        lines.append("The tests that passed when run again don't count as failures, though the output below has them: they "
                     "may depend on timing, or share something (a file, a port) with a test that ran beside them.")
    if on_several and len(result["failing"]) > FLAKY_RERUN:
        lines.append(f"{len(result['failing'])} failures are too many to run again on one core, so some may come from "
                     "running beside others: pass a single test in paths (file::test) to see it run alone.")
    if result["failing"] and "failing" in before:
        known_failing = set(before["failing"])
        new = sorted(set(result["failing"]) - known_failing)
        if new:
            lines.append("New failures (not failing before the change): " + ", ".join(new))
        if known_failing & set(result["failing"]):
            lines.append("Failing before the change too: " + ", ".join(sorted(known_failing & set(result["failing"]))))
    lines.append(result["output"])
    return "\n".join(lines)


def _tests_before_change(paths: list[str], keyword: str) -> str:
    """Run test files as they are now on the files from before the change: a test of the change should fail there."""
    command = test_command()
    if command is None:
        return "no test command found (set TEST_COMMAND)"
    if "pytest" not in command:
        return "before_change needs pytest"
    root = workspace()
    before = baselines.get(root, {})
    if not before.get("snapshot"):
        return "can't run tests on the code from before the change: there's no git snapshot from the start of the request"
    copied: list[str] = []
    args: list[str] = []
    for name in paths:
        # A test's own name can follow its file: tests/test_a.py::test_x
        file, *test = name.split("::", 1)
        full = resolve_in_workspace(file)
        rel = full.relative_to(root).as_posix()
        if full.is_dir():
            listed = run_program(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", rel], 30)[1]
            found = [f for f in listed.split("\0") if f and is_test_file(f) and (root / f).is_file()]
            if not found:
                return f"no test files in {rel}"
        elif not full.is_file():
            return f"{rel} doesn't exist"
        elif not is_test_file(rel):
            return f"{rel} isn't a test file: before_change copies only tests, so the code stays as it was before the change"
        else:
            found = [rel]
        copied += [f for f in found if f not in copied]
        args.append("::".join([rel, *test]))
    cmd = f"{command} {' '.join(shlex.quote(a) for a in args)}" + (f" -k {shlex.quote(keyword)}" if keyword else "")
    ask_if_named(cmd)
    result = _on_snapshot(cmd, copied, limit=TEST_TIMEOUT)
    if result is None:
        return "can't run tests on the code from before the change: git couldn't make a temporary worktree of it"
    # The snapshot has no copy of a file git didn't track, so one edited since can only be used as it is now
    edited = [f for f in before.get("untracked", []) if f not in copied and (root / f).is_file()
              and (root / f).stat().st_mtime > before.get("at", 0)]
    lines = [f"$ {cmd}  (these tests as they are now, on the code from before the change)", f"Result: {result['summary']}"]
    if result["code"] == 0 and edited:
        lines.append("These tests pass here, but that doesn't show they pass without the change: some files may "
                     "already have it (below).")
    elif result["code"] == 0:
        lines.append("None of these tests fail before the change, so they don't show what it fixes or adds.")
    elif result["code"] == 1 and result["failing"]:
        lines.append("Failing before the change: " + ", ".join(result["failing"]))
    elif result["failing"]:
        lines.append("Couldn't be loaded before the change (see why below): " + ", ".join(result["failing"]))
    else:
        lines.append(f"The tests didn't run (exit code {result['code']}), so this shows nothing about the change.")
    helpers = [f for f in changed_files_since_baseline() or [] if is_test_file(f) and f not in copied
               and not Path(f).name.startswith("test_") and not Path(f).stem.endswith("_test") and (root / f).is_file()]
    if helpers:
        lines.append("Changed test support files, used here as they were before the change (add them to paths if these "
                     "tests need them): " + ", ".join(helpers[:10]))
    if edited:
        lines.append("Not tracked by git and changed during this request, so used here as they are now: "
                     + ", ".join(edited[:10]))
    lines.append(result["output"])
    return "\n".join(lines)


@function("Run the workspace's tests (the project's test command) and report what passed and failed, "
          "compared with before the current change. Skip for documentation-only edits unless asked. "
          "To iterate on a small change run only part of the suite (pytest): `changed=true` runs the tests of "
          "the files changed so far, `paths` runs the given test files or folders, `keyword` is a -k filter. "
          "Without arguments it runs everything: do that once before finishing a code change, unless you work on a "
          "flow branch that gets merged (there's an origin branch), where the flow runs everything at the merge. "
          "To show that a new test fails without your change, pass its file in `paths` with `before_change=true`: "
          "it runs as it is now on the code from before the change, and the workspace isn't touched.")
@tells_errors
def run_tests(paths: Annotated[list[str] | None, "Test files or folders to run (pytest only)"] = None,
              keyword: Annotated[str, "pytest -k expression selecting tests by name"] = "",
              changed: Annotated[bool, "Run the tests belonging to the files changed so far"] = False,
              before_change: Annotated[bool, "Run the test files in `paths`, as they are now, on the other files as "
                                             "they were when the request started (pytest only)"] = False) -> str:
    if before_change:
        if changed or not paths:
            return "before_change needs the test files to run in paths (and not changed)"
        return _tests_before_change(paths, keyword)
    if paths or keyword or changed:
        return _targeted_tests(paths or [], keyword, changed)
    ask_if_named(test_command() or "")
    result = suite_result()
    if result["command"] is None:
        return result["summary"]
    compared = not result["ok"] and not result.get("unfinished")
    before = results_before(result["failing"]) if compared else baselines.get(workspace(), {})
    lines = [f"$ {result['command']}", f"Result: {result['summary']}"]
    # The result's own command may have pytest-xdist's -n in it
    if "failing" in before and before.get("command") == test_command() and not result.get("unfinished"):
        undecided = not_compared(result["failing"], before)
        new = sorted(set(result["failing"]) - set(before["failing"]) - set(undecided))
        if undecided:
            lines.append(f"Not compared: {why_not_compared(undecided)}")
        fixed = sorted(set(before["failing"]) - set(result["failing"]))
        if new:
            lines.append("New failures (not failing before the change): " + ", ".join(new))
        if fixed:
            lines.append("Fixed by the change: " + ", ".join(fixed))
        if before["failing"] and set(before["failing"]) & set(result["failing"]):
            lines.append("Failing before the change too: " + ", ".join(sorted(set(before["failing"]) & set(result["failing"]))))
    lines.append(result["output"])
    return "\n".join(lines)


_PYTEST_COUNTS = re.compile(r"(\d+)\s+(?:passed|failed|error|errors|skipped|xfailed|xpassed)\b")


def _pytest_test_count(summary: str) -> int | None:
    """Total number of tests reported in a pytest summary line, or None if not a pytest summary."""
    counts = _PYTEST_COUNTS.findall(summary)
    return sum(int(n) for n in counts) if counts else None


# A change's related tests when the merge can run the whole suite: more than RELATED_SERIAL files or
# RELATED_SERIAL_TESTS test functions of them run on up to RELATED_WORKERS cores (where the project has pytest-xdist),
# fewer when the machine's are taken (see share_of_cores), and so do the ones an agent picks with run_tests. The check's stop
# after RELATED_TIMEOUT seconds with what they found so far: a first look that takes that long isn't worth more, and the
# merge's run decides. Tests that can settle the change get more time on fewer cores, up to RELATED_PATIENCE times as
# much: cut short, they would cost a run of the whole suite
RELATED_SERIAL = 3
RELATED_SERIAL_TESTS = 50
RELATED_WORKERS = 4
RELATED_TIMEOUT = 120
RELATED_PATIENCE = 3


def known_failures() -> set[str]:
    """Failures the person said to leave as known issues for this request (see give_up)."""
    return set(baselines.get(workspace(), {}).get("known", []))


# How many times failing_again starts pytest before it gives up on the tests that are left
RERUN_RUNS = 12


def failing_again(folder: Path, tests: str, names: list[str], label: str,
                   unfinished: dict[str, str] | None = None) -> tuple[set[str], set[str], str]:
    """
    Run only these pytest tests in `folder`: those that fail, those it can't tell about (they don't exist there, or
    they couldn't run), and the output. A run of a few tests, so it doesn't wait for the full suite's turn, and takes a
    share of the cores once for all its runs. `unfinished` gets those it can't tell about because their run couldn't
    finish, with the reason.
    """
    parallel = len(names) > 1 and bool(parallel_option(tests))
    with share_of_cores(_workers(len(names)) if parallel else processes_of(tests), fixed=not parallel) as share:
        return _fail_again_on(folder, tests + (f" -n {share.cores}" if parallel and share.cores > 1 else ""), names, label,
                              unfinished if unfinished is not None else {})


def _fail_again_on(folder: Path, tests: str, names: list[str], label: str,
                   unfinished: dict[str, str]) -> tuple[set[str], set[str], str]:
    """failing_again, with the command for the cores it has."""
    # A parameter with a space in it is cut off in pytest's summary: run the test with all its parameters instead
    picked = {n: n if "[" not in n or n.endswith("]") else n.split("[")[0] for n in names}
    failing: set[str] = set()
    unknown: set[str] = set()
    outputs: list[str] = []
    waiting = [names]
    while waiting:
        some = waiting.pop(0)
        if len(outputs) == RERUN_RUNS:
            unknown.update(some)
            continue
        chosen = " ".join(shlex.quote(n) for n in dict.fromkeys(picked[n] for n in some))
        result = run_tests_in(folder, f"{tests} {chosen}", label)
        outputs.append(result["output"])
        failed = [n for n in some if n in result["failing"]]
        if result["ok"] or (result["code"] == 1 and result["failing"] and not result.get("stopped_early")):
            failing.update(failed)
            continue
        # pytest runs nothing when one name doesn't exist: set those it names aside, and run the rest
        missing = [n for n in some if any(path.endswith(f"/{picked[n]}") for path in result.get("not_found") or [])]
        rest = [n for n in some if n not in missing]
        if missing:
            unknown.update(missing)
            if rest:
                waiting.insert(0, rest)
        elif len(some) == 1 or result["code"] == 124:
            failing.update(failed)
            unknown.update(n for n in some if n not in failed)
            if result.get("unfinished"):
                unfinished.update({name: result["summary"] for name in some})
        else:
            # Something else stopped it, such as a file that doesn't import: halve them to find which
            waiting += [some[:len(some) // 2], some[len(some) // 2:]]
    return failing, unknown, "\n".join(outputs)
