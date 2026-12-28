# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import ast
import contextvars
import copy
import io
import json
import os
import re
import shlex
import shutil
import sys
import time
import tokenize
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any

from code_tools import commit_message, impact, last_change, review, rewind, suite_watch
from code_tools.diagnostics import tells_errors
from code_tools.ownership import note_outside
from code_tools.state import (
    SENSITIVE,
    TEST_TIMEOUT,
    _after_request,
    _baseline,
    _clip_middle,
    _is_git,
    _json,
    _passed_related,
    _plans,
    _processes,
    _progress,
    _resolve,
    _results,
    _run,
    _static_results,
    _step_log,
    _stop_flag,
    _targeted_results,
    _tree_state,
    _var,
    _var_raw,
    git_names,
    run_process,
    save_todos,
    workspace,
)
from code_tools.stopped_work import held_back, no_work_left, on_hold
from code_tools.suite_watch import NO_PROGRESS
from modulus.core import machine_lock
from modulus.core.branches import already_on, git, is_ancestor, landed_by_hand, merge_trees, work_start
from modulus.core.resources.human import PausableClock, ask_user, clocks_paused, pause_on_ask
from modulus.core.resources.tool import function
from modulus.core.scope import persons_words


def test_command() -> str | None:
    """The command that runs the workspace's tests: TEST_COMMAND if set, else one found from its files."""
    configured = os.environ.get("CODE_TEST_COMMAND") or _var("TEST_COMMAND")
    if configured:
        return configured
    root = workspace()
    # Test files at the top or one folder down count too: a small project often has test_app.py and nothing else
    loose_tests = any(root.glob("test_*.py")) or any(root.glob("*/test_*.py")) or any(root.glob("*_test.py"))
    if (root / "pyproject.toml").is_file() or (root / "pytest.ini").is_file() or (root / "tests").is_dir() \
            or (root / "setup.py").is_file() or loose_tests:
        # The repository's own virtualenv (or its origin checkout's when running in a git worktree),
        # else pytest on the PATH, else the Python that runs Modulus
        from modulus.core.resources.agent import ORIGIN_WORKSPACE
        roots = [root]
        origin = ORIGIN_WORKSPACE.get()
        if origin:
            origin_path = Path(origin)
            if origin_path != root:
                roots.append(origin_path)
        venv = next(
            (
                str(p)
                for base in roots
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


ESLINT_CONFIGS = (
    "eslint.config.js", "eslint.config.mjs", "eslint.config.cjs",
    ".eslintrc", ".eslintrc.js", ".eslintrc.cjs", ".eslintrc.json", ".eslintrc.yml", ".eslintrc.yaml",
)

# Static-check finding patterns: normalized as "path | rule code | message" (no line numbers)
_CHECK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # ruff: path/to/file.py:12:5: F401 [*] `os` imported but unused
    ("ruff", re.compile(r"^([^:\s][^:]*):(\d+):(\d+):\s+([A-Z]+\d+)\s+(.*)$")),
    # pyright output:   /path/file.py:12:5 - error: Message (reportGeneralTypeIssues)
    ("pyright", re.compile(r"^\s*([^:\s][^:]*):(\d+):(\d+)\s+-\s+(?:error|warning):\s+(.*?)(?:\s+\(([^)]+)\))?$")),
    # mypy: path/file.py:12: error: Message  [code]
    ("mypy", re.compile(r"^([^:\s][^:]*):(\d+)(?::\d+)?:\s+(?:error|warning):\s+(.*?)(?:\s+\[([^\]]+)\])?$")),
    # tsc: src/app.ts(12,5): error TS2322: Message
    ("tsc", re.compile(r"^([^(]+)\(\d+,\d+\):\s+(?:error|warning)\s+(TS\d+):\s+(.*)$")),
    # eslint: src/app.js:12:5: Message (rule-name)
    ("eslint", re.compile(r"^([^:\s][^:]*):(\d+):(\d+):\s+(.*?)\s+\(([^)]+)\)\s*$")),
)


def _find_tool(name: str) -> str | None:
    """Find an executable in the workspace's virtualenv (or origin worktree's), then on PATH."""
    from modulus.core.resources.agent import ORIGIN_WORKSPACE
    root = workspace()
    roots = [root]
    origin = ORIGIN_WORKSPACE.get()
    if origin:
        origin_path = Path(origin)
        if origin_path != root:
            roots.append(origin_path)
    for base in roots:
        for candidate in (base / ".venv/bin" / name, base / "venv/bin" / name):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return shlex.quote(str(candidate))
    return name if shutil.which(name) else None


def _venv_python(tool: str) -> str | None:
    """The Python next to a tool found in a virtualenv (.venv/bin/pyright -> .venv/bin/python), or None."""
    path = Path(shlex.split(tool)[0]) if tool else None
    if path is None or not path.is_absolute():
        return None
    python = path.parent / "python"
    return str(python) if python.is_file() and os.access(python, os.X_OK) else None


def _parse_configured_checks(raw) -> list[str] | None:
    """Parse CHECK_COMMANDS (list or string) into a list of commands, or None if unset."""
    if raw is None:
        return None
    if isinstance(raw, list):
        items = [str(c).strip() for c in raw if str(c).strip()]
        return items if items else None
    text = str(raw).strip()
    if not text:
        return None
    if text.lower() in ("off", "none"):
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(c).strip() for c in parsed if str(c).strip()]
        except ValueError:
            pass
    return [c.strip() for c in re.split(r"[;\n]+", text) if c.strip()]


def _command_available(command: str) -> tuple[bool, str]:
    """Check whether the executable for a configured static-check command is available."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return False, command
    if not parts:
        return False, command
    exe = parts[0]
    root = workspace()
    if "/" in exe:
        p = Path(exe) if Path(exe).is_absolute() else (root / exe)
        return (p.is_file() and os.access(p, os.X_OK)), exe
    if _find_tool(exe) is not None:
        return True, exe
    return False, exe


def check_commands() -> tuple[list[str], list[str]]:
    """
    Static-check commands for the workspace and any notes about skipped missing tools.
    Uses CODE_CHECK_COMMANDS / CHECK_COMMANDS when set, else detects from project config files.
    """
    env_val = os.environ.get("CODE_CHECK_COMMANDS")
    configured = _parse_configured_checks(env_val if env_val is not None else _var_raw("CHECK_COMMANDS"))
    notes: list[str] = []
    if configured is not None:
        commands: list[str] = []
        for cmd in configured:
            ok, exe = _command_available(cmd)
            if ok:
                commands.append(cmd)
            else:
                notes.append(f"{exe} not installed (skipped)")
        return commands, notes

    root = workspace()
    pyproject = ""
    if (root / "pyproject.toml").is_file():
        try:
            pyproject = (root / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
        except OSError:
            pyproject = ""

    commands = []
    if (root / "ruff.toml").is_file() or (root / ".ruff.toml").is_file() or "[tool.ruff]" in pyproject:
        tool = _find_tool("ruff")
        if tool:
            commands.append(f"{tool} check")
        else:
            notes.append("ruff not installed (skipped)")

    if (root / "pyrightconfig.json").is_file() or "[tool.pyright]" in pyproject:
        tool = _find_tool("pyright")
        if tool:
            # Told which Python to read packages from: run in a copy of the tree (the merge's re-check), it finds no
            # virtualenv of its own, and every third-party import reads as unresolved
            python = _venv_python(tool)
            commands.append(f"{tool} --pythonpath {shlex.quote(python)}" if python else tool)
        else:
            notes.append("pyright not installed (skipped)")

    if "[tool.mypy]" in pyproject or (root / "mypy.ini").is_file() or (root / ".mypy.ini").is_file():
        tool = _find_tool("mypy")
        if tool:
            commands.append(tool)
        else:
            notes.append("mypy not installed (skipped)")

    if (root / "tsconfig.json").is_file():
        if shutil.which("npx") and ((root / "node_modules/.bin/tsc").is_file() or shutil.which("tsc")):
            commands.append("npx tsc --noEmit")
        else:
            notes.append("tsc not installed (skipped)")

    if any((root / cfg).is_file() for cfg in ESLINT_CONFIGS):
        if shutil.which("npx") and ((root / "node_modules/.bin/eslint").is_file() or shutil.which("eslint")):
            commands.append("npx eslint")
        else:
            notes.append("eslint not installed (skipped)")

    return commands, notes


def _normalize_check_path(raw_path: str) -> str:
    root = workspace()
    p = raw_path.strip()
    if p.startswith("./"):
        p = p[2:]
    try:
        path_obj = Path(p)
        if path_obj.is_absolute():
            p = path_obj.resolve().relative_to(root).as_posix()
    except ValueError:
        pass
    return p


def _parse_check_findings(output: str) -> list[str]:
    """
    Extract static-check findings normalized as 'path | rule code | message' without line numbers, nor the workspace's
    own path in the message: the same finding reads the same in a copy of the tree.
    """
    findings: list[str] = []
    here = f"{workspace()}/"
    for line in output.splitlines():
        for kind, pat in _CHECK_PATTERNS:
            m = pat.match(line)
            if not m:
                continue
            if kind == "ruff":
                path, _, _, code, msg = m.groups()
            elif kind == "pyright":
                path, _, _, msg, code = m.groups()
                code = code or "pyright"
            elif kind == "mypy":
                path, _, msg, code = m.groups()
                code = code or "mypy"
            elif kind == "tsc":
                path, code, msg = m.groups()
            else:  # eslint
                path, _, _, msg, code = m.groups()
            findings.append(f"{_normalize_check_path(path)} | {code.strip()} | {msg.strip().replace(here, '')}")
            break
    return findings


def _check_tool_kind(command: str) -> str:
    """Identify a known tool from a command string, or 'custom'."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return "custom"
    if not parts:
        return "custom"
    head = Path(parts[0]).name
    if head == "npx" and len(parts) >= 2:
        head = parts[1]
    if head in ("ruff", "pyright", "mypy", "tsc", "eslint"):
        return head
    return "custom"


def _command_for_files(command: str, changed_files: list[str] | None) -> str | None:
    """
    Append relevant changed file paths to a static-check command when it accepts them.
    Returns None if no changed files apply to this tool (so it can be skipped).
    """
    if changed_files is None:
        return command
    root = workspace()
    existing = [f for f in changed_files if (root / f).is_file()]
    if not existing:
        return None
    kind = _check_tool_kind(command)
    if kind == "tsc":
        ts_files = [f for f in existing if Path(f).suffix.lower() in {".ts", ".tsx", ".mts", ".cts"} or f == "tsconfig.json"]
        return command if ts_files else None
    if kind in ("ruff", "pyright", "mypy"):
        targets = [f for f in existing if Path(f).suffix.lower() in {".py", ".pyi"}]
    elif kind == "eslint":
        targets = [f for f in existing if Path(f).suffix.lower() in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}]
    else:
        targets = existing
    if not targets:
        return None
    return f"{command} {' '.join(shlex.quote(f) for f in targets)}"


def _run_one_static_check(base_cmd: str, cmd: str, root: Path, stop, report) -> tuple[str, list[str], str]:
    if report is not None:
        report(f"running static check: {cmd}")
    try:
        code, out = run_process(cmd, root, 120, stop)
    except TimeoutError:
        code, out = 124, f"{base_cmd} didn't finish in 120s"
    parsed = _parse_check_findings(out)
    if code != 0 and not parsed:
        parsed = [f"{base_cmd} | exit-{code} | failed (exit code {code})"]
    formatted = f"$ {cmd}\n{out.strip()}" if out.strip() else ""
    return cmd, parsed, formatted


def _static_check_mutates(cmd: str) -> bool:
    tokens = shlex.split(cmd)
    return any(t in ("--fix", "--write", "-w", "format", "fmt") or t.startswith("--fix=") for t in tokens)


def _run_static_checks(changed_files: list[str] | None = None) -> dict:
    """Run configured or detected static checks in parallel (when read-only) and cache per tree state."""
    commands, notes = check_commands()
    if not commands:
        return {"commands": [], "findings": [], "output": "", "notes": notes}
    root = workspace()
    state = _tree_state()
    files_key = tuple(sorted(changed_files)) if changed_files is not None else None
    cache_key = (root, state, files_key)
    if state and cache_key in _static_results:
        return _static_results[cache_key]
    jobs: list[tuple[str, str]] = []
    for base_cmd in commands:
        cmd = _command_for_files(base_cmd, changed_files)
        if cmd is not None:
            jobs.append((base_cmd, cmd))
    report = _progress()
    stop = _stopping()
    if len(jobs) > 1 and not any(_static_check_mutates(cmd) for _, cmd in jobs):
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            futures = [
                pool.submit(contextvars.copy_context().run, _run_one_static_check, base, cmd, root, stop, report)
                for base, cmd in jobs
            ]
            outcomes = [f.result() for f in futures]
    else:
        outcomes = [_run_one_static_check(base, cmd, root, stop, report) for base, cmd in jobs]
    ran = [cmd for cmd, _, _ in outcomes]
    findings = [f for _, parsed, _ in outcomes for f in parsed]
    outputs = [out for _, _, out in outcomes if out]
    result = {
        "commands": ran,
        "findings": findings,
        "output": _clip_middle("\n\n".join(outputs), 6000) if outputs else "",
        "notes": notes,
    }
    if state and _tree_state() == state:
        _static_results[cache_key] = result
    return result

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


def _cached_targeted_run(cmd: str, state: str, drop_flaky: bool = False, limit: float | None = None,
                         parallel: bool = False, settles: bool = False) -> dict:
    """
    Run a targeted test command or reuse the cached result for this exact tree state. Past `limit` seconds it's
    stopped, and the result is what finished; without one it has to finish (see _run_tests_in). With `parallel` it runs
    on as many of RELATED_WORKERS cores as are free on the machine, and once more on one when none ran because of that.
    With `settles`, passing saves a run of the whole suite: on fewer cores it gets more time, so that a busy machine
    doesn't add full runs.
    """
    root = workspace()
    key = (root, state, cmd)
    # A run that has to finish isn't answered by one that ran out of time
    if state and key in _targeted_results and not (limit is None and _targeted_results[key].get("code") == 124):
        return _targeted_results[key]
    wanted = _workers(RELATED_WORKERS) if parallel else _processes_of(cmd)
    with _share(wanted, fixed=not parallel) as share:
        run_cmd = f"{cmd} -n {share.cores}" if parallel and share.cores > 1 else cmd
        if limit and parallel and settles:
            limit *= min(wanted / share.cores, RELATED_PATIENCE)

        def run(command: str) -> dict:
            return _run_tests_in(root, command, limit=limit, so_far=True) if limit else _run_tests_in(root, command)
        result = run(run_cmd)
        if run_cmd != cmd and (result["code"] == 5 or XDIST_MISMATCH in result["output"]):
            result = run(cmd)
        if drop_flaky:
            result = _drop_flaky(result)
    if state:
        _targeted_results[key] = result
    return result


# pytest-xdist runs nothing when its processes don't find the same tests (names made from a set, a time or a process ID).
# When none are left to run (exit code 5), it doesn't say how many were deselected
XDIST_MISMATCH = "Different tests were collected between gw"
# pytest command -> whether pytest-xdist loads with it (see _parallel)
_xdist: dict[str, bool] = {}


def _parallel(command: str) -> str:
    """
    The whole suite on every core: ` -n auto` when the command is pytest and the project has pytest-xdist, unless
    TEST_PARALLEL = "off" or the command already says how. For runs of some tests it only tells whether they can run on
    several cores (see _many_tests, _cached_targeted_run).
    """
    if "pytest" not in command or " -n " in f" {command} " or PYTEST_PROCESSES.search(command) \
            or (_var("TEST_PARALLEL") or "auto").lower() == "off":
        return ""
    if command not in _xdist:
        code, _ = _run([*shlex.split(command), "-p", "xdist", "--version"], 60)
        _xdist[command] = code == 0
    return " -n auto" if _xdist[command] else ""


WAITING_FOR_SUITE = "waiting for another session's full test run"


def _full_suite() -> machine_lock.MachineLock:
    """
    This machine's turn to run a whole test suite: one at a time across every Modulus session, since each takes
    every core and two at once make both slow and their timing-dependent tests fail. Waits for it, outside every
    time limit, saying so. Runs of a few tests take a share of the cores instead (see _share).
    """
    from modulus.core.resources.agent import running_agent

    if running_agent() is not None:
        # Its own background run holds the turn, and it couldn't stop that one while it waits here
        for pid, entry in list(_processes.items()):
            if entry.get("suite_in") == workspace() and entry["process"].poll() is None:
                raise ValueError(f"a full test run is already going in the background as {pid}: read_process(\"{pid}\", "
                                 f"wait=60) follows it, stop_process(\"{pid}\") stops it")
    report = _progress()
    try:
        return machine_lock.hold(machine_lock.FULL_TEST_RUN, stopped=_stopping(),
                                 on_wait=lambda: report(WAITING_FOR_SUITE) if report is not None else None)
    except OSError as e:
        if report is not None:
            report(f"not taking turns with other full test runs: {e}")
        return machine_lock.MachineLock(name=machine_lock.FULL_TEST_RUN, cores=machine_lock.cores())


def _processes_of(command: str) -> int:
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


def _share(wanted: int, fixed: bool = False) -> machine_lock.MachineLock:
    """
    Cores for a run of some tests, out of the ones every test run on this machine shares (see machine_lock.share). A
    `fixed` run uses `wanted` processes whatever it gets, so it waits for that many.
    """
    report = _progress()

    def waiting(for_full: bool) -> None:
        if report is not None:
            report("waiting for free cores, " + ("beside a full test run" if for_full else "which other tests are using")
                   + f" (at most {machine_lock.SHARE_WAIT:g}s)")
    return machine_lock.share(wanted, least=wanted if fixed else 1, stopped=_stopping(), on_wait=waiting)


def _counts(summary: str) -> dict[str, int]:
    """How many tests passed, failed (errors too) and were skipped, from pytest's summary; {} when it's not one."""
    found = {"passed": 0, "failed": 0, "skipped": 0}
    said = re.findall(r"(\d+) (passed|failed|errors?|skipped)\b", summary)
    for number, how in said:
        found["failed" if how.startswith("error") else how] += int(number)
    return found if said else {}


def _tests_fact(scope: str, result: dict | None = None, passed: bool | None = None) -> dict[str, Any]:
    """
    A test run as the `merge` event has it: its `scope` ("full", "related", or "none" when none ran), its `status`, and
    how many tests passed, failed and were skipped in it, when that's known. `passed`: it's a pass for the change, though
    tests that failed before too may be among the failed ones.
    """
    if result is None:
        return {"scope": "none"}
    stopped = result.get("unfinished") or result.get("cut") or result.get("code") == 124
    good = result["ok"] if passed is None else passed
    return {"scope": scope, "status": "stopped" if stopped else "passed" if good else "failed",
            **(result.get("counts") or {})}


def _test_run(skip_files: list[str] | None = None, skipped_count: int | None = None,
              skipped_counts: dict[str, int] | None = None) -> dict:
    """
    Run the tests on the files as they are now, or reuse the result for this exact state of the files. Without
    `skip_files`, which passed already, with `skipped_count` tests and those `skipped_counts` (see _counts).
    """
    command = test_command()
    if command is None:
        return {"command": None, "ok": True, "failing": [], "summary": "no test command found (set TEST_COMMAND)",
                "output": ""}
    state = _tree_state()
    key = (workspace(), state)
    if state and key in _results:
        return _results[key]
    run_cmd = command + _parallel(command)
    with _full_suite():
        now = _tree_state()
        if now != state:
            # The files changed while it waited: the result is for these, and what passed before says nothing about them
            state, key, skip_files = now, (workspace(), now), None
        if skip_files and "pytest" in command:
            ignores = " ".join(f"--ignore={shlex.quote(f)}" for f in skip_files)
            run_cmd = f"{run_cmd} {ignores}"
        result = _drop_flaky(_run_tests_in(workspace(), run_cmd))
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
        _results[key] = result
    return result


# What tells the tests a flow step's request was stopped (check, baseline and merge set it from their ctx)
_step_stopped: dict[str, Callable[[], bool]] = {}


def _watch_step(ctx) -> None:
    """Let what a flow step runs stop with its request, and show its progress in the step's log."""
    if ctx is not None and hasattr(ctx, "stopped"):
        _step_stopped["now"] = ctx.stopped
    else:
        _step_stopped.pop("now", None)
    if ctx is not None and hasattr(ctx, "log"):
        _step_log["now"] = ctx.log


# The merge step's own stop flag (see _merge_in_time), for this merge only: _step_stopped is shared by every task of
# the chat, and one task's merge running out of time must not stop another's check
_merge_stopped: contextvars.ContextVar[Callable[[], bool] | None] = contextvars.ContextVar(
    "modulus_merge_stopped", default=None)


def _stopping() -> Callable[[], bool] | None:
    """What tells a command run now to stop: the merge's request or limit, the running agent's request, or the step's."""
    return _merge_stopped.get() or _stop_flag() or _step_stopped.get("now")


# How long before the merge step's time limit the merge stops itself, at most (seconds): a stop is seen between git
# commands, and each takes a moment. Cleaning up isn't in it, since the clock stands still for that
MERGE_STOPS_EARLY = 30


@contextmanager
def _merge_in_time(ctx) -> Iterator[None]:
    """
    Stop what the merge runs a little before the step's time limit. The flow engine can only walk away from a step
    that runs out of time, leaving it to go on unseen: its tests running, its worktrees there, and the change still
    to be applied. Stopping itself, the merge cleans up and says where the work is, however long that takes: the
    step's clock stands still from then on.
    """
    limit = getattr(ctx, "timeout", None)
    if not limit:
        yield
        return
    clock, late = PausableClock(), False
    request_stopped = getattr(ctx, "stopped", lambda: False)
    with ExitStack() as cleaning_up:
        def stopped() -> bool:
            nonlocal late
            if not late and clock.elapsed() >= limit - min(MERGE_STOPS_EARLY, limit / 4):
                late = True
                cleaning_up.enter_context(clocks_paused())
            return late or request_stopped()

        token = _merge_stopped.set(stopped)
        try:
            with pause_on_ask(clock):
                yield
        finally:
            _merge_stopped.reset(token)


def failures(output: str) -> list[str]:
    """The names of the tests that failed, from pytest's output or another runner's."""
    found = PYTEST_FAILED.findall(output)
    if found:
        return found
    for pattern in OTHER_FAILED:
        found += [name for name in pattern.findall(output) if not name.startswith("Console")]
    return found


def _named_tests(changed: list[str]) -> list[str]:
    """
    Test files named for the changed files: changed test files themselves, and tests/test_<module>.py (or
    test_<module>.py next to it) for each changed module. Python only.
    """
    root = workspace()
    found: list[str] = []
    for name in changed:
        path = Path(name)
        if path.suffix != ".py":
            continue
        if path.name.startswith("test_") or path.name.endswith("_test.py"):
            candidates = [path]
        else:
            # Split packages are mirrored by tests/test_<package>_<module>.py (terminal/input.py)
            # or tests/test_<package>.py (flow/engine.py)
            candidates = [Path("tests") / f"test_{path.stem}.py", path.parent / f"test_{path.stem}.py",
                          path.parent / "tests" / f"test_{path.stem}.py",
                          Path("tests") / f"test_{path.parent.name}_{path.stem}.py"]
            if path.parent.name:
                candidates.append(Path("tests") / f"test_{path.parent.name}.py")
        found += [c.as_posix() for c in candidates if (root / c).is_file() and c.as_posix() not in found]
    return found


def related_selection(changed: list[str]) -> tuple[list[str], str | None]:
    """
    The tests a change can affect: the ones named for its files, then the ones that read a data file made from what it
    changed, then the ones that import its modules, directly or through others (both code_tools/impact.py), at most
    impact.RELATED_MAX files. Also why passing them isn't enough to settle the change (None when it is): a changed
    module or conftest.py no test reaches by import, code other than Python, or too many tests for a quick run.
    """
    return _selection(changed)[:2]


def _selection(changed: list[str]) -> tuple[list[str], str | None, dict[str, list[str]]]:
    """What related_selection says, and the tests that read a data file, by test file (see impact.recorded_tests)."""
    found = _named_tests(changed)
    # Folders git lists as untracked (a __pycache__/) and compiled files aren't part of the change
    changed = [name for name in changed if not name.endswith("/") and "__pycache__" not in Path(name).parts
               and Path(name).suffix not in (".pyc", ".pyo")]
    code = [name for name in changed if not is_doc_file(name) and not is_test_file(name)]
    since = _baseline.get(workspace(), {}).get("snapshot") or "HEAD"
    # Prompts may be Markdown or text, which is documentation elsewhere
    recorded = impact.recorded_tests(workspace(), since, [name for name in changed if not is_test_file(name)])
    found += [f for f in recorded if f not in found]
    graph = impact.affected_tests(workspace(), code)
    gap = None
    if graph is None:
        gap = "the repository's import graph couldn't be read"
    else:
        found += [f for f in graph[0] if f not in found]
        if graph[1]:
            gap = f"no test imports {', '.join(graph[1][:3])}"
    others = [name for name in code if Path(name).suffix != ".py"]
    conftest = [name for name in changed if Path(name).name == "conftest.py"]
    if conftest:
        gap = f"{conftest[0]} changes how the tests beside it run"
    elif others and gap is None:
        gap = f"the import graph doesn't cover {', '.join(others[:3])}"
    if len(found) > impact.RELATED_MAX:
        found = _changed_first(found, changed)[:impact.RELATED_MAX]
        gap = f"the change reaches more than {impact.RELATED_MAX} test files"
    return found, gap, recorded


def _changed_first(files: list[str], changed: list[str]) -> list[str]:
    """Test files with the ones the change itself touches first, else in the order they were."""
    return sorted(files, key=lambda name: name not in changed)


def _first_look(files: list[str], changed: list[str], counts: dict[str, int],
                recorded: dict[str, list[str]] | None = None) -> list[str]:
    """
    The related tests worth running when the whole suite runs at the merge anyway: the ones that read a data file made
    from what changed (`recorded`, see impact.recorded_tests), up to RECORDED_TESTS test functions, then the change's own
    test files, then the nearest others up to FIRST_LOOK_SHARE of the suite's test functions (FIRST_LOOK_TESTS in a small
    suite), those first ones included. `counts` is each test file's number of them. A file with a few tests among the first
    is the last of the others: with room left it runs whole.
    """
    room = max(FIRST_LOOK_TESTS, sum(counts.values()) * FIRST_LOOK_SHARE)
    first: dict[str, list[str]] = {}
    left = RECORDED_TESTS
    for name, tests in (recorded or {}).items():
        size = min(len(tests), left) if tests else max(counts.get(name, 0), 1)
        if 0 < size <= left:
            first[name] = tests[:size] or [name]
            left -= size
    room -= RECORDED_TESTS - left
    own = {*changed, *_named_tests(changed)}     # these run whole
    split = [name for name in files if name in first and name not in own]
    picked: list[str] = []
    for name in [*_changed_first([name for name in files if name not in split], changed),
                 *(name for name in split if first[name] != [name])]:
        room -= counts.get(name, 0)
        if picked and room < 0 and name not in changed:
            break
        picked.append(name)
    ahead = [test for name, tests in first.items() if name not in picked for test in tests]
    return [*ahead, *(name for name in picked if name in split), *(name for name in picked if name not in split)]


def _files_of(tests: list[str]) -> list[str]:
    """The test files of some tests, each a file or one test in it (tests/test_a.py::test_x)."""
    return list(dict.fromkeys(name.split("::")[0] for name in tests))


def _tests_changed_since(tree: str, now: str) -> list[str] | None:
    """The test files added or changed between two git trees (see _files_tree), or None when git can't tell."""
    names = git_names("diff", "--name-only", "--no-renames", "--diff-filter=d", "-z", tree, now)
    return None if names is None else [
        name for name in names if Path(name).suffix == ".py"
        and (Path(name).stem.startswith("test_") or Path(name).stem.endswith("_test"))]


def related_tests(changed: list[str]) -> list[str]:
    """Test files a change can affect, nearest first (see related_selection)."""
    return related_selection(changed)[0]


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


def _run_tests_in(folder: Path, command: str, label: str | None = None, limit: float | None = None,
                  so_far: bool = False) -> dict:
    """
    Run a test command in a folder, for at most `limit` seconds. Without a limit the run has to finish: pytest goes on
    for as long as its tests do (see suite_watch), outside the time limits around it, and one that's ended is
    "unfinished" in the result, which says nothing about what passes or fails. Any other command gets TEST_TIMEOUT
    seconds. With `so_far`, a verbose pytest run stopped at its limit gives the tests that finished: "cut" in the
    result, which is never ok, since the others didn't run. Takes the cores the command uses first, unless the caller
    did (_share, _full_suite); that wait isn't in the limit.
    """
    with _share(_processes_of(command), fixed=True):
        return _run_tests_now(folder, command, label, limit, so_far)


def _no_progress() -> float:
    """TEST_NO_PROGRESS: seconds a run that has to finish may go without a test finishing."""
    try:
        seconds = float(_var("TEST_NO_PROGRESS") or NO_PROGRESS)
    except ValueError:
        return NO_PROGRESS
    return seconds if seconds > 0 else NO_PROGRESS


def _run_tests_now(folder: Path, command: str, label: str | None, limit: float | None, so_far: bool) -> dict:
    """_run_tests_in, once it has its cores."""
    import tempfile

    report = _progress()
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
            code, output = run_process(command, folder, seconds, _stopping(), env=test_env, **watching)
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
                    "output": _clip_middle(str(e).rstrip(), 6000), "stopped_early": True, "not_found": []}
        output, code = f"the tests didn't finish in {seconds:g}s", 124
        unnamed = output
    failing = sorted(set(failures(output)))
    summaries = PYTEST_SUMMARY.findall(output)
    summary = summaries[-1] if summaries else unnamed
    return {"command": command, "ok": code == 0, "code": code, "failing": failing, "summary": summary,
            "test_count": _pytest_test_count(summary), "counts": _counts(summary) if "pytest" in command else {},
            "output": _clip_middle(output, 6000),
            "ending": _ending(output) if code not in (0, 124) else "",
            "stopped_early": bool(PYTEST_STOPPED_EARLY.search(output)), "not_found": PYTEST_NOT_FOUND.findall(output)}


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
    again = _run_tests_in(workspace(), f"{command} {' '.join(shlex.quote(f) for f in failing)}",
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
    before = _baseline.get(root, {})
    folder = Path(tempfile.mkdtemp(prefix="modulus-baseline-"))
    try:
        if _run(["git", "worktree", "add", "--detach", "--quiet", str(folder), before["snapshot"]], 120)[0] != 0:
            yield None
            return
        # The worktree holds the whole repository: a workspace that's a folder inside it is that folder there too
        base = folder / _run(["git", "rev-parse", "--show-prefix"], 10)[1].strip()
        base.mkdir(parents=True, exist_ok=True)
        # Files git doesn't track yet aren't in the snapshot: copy the ones there were before the change
        for name in [*before.get("untracked", []), *(current or [])]:
            source, target = root / name, base / name
            if source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        yield base
    finally:
        _run(["git", "worktree", "remove", "--force", str(folder)], 60)
        shutil.rmtree(folder, ignore_errors=True)


def _on_snapshot(command: str, current: list[str] | None = None, limit: float | None = None) -> dict | None:
    """Run a test command on the baseline's snapshot (see _snapshot_tree): None if it can't be made."""
    with _snapshot_tree(current) as base:
        return _run_tests_in(base, command, limit=limit) if base is not None else None


def _before(failing: list[str] | None = None, related: bool = False) -> dict:
    """
    The tests' results before the change, worked out only when they're needed (something fails now):
    run on the baseline's snapshot in a temporary git worktree, so the change in the workspace stays as
    it is. Results already known for that state of the files are reused. Given the pytest tests that fail
    now (a few), only those run there: whether they failed before is all a check needs, in seconds rather
    than a second run of the whole suite. With `related`, the failing tests come from a run of only the change's own
    tests, and this never runs the whole suite either: a test that isn't there before the change didn't fail there.
    When a run there couldn't finish, "undecided" has the tests it was about, each with the reason ("" for a whole run):
    they aren't known to be old failures or new ones (see _not_compared). It isn't tried again for the same request.
    """
    root = workspace()
    before = _baseline.get(root, {})
    if "failing" in before or not before.get("snapshot"):
        return before
    command = test_command()
    # Callers get here only after a test run that found a command
    assert command is not None
    cached = _results.get((root, before.get("state")))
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
                    old = _failing_again(base, command, unknown, " (the failing tests, on the files from before the "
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
            with _full_suite():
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


def _not_compared(names: Iterable[str], before: dict) -> dict[str, str]:
    """Those of these failing tests that _before couldn't compare, each with the reason."""
    undecided = before.get("undecided") or {}
    return {name: undecided[name] for name in names if name in undecided and name not in before.get("failing", [])}


def _why_not_compared(undecided: dict[str, str], where: str = "before the change") -> str:
    """What to say of failures that couldn't be compared."""
    named = sorted(name for name in undecided if name)
    more = f" and {len(named) - 20} more" if len(named) > 20 else ""
    which = f"these failed {where} too: {', '.join(named[:20])}{more}" if named else f"the tests failed {where} too"
    return f"it can't be told whether {which} (there, {'; '.join(dict.fromkeys(undecided.values()))})"


def _many_tests(files: list[str], counts: dict[str, int]) -> bool:
    """Whether these tests are worth starting several processes for, given each test file's number of test functions."""
    return len(_files_of(files)) > RELATED_SERIAL or sum(counts.get(f, "::" in f) for f in files) > RELATED_SERIAL_TESTS


def _tests_named(names: list[str], counts: dict[str, int]) -> list[str]:
    """The test files and single tests that some paths stand for, named as in `counts`: a folder is the files in it."""
    found: list[str] = []
    for name in names:
        file, *test = name.split("::", 1)
        full = _resolve(file)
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
        _resolve(name)
    skip_slow = changed and not paths
    args = " ".join(shlex.quote(f) for f in files) + (f" -k {shlex.quote(keyword)}" if keyword else "")
    marker_arg = " -m 'not slow'" if skip_slow else ""
    cmd = f"{command}{marker_arg} {args}".strip()
    counts = impact.test_counts(workspace())
    parallel = _many_tests(_tests_named(files or ["."], counts), counts) and bool(_parallel(command))
    # A test that fails only beside others would send the agent after a bug its change doesn't have
    result = _cached_targeted_run(cmd, _tree_state(), drop_flaky=parallel, limit=TEST_TIMEOUT, parallel=parallel)
    on_several = parallel and _processes_of(result["command"]) > 1
    deselected_match = re.search(r"\b(\d+) deselected\b", result["output"]) if skip_slow else None
    deselected = int(deselected_match.group(1)) if deselected_match else 0
    if skip_slow and result["code"] == 5 and deselected > 0:
        result["ok"] = True
    before = _baseline.get(workspace(), {})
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
    before = _baseline.get(root, {})
    if not before.get("snapshot"):
        return "can't run tests on the code from before the change: there's no git snapshot from the start of the request"
    copied: list[str] = []
    args: list[str] = []
    for name in paths:
        # A test's own name can follow its file: tests/test_a.py::test_x
        file, *test = name.split("::", 1)
        full = _resolve(file)
        rel = full.relative_to(root).as_posix()
        if full.is_dir():
            listed = _run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", rel], 30)[1]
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
    result = _test_run()
    if result["command"] is None:
        return result["summary"]
    compared = not result["ok"] and not result.get("unfinished")
    before = _before(result["failing"]) if compared else _baseline.get(workspace(), {})
    lines = [f"$ {result['command']}", f"Result: {result['summary']}"]
    # The result's own command may have pytest-xdist's -n in it
    if "failing" in before and before.get("command") == test_command() and not result.get("unfinished"):
        undecided = _not_compared(result["failing"], before)
        new = sorted(set(result["failing"]) - set(before["failing"]) - set(undecided))
        if undecided:
            lines.append(f"Not compared: {_why_not_compared(undecided)}")
        fixed = sorted(set(before["failing"]) - set(result["failing"]))
        if new:
            lines.append("New failures (not failing before the change): " + ", ".join(new))
        if fixed:
            lines.append("Fixed by the change: " + ", ".join(fixed))
        if before["failing"] and set(before["failing"]) & set(result["failing"]):
            lines.append("Failing before the change too: " + ", ".join(sorted(set(before["failing"]) & set(result["failing"]))))
    lines.append(result["output"])
    return "\n".join(lines)

PREFIXES = {"@ask": "ask", "@quick": "quick", "@task": "task", "@deep": "task", "@plan": "plan"}
# Answers that approve a @plan request's plan
APPROVALS = {"approve", "approved", "yes", "y", "ok", "go", "go ahead", "lgtm", "do it"}
# Short read-only git inspection requests handled directly by code_ask without a triage call or baseline
_ASK_RE = re.compile(r"^(?:git\s+)?(?:status|diff|log)[\s.!?]*$", re.IGNORECASE)
# Short commit requests handled directly by code_quick without a triage call or the lead agent
_QUICK_RE = re.compile(
    r"^(?:please\s+)?commit(?:\s+(?:this|these(?:\s+changes)?|all(?:\s+changes)?|the\s+changes|everything|and\s+push))?[\s.!?]*$",
    re.IGNORECASE,
)


def route_rules(text: str) -> str:
    """
    The route a request's own words settle: a leading @ask, @quick or @task (@deep) picks it,
    short read-only git checks go straight to ask, and short commit requests go straight to quick;
    anything else goes to the triage agent. JSON: {"route": "ask" | "quick" | "task" | "triage", "how": ...}.
    """
    stripped = persons_words(text).strip()
    if (
        stripped.startswith("[automatic]")
        or stripped.startswith("[agent-started")
        or stripped.startswith("[from session ")
    ):
        return json.dumps({"route": "task", "how": "automatic, agent-started, or inter-session message"})
    first = stripped.split(maxsplit=1)[0].lower() if stripped else ""
    if first in PREFIXES:
        return json.dumps({"route": PREFIXES[first], "how": f"the request starts with {first}"})
    if _ASK_RE.match(stripped):
        return json.dumps({"route": "ask", "how": "short read-only git request"})
    if _QUICK_RE.match(stripped):
        return json.dumps({"route": "quick", "how": "short commit request"})
    return json.dumps({"route": "triage", "how": "no prefix: the triage agent decides"})


ROUTES = ("ask", "quick", "task", "plan")
# The triage agent must be at least this sure to send a request to a smaller route than "task"
MIN_CONFIDENCE = 0.5

def route(text: str, ctx) -> str:
    """
    The route to take, from the rules (a prefix) or the triage agent. Anything that can't be read, an
    unknown route, a triage agent that failed, or one that isn't sure enough goes to the lead agent.
    JSON: {"route": "ask" | "quick" | "task", "how": why}, and for a question "last_change", the conversation's last
    change as whoever made it described it (last_change.py): the ask agent reads this in its message.
    """
    picked = _pick_route(ctx)
    if picked["route"] == "ask" and not _ASK_RE.match(str(getattr(ctx, "request", "") or "").strip()):
        change = last_change.brief(ctx)
        if change:
            picked["last_change"] = change
    return json.dumps(picked)


def _pick_route(ctx) -> dict[str, Any]:
    rules = _json(ctx.outputs.get("rules"))
    if rules.get("route") in ROUTES:
        return {"route": rules["route"], "how": rules.get("how", "rules")}
    triage_routes = ("ask", "quick", "task")
    answer = ctx.outputs.get("triage")
    if not answer:
        return {"route": "task", "how": "the triage agent failed, so the lead agent takes it"}
    triage = _json(answer)
    picked = str(triage.get("route", "")).lower()
    if picked not in triage_routes:
        return {"route": "task", "how": f"couldn't read the triage agent's answer: {answer[:200]!r}"}
    try:
        confidence = float(triage.get("confidence", 0))
    except (TypeError, ValueError):
        confidence = 0.0
    if picked != "task" and confidence < MIN_CONFIDENCE:
        return {"route": "task", "how": f"triage said {picked} but only {confidence:.2f} sure"}
    return {"route": picked, "how": f"triage: {triage.get('reason', '')}".strip(), "confidence": confidence}


def _route_from(ctx) -> str:
    """The route the route step settled on (task when it can't be read)."""
    picked = _json(ctx.outputs.get("route")).get("route")
    return picked if picked in ROUTES else "task"


def _handed_over(ctx) -> dict[str, str] | None:
    """What the person agreed the quick agent does for a question, and what the ask agent found before that."""
    agreed = [call for call in ctx.tool_calls.get("ask", []) if call["name"] == "hand_over" and not call["is_error"]]
    if not agreed:
        return None
    # From the call's result ("ask hands over to quick: <what>"), which has it as the person was shown it
    return {"the_person_agreed_to": agreed[-1]["result"].partition(": ")[2],
            "ask_found": (ctx.outputs.get("ask") or "")[:3000]}


def _carried_base() -> str | None:
    """The commit this flow branch left the origin branch at, when it already has commits of an earlier request."""
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE

    origin = ORIGIN_BRANCH.get()
    if not origin or not ORIGIN_WORKSPACE.get() or not _is_git():
        return None
    # A worktree started from a snapshot of the person's uncommitted files is one commit ahead of their branch:
    # that commit is their work, not an earlier request's, so commits are counted from it
    start = ORIGIN_BASE.get() or origin
    code, ahead = _run(["git", "rev-list", "--count", f"{start}..HEAD"], 10)
    if code != 0 or ahead.strip() == "0":
        return None
    # Without what the origin branch brought in, when it was merged into this one since
    return work_start(workspace(), origin, ORIGIN_BASE.get())


def _nothing_of_before() -> bool:
    """Whether the branch is sure to have no work of an earlier request."""
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE

    origin = ORIGIN_BRANCH.get()
    if not origin or not ORIGIN_WORKSPACE.get() or not _is_git():
        return False
    ahead = _run(["git", "rev-list", "--count", f"{ORIGIN_BASE.get() or origin}..HEAD"], 10)
    status = _run(["git", "status", "--porcelain"], 30)
    return (ahead[0], ahead[1].strip()) == (0, "0") and (status[0], status[1].strip()) == (0, "")


def _static_checks_at(commit: str) -> dict | None:
    """The static checks' findings on the files as they were at `commit`, in a temporary git worktree (None: no worktree)."""
    import tempfile

    from modulus.core.resources.agent import WORKSPACE_OVERRIDE

    nothing = {"commands": [], "findings": [], "output": "", "notes": []}
    if not check_commands()[0]:
        return nothing
    folder = Path(tempfile.mkdtemp(prefix="modulus-baseline-"))
    try:
        if _run(["git", "worktree", "add", "--detach", "--quiet", str(folder), commit], 120)[0] != 0:
            return None
        token = WORKSPACE_OVERRIDE.set(str(folder))
        try:
            return _run_static_checks()
        finally:
            WORKSPACE_OVERRIDE.reset(token)
    finally:
        _run(["git", "worktree", "remove", "--force", str(folder)], 60)
        shutil.rmtree(folder, ignore_errors=True)


def _snapshot_has_everything(before: dict) -> bool:
    """
    Whether the static checks can run on the baseline's snapshot later, with the findings they'd have now. Only in a
    flow's own worktree: in the person's folder they may need files git ignores (node_modules, generated code), which a
    checkout of the snapshot lacks. Files git doesn't track yet aren't in the snapshot either.
    """
    from modulus.core.resources.agent import ORIGIN_WORKSPACE

    origin = ORIGIN_WORKSPACE.get()
    return bool(origin and Path(origin).resolve() != workspace() and before["snapshot"] and not before["untracked"])


def _findings_before(before: dict) -> list[str] | None:
    """The static checks' findings before the change, worked out when first needed. None when they can't be."""
    if "check_findings" not in before and before.get("snapshot"):
        static = _static_checks_at(before["snapshot"])
        if static is None:
            return None
        before["check_findings"] = static["findings"]
    return before.get("check_findings", [])


def baseline(text: str, ctx) -> str:
    """
    Before a change: note the state of the files (a git snapshot, made without touching anything), so
    only failures the change causes count. Neither the tests nor the static checks are run now: after the change they
    run once, and only if something fails are they run on this snapshot too (see _before and _findings_before). Outside
    a git repository there's no snapshot, so they run now, and so do the static checks where the snapshot isn't enough
    for them (see _snapshot_has_everything). JSON with the route to take, and for a question the ask agent handed
    over (hand_over in meta.py), what the person said yes to and what ask found.
    """
    route = _route_from(ctx)
    handed_over = _handed_over(ctx) if route == "ask" else None
    if handed_over:
        route = "quick"
    root = workspace()
    _watch_step(ctx)
    # A new task: the last one's todo list and plan don't apply to it
    save_todos(root, [])
    _plans.pop(root, None)
    if route == "plan":
        _plans[root] = "pending"
    stopped = ctx.stopped if ctx is not None and hasattr(ctx, "stopped") else (lambda: False)
    if stopped():
        return json.dumps({"route": route, "tests_before_the_change": "cancelled"})
    state = _tree_state()
    if stopped():
        return json.dumps({"route": route, "tests_before_the_change": "cancelled"})
    _baseline[root] = {"state": state, "snapshot": _snapshot(), "untracked": _untracked(), "at": time.time(),
                       "start": state}
    rewind.begin_request(_baseline[root]["at"], getattr(ctx, "session_id", None))
    if on_hold() and _nothing_of_before():
        no_work_left()
    base = _carried_base()
    if base:
        # An earlier request's unmerged work is on this branch: none of it was checked, so it counts as this change
        _baseline[root].update(state=f"commit:{base}", snapshot=base, untracked=[])
        state = None
    if not base and not stopped() and not _snapshot_has_everything(_baseline[root]):
        _baseline[root]["check_findings"] = _run_static_checks()["findings"]
    known = _results.get((root, state)) if state else None
    if known is not None:
        _baseline[root].update(command=known["command"], failing=known["failing"], ok=known["ok"],
                               summary=known["summary"], test_count=known.get("test_count"))
    elif not state and not base and not stopped() and (_var("TEST_BASELINE") or "true").lower() != "false":
        result = _test_run()
        _baseline[root].update(command=result["command"], failing=result["failing"], ok=result["ok"],
                               summary=result["summary"], test_count=result.get("test_count"))
    tests = _baseline[root].get("summary") or "run after the change (and before it only if something fails)"
    if _baseline[root].get("failing"):
        tests += f"; failing already: {', '.join(_baseline[root]['failing'][:20])}"
    report: dict[str, object] = {"route": route, "tests_before_the_change": tests}
    if handed_over:
        report["handed_over"] = handed_over
    if route == "plan":
        report["plan_first"] = ("The person asked for a plan first. Explore without changing anything, then write the "
                                "plan (what changes where, and how you'll check it) and ask them to approve it with "
                                "ask_user, choices \"approve\" and \"change it\". Files can't change until they approve. "
                                "If they want changes, revise the plan and ask again; once approved, carry it out.")
    return json.dumps(report)


# Changes of at least this many lines, tests not counted, are reviewed before the code agent reports (REVIEW_LINES
# in [vars]; 0: never), at most REVIEW_ROUNDS times per request: after that the tests decide, since each review
# costs a slow, careful model's turns and later rounds tend to find smaller things
REVIEW_LINES = 60
REVIEW_ROUNDS = 1
# How much of the diff the reviewer gets in its input, so it doesn't spend turns reading it
REVIEW_DIFF_CHARS = 40000

# Patterns that weaken tests when removed from or added to a test file's diff since the baseline.
# Any match sends the change to the reviewer regardless of size (still capped by REVIEW_ROUNDS).
TEST_REMOVED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("removed assertion", re.compile(r"^\s*assert\b")),
    ("removed assertion", re.compile(r"self\.assert\w+\(")),
    ("removed assertion", re.compile(r"pytest\.raises")),
    ("removed assertion", re.compile(r"expect\(")),
    ("removed test", re.compile(r"^\s*(?:async\s+)?def\s+test_")),
    ("removed test", re.compile(r"\b(?:it|test)\s*\(")),
)
TEST_ADDED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("added skip/xfail", re.compile(r"pytest\.mark\.(?:skip|skipif|xfail)\b")),
    ("added skip/xfail", re.compile(r"\b(?:skipif|xfail)\b")),
    ("added skip/xfail", re.compile(r"pytest\.skip\(")),
    ("added skip/xfail", re.compile(r"unittest\.skip")),
    ("added skip/xfail", re.compile(r"\.(?:skip|only)\(")),
)
_PYTEST_COUNTS = re.compile(r"(\d+)\s+(?:passed|failed|error|errors|skipped|xfailed|xpassed)\b")
_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _pytest_test_count(summary: str) -> int | None:
    """Total number of tests reported in a pytest summary line, or None if not a pytest summary."""
    counts = _PYTEST_COUNTS.findall(summary)
    return sum(int(n) for n in counts) if counts else None


def _parametrize_case_count(source: str) -> int | None:
    """Total number of literal cases across @pytest.mark.parametrize decorators, or None on syntax error."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    total = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_param = (
            (isinstance(func, ast.Attribute) and func.attr == "parametrize")
            or (isinstance(func, ast.Name) and func.id == "parametrize")
        )
        if not is_param:
            continue
        argvalues = node.args[1] if len(node.args) >= 2 else None
        if argvalues is None:
            for kw in node.keywords:
                if kw.arg == "argvalues":
                    argvalues = kw.value
                    break
        if isinstance(argvalues, (ast.List, ast.Tuple, ast.Set)):
            total += len(argvalues.elts)
    return total


_OPPOSITE: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In}


def _claims(test: ast.expr, holds: bool = True) -> list[str]:
    """What is claimed by saying that `test` holds, or that it doesn't: `a is b` and the opposite of `a is not b` are the same."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return _claims(test.operand, not holds)
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And if holds else ast.Or):
        return [claim for value in test.values for claim in _claims(value, holds)]
    if not holds and isinstance(test, ast.Compare) and len(test.ops) == 1 and type(test.ops[0]) in _OPPOSITE:
        test, holds = ast.Compare(test.left, [_OPPOSITE[type(test.ops[0])]()], test.comparators), True
    return [f"{'holds' if holds else 'fails'}: {ast.dump(test)}"]


def _own_nodes(body: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """The nodes of `body` without what is inside the functions and classes it defines."""
    for node in body:
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            yield from _own_nodes(ast.iter_child_nodes(node))


def _assigned(node: ast.stmt) -> tuple[str, ast.expr] | None:
    """The name and value of a statement that only gives one name a value."""
    target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else \
        node.target if isinstance(node, ast.AnnAssign) else None
    value = node.value if isinstance(node, (ast.Assign, ast.AnnAssign)) else None
    return (target.id, value) if isinstance(target, ast.Name) and value is not None else None


def _table_rows(table: ast.expr, *scopes: list[ast.stmt]) -> Counter[str] | None:
    """
    The rows of a table that is written out, as lists, their sum or the lines of a text, or of a name given one in the first
    of `scopes` that has it. None when they can't be told for sure: a row that uses a name (pytest.param too), or a list
    that something else than a loop or a table uses, and so may change.
    """
    rows: Counter[str] = Counter()
    if isinstance(table, ast.BinOp) and isinstance(table.op, ast.Add):
        left, right = _table_rows(table.left, *scopes), _table_rows(table.right, *scopes)
        return left + right if left is not None and right is not None else None
    if isinstance(table, ast.Call):
        text = next((node.value for node in ast.walk(table) if isinstance(node, ast.Constant)), None)
        return Counter(ast.dump(ast.Constant(line)) for line in text.strip().splitlines()) \
            if isinstance(text, str) and ast.unparse(table) == ast.unparse(ast.parse(f"{text!r}.strip().splitlines()")) else None
    if isinstance(table, (ast.List, ast.Tuple, ast.Set)):
        for row in table.elts:
            if isinstance(row, ast.Starred):
                more = _table_rows(row.value, *scopes)
                if more is None:
                    return None
                rows += more
            elif any(isinstance(node, ast.Name) for node in ast.walk(row)):
                return None
            else:
                rows[ast.dump(row)] += 1
        return rows
    if not isinstance(table, ast.Name):
        return None
    for body in scopes:
        bound = sum(isinstance(node, ast.Name) and node.id == table.id and not isinstance(node.ctx, ast.Load)
                    for node in _own_nodes(body))
        if not bound:
            continue
        # Given a value once, and more with `+=` only before anything uses it
        first = next((place for place, one in enumerate(body) if (_assigned(one) or [None])[0] == table.id), None)
        if first is None:
            return None
        values = [(_assigned(body[first]) or ("", table))[1]]
        last = first
        for place, one in enumerate(body):
            if place > first and isinstance(one, ast.AugAssign) and isinstance(one.op, ast.Add) \
                    and ast.unparse(one.target) == table.id:
                values.append(one.value)
                last = place
        early = any(isinstance(node, ast.Name) and node.id == table.id and isinstance(node.ctx, ast.Load)
                    for one in body[:last] for node in ast.walk(one))
        nodes = [node for one in body for node in ast.walk(one)]
        only_read: list[ast.expr] = []
        for node in nodes:
            if isinstance(node, (ast.For, ast.comprehension)):
                only_read.append(node.iter)
            elif isinstance(node, ast.Starred):
                only_read.append(node.value)
            elif isinstance(node, ast.BinOp):
                only_read += [node.left, node.right]
            elif isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] in ("parametrize", "product", "sampled_from"):
                only_read += node.args
        changed = any(isinstance(node, ast.Global) and table.id in node.names
                      or isinstance(node, ast.Name) and node.id == table.id and isinstance(node.ctx, ast.Load)
                      and not any(node is one for one in only_read) for node in nodes)
        if early or changed or bound != len(values):
            return None
        for value in values:
            more = _table_rows(value, *scopes)
            if more is None:
                return None
            rows += more
        return rows
    return None


def _tables(test: ast.FunctionDef | ast.AsyncFunctionDef,
            *scopes: list[ast.stmt]) -> tuple[dict[tuple[str, ...], Counter[str]], list[str]] | None:
    """The rows of a test's parametrize decorators by the arguments they fill, and its other decorators. None: can't tell."""
    tables: dict[tuple[str, ...], Counter[str]] = {}
    others: list[str] = []
    for decorator in test.decorator_list:
        if not (isinstance(decorator, ast.Call) and ast.unparse(decorator.func).split(".")[-1] == "parametrize"):
            others.append(ast.dump(decorator))
            continue
        if len(decorator.args) != 2 or any(keyword.arg != "ids" for keyword in decorator.keywords):
            return None
        try:
            names = ast.literal_eval(decorator.args[0])
        except (ValueError, TypeError):
            return None
        names = names.split(",") if isinstance(names, str) else names if isinstance(names, (list, tuple)) and len(names) > 1 else []
        rows = _table_rows(decorator.args[1], *scopes)
        if not rows or not names or not all(isinstance(name, str) for name in names):
            return None        # with one name in a list, pytest unpacks each row
        tables[tuple(name.strip() for name in names)] = rows
    return tables, others


def _loops_over(loops: list[tuple[ast.expr, ast.expr]], tables: dict[tuple[str, ...], Counter[str]],
                *scopes: list[ast.stmt]) -> bool:
    """Whether nested loops, each a target and what it goes over, go over every row of each table once, and nothing else."""
    pairs: list[tuple[ast.expr, ast.expr]] = []
    for target, over in loops:
        if isinstance(over, ast.Call) and ast.unparse(over.func) in ("product", "itertools.product") and not over.keywords \
                and isinstance(target, ast.Tuple) and len(target.elts) == len(over.args):
            pairs += zip(target.elts, over.args, strict=True)
        else:
            pairs.append((target, over))
    left = dict(tables)
    for target, over in pairs:
        if isinstance(target, ast.Tuple) and len(target.elts) == 1:
            return False
        names = tuple(ast.unparse(name) for name in (target.elts if isinstance(target, ast.Tuple) else [target]))
        rows, wanted = _table_rows(over, *scopes), left.pop(names, None)
        if rows is None or wanted is None or not wanted <= rows:
            return False
    return not left


class _WithoutWalrus(ast.NodeTransformer):
    """`(got := f(x))` as `f(x)`, unless the old test used that name for something."""

    def __init__(self, used: set[str]) -> None:
        self.used = used

    def visit_NamedExpr(self, node: ast.NamedExpr) -> ast.AST:
        return self.generic_visit(node) if node.target.id in self.used else self.visit(node.value)


def _became_loop(old: ast.FunctionDef | ast.AsyncFunctionDef, new: ast.FunctionDef | ast.AsyncFunctionDef,
                 old_scopes: tuple[list[ast.stmt], ...], new_module: list[ast.stmt]) -> int | None:
    """
    How many cases the parametrized test `old` had, when `new` surely checks the same in a loop over the same rows. Its
    statements and assertions have to be the old ones, in their order. Only an assertion may be written the other way
    round, as the condition that collects a wrong case in a list the test asserts to be empty after the loop. All of it
    has to be in the loop, without fixtures: what the cases share now, one of them could hide from the next.
    """
    read = _tables(old, *old_scopes)
    if read is None or not read[0] or type(old) is not type(new) or [ast.dump(one) for one in new.decorator_list] != read[1]:
        return None
    tables = read[0]
    # Leaving early ended one case, and would end them all
    if any(isinstance(node, (ast.Return, ast.Yield, ast.YieldFrom))
           or isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] in ("skip", "importorskip", "xfail", "exit")
           for node in _own_nodes(old.body)):
        return None
    used = {node.id for node in ast.walk(old) if isinstance(node, ast.Name)}
    params = {name for names in tables for name in names}
    if used & {node.arg for node in ast.walk(old.args) if isinstance(node, ast.arg)} - params - {"self"}:
        return None
    scopes = (new.body, new_module)
    over = {node.id for loop in ast.walk(new) if isinstance(loop, (ast.For, ast.comprehension))
            for node in ast.walk(loop.iter) if isinstance(node, ast.Name)}
    if over & {node.arg for node in ast.walk(new.args) if isinstance(node, ast.arg)}:
        return None

    def said(statement: ast.stmt) -> list[str]:
        return _claims(statement.test) if isinstance(statement, ast.Assert) else [ast.dump(statement)]

    def unless(wrong: ast.expr) -> list[str]:
        return _claims(_WithoutWalrus(used).visit(copy.deepcopy(wrong)), False)

    def is_prose(statement: ast.stmt) -> bool:
        return isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)

    imports = {ast.dump(one) for one in old.body if isinstance(one, (ast.Import, ast.ImportFrom))}
    if not imports <= {ast.dump(one) for one in (*ast.walk(new), *new_module) if isinstance(one, ast.stmt)}:
        return None
    expected = [one for statement in old.body if not is_prose(statement) and ast.dump(statement) not in imports
                for one in said(statement)]
    found: list[str] = []
    looped = ""
    # Lists of wrong cases: the empty ones, and the ones filled but not yet asserted to be empty
    empty: set[str] = set()
    pending: set[str] = set()
    for statement in new.body:
        if is_prose(statement) or ast.dump(statement) in imports:
            continue
        name, value = _assigned(statement) or ("", None)
        if isinstance(statement, ast.Assert) and isinstance(statement.test, ast.UnaryOp) and isinstance(statement.test.op, ast.Not):
            value = statement.test.operand
            if isinstance(value, ast.Name) and value.id in pending:
                pending.remove(value.id)
                continue
        if isinstance(value, ast.ListComp) and name not in used:
            conditions = [condition for loop in value.generators for condition in loop.ifs]
            if looped == "for" or name in pending or len(conditions) != 1 or not value.generators[-1].ifs \
                    or not _loops_over([(loop.target, loop.iter) for loop in value.generators], tables, *scopes):
                return None
            looped = "list"
            found += unless(conditions[0])
            pending |= {name} - {""}
        elif name and name not in used and not looped and isinstance(value, ast.List) and not value.elts:
            empty.add(name)
        elif name in over - used and not looped and value is not None and _table_rows(value, *scopes) is not None:
            continue
        elif isinstance(statement, ast.For):
            loops, body = [], [statement]
            while len(body) == 1 and isinstance(body[0], ast.For) and not body[0].orelse:
                loops.append((body[0].target, body[0].iter))
                body = body[0].body
            if looped or not _loops_over(loops, tables, *scopes):
                return None
            looped = "for"
            for one in body:
                does = one.body[0] if isinstance(one, ast.If) and len(one.body) == 1 and not one.orelse else None
                into = ast.unparse(does.value.func).removesuffix(".append") \
                    if isinstance(does, ast.Expr) and isinstance(does.value, ast.Call) else ""
                if isinstance(one, ast.If) and into in empty:
                    found += unless(one.test)
                    pending.add(into)
                elif ast.dump(one) not in imports:
                    found += said(one)
        else:
            return None        # it ran for each case, and now runs once
    if not looped or pending or found != expected:
        return None
    cases = 1
    for rows in tables.values():
        cases *= rows.total()
    return cases


def _consolidated(before: str, after: str) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int]]:
    """The parametrized tests of a file that became a loop over the same rows, as they were, with their number of cases."""
    try:
        modules = ast.parse(before), ast.parse(after)
        tests: list[dict[str, list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, list[ast.stmt]]]]] = [{}, {}]
        for module, named in zip(modules, tests, strict=True):
            for owner in (module, *(node for node in module.body if isinstance(node, ast.ClassDef))):
                for node in owner.body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                        named.setdefault(f"{getattr(owner, 'name', '')}.{node.name}", []).append((node, owner.body))
        # A decorator in a class sees the class's names, and the test's body doesn't
        return [(old[0][0], cases) for name, old in tests[0].items() if len(old) == len(new := tests[1].get(name, [])) == 1
                and (cases := _became_loop(old[0][0], new[0][0], (old[0][1], modules[0].body), modules[1].body)) is not None]
    except (SyntaxError, ValueError, RecursionError):
        return []


def _code_lines(source: str) -> list[str] | None:
    """
    The lines of Python `source` without what only tells people something: comments, docstrings and other strings that are
    a statement of their own. Any code beside them stays. None when it doesn't parse.
    """
    lines = source.split("\n")
    try:
        prose = [(*token.start, *token.end) for token in tokenize.generate_tokens(io.StringIO(source).readline)
                 if token.type == tokenize.COMMENT]
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                said = node.value
                assert said.end_lineno is not None and said.end_col_offset is not None
                # ast counts columns in bytes
                start, end = (len(lines[line - 1].encode()[:column].decode())
                              for line, column in ((said.lineno, said.col_offset), (said.end_lineno, said.end_col_offset)))
                prose.append((said.lineno, start, said.end_lineno, end))
    except (SyntaxError, ValueError, IndexError, tokenize.TokenError):
        return None
    for first, start, last, end in prose:
        for number in range(first, last + 1):
            line = lines[number - 1]
            left, right = start if number == first else 0, end if number == last else len(line)
            lines[number - 1] = line[:left] + " " * (right - left) + line[right:]
    return lines


_PY_TEST = re.compile(r"^\s*(?:async\s+)?def\s+(test_\w*)")
_JS_TEST = re.compile(r"\b(?:it|test)\s*\(\s*([\"'`])(.+?)\1")


def _test_named(line: str) -> str | None:
    """The name of the test that starts on this line of code: a Python function's, or the title of a JavaScript one."""
    if found := _PY_TEST.match(line):
        return found[1]
    title = _JS_TEST.search(line)
    return title[2] if title else None


def _tests_in(name: str) -> Counter[str]:
    """
    The tests in a file of the workspace, by name. What pytest doesn't run isn't one: a function inside another function,
    under `if False`, or in a class that is neither called Test... nor made from another. None in a file that can't be read.
    """
    try:
        source = (workspace() / name).read_text(encoding="utf-8")
        tree = ast.parse(source) if name.endswith(".py") else None
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
        return Counter()
    if tree is None:
        lines = (line for line in re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL).splitlines()
                 if not line.lstrip().startswith("//"))
        return Counter(test for line in lines if (test := _test_named(line)))
    tests: Counter[str] = Counter()
    nodes: list[ast.AST] = [tree]
    while nodes:
        for node in ast.iter_child_nodes(nodes.pop()):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                tests[node.name] += node.name.startswith("test_")
            elif isinstance(node, ast.If) and (isinstance(node.test, ast.Constant) and not node.test.value
                                               or ast.unparse(node.test).endswith("TYPE_CHECKING")):
                nodes.append(ast.Module(body=node.orelse, type_ignores=[]))
            elif isinstance(node, (ast.stmt, ast.ExceptHandler)) and not (
                    isinstance(node, ast.ClassDef) and not node.name.startswith("Test") and not node.bases):
                nodes.append(node)
    return tests


def _settle_gone(findings: list[str], gone: list[tuple[int, str, str]], added: dict[str, Counter[str]]) -> None:
    """
    Compare the tests whose first line went (their place in `findings`, file and name) with the ones the change added, by
    name: one still in its file only has other arguments and isn't a finding, one added to another file was moved there,
    and its finding says so. Each added test accounts for one that went.
    """
    for name in sorted(set(_untracked()) - set(_baseline.get(workspace(), {}).get("untracked", []))):
        if is_test_file(name):
            added[name] = _tests_in(name)
    for name in added:
        added[name] &= _tests_in(name)
    settled: set[int] = set()
    for place, name, test in gone:
        if added.get(name, {}).get(test, 0) > 0:
            added[name][test] -= 1
            settled.add(place)
    for place, _, test in gone:
        to = next((other for other, tests in added.items() if tests[test] > 0), None) if place not in settled else None
        if to:
            added[to][test] -= 1
            findings[place] = (findings[place].replace(": removed test: ", ": moved test: ", 1)
                               + f" (a test with that name was added in {to})")
    findings[:] = [finding for place, finding in enumerate(findings) if place not in settled]


def _test_weakening(diff_command: str | None, before_count: int | None, after_count: int | None) -> list[str]:
    """
    Scan the diff since baseline for test-weakening edits (removed assertions/tests, added skips/xfails,
    renamed test files, shrunk @pytest.mark.parametrize) and check whether fewer tests were collected
    than at the baseline. Comments and docstrings aren't tests: an assertion made into one is a removed assertion, also
    when its own line stayed as it was, between new quotes. Tests are compared by name (see _settle_gone). A parametrized
    test that became a loop over the same rows lost nothing (see _became_loop).
    """
    findings: list[str] = []
    # Tests whose first line went, by name: (place in findings, file, name). Whether the test did is known at the end
    gone: list[tuple[int, str, str]] = []
    added: dict[str, Counter[str]] = {}
    modified_py_tests: set[str] = set()
    snapshot = _baseline.get(workspace(), {}).get("snapshot")
    code: dict[tuple[str, bool], tuple[list[str], list[str]] | None] = {}
    loops: dict[str, list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int]]] = {}

    def became_loops(name: str) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, int]]:
        if name not in loops:
            got, before = _run(["git", "show", f"{snapshot}:{name}"], 10) if name.endswith(".py") else (1, "")
            try:
                loops[name] = _consolidated(before, (workspace() / name).read_text(encoding="utf-8")) if got == 0 else []
            except (OSError, UnicodeDecodeError):
                loops[name] = []
        return loops[name]

    def in_a_loop_now(name: str, number: int) -> bool:
        """Whether line `number` from before the change is of a test that became a loop. Its `def` is compared by name."""
        return any(min(node.lineno for node in (test, *test.decorator_list)) <= number <= (test.end_lineno or 0)
                   and number != test.lineno for test, _ in became_loops(name))

    def as_code(name: str | None, number: int, line: str, removed: bool) -> str:
        """Line `number` of a test file, from before the change when `removed`, without its comments and docstrings."""
        if name is None or not name.endswith(".py"):
            return "" if line.lstrip().startswith("//") else line
        if (name, removed) not in code:
            try:
                got, source = (_run(["git", "show", f"{snapshot}:{name}"], 10) if removed else
                               (0, (workspace() / name).read_text(encoding="utf-8")))
            except (OSError, UnicodeDecodeError):
                got, source = 1, ""
            without = _code_lines(source) if got == 0 else None
            code[name, removed] = (source.split("\n"), without) if without is not None else None
        whole, without = code[name, removed] or ([], [])
        # Only when it's surely that line: else it counts as it is
        return without[number - 1] if 0 < number <= len(whole) and whole[number - 1] == line else line

    def went(name: str, number: int, label: str, line: str, told: str) -> None:
        if label == "removed test" and (test := _test_named(told)):
            gone.append((len(findings), name, test))
        findings.append(f"{name}:{number}: {label}: {line.strip()}")
    if diff_command:
        # With every line of the files, for the ones that stayed but are in a string now
        diff_text = _run(["git", "-c", "core.quotePath=false", *diff_command.split()[1:], "-U1000000"], 60)[1]
        current_file: str | None = None
        old_file: str | None = None
        rename_from: str | None = None
        old_line = 0
        new_line = 0
        for line in diff_text.splitlines():
            if line.startswith("diff --git "):
                current_file = None
                old_file = None
                rename_from = None
            elif line.startswith("rename from "):
                rename_from = line[12:]
            elif line.startswith("rename to "):
                rename_to = line[10:]
                if rename_from and is_test_file(rename_from):
                    findings.append(f"{rename_from}: renamed test file to {rename_to}")
            elif line.startswith("--- a/"):
                old_file = line[6:]
            elif line.startswith("+++ b/"):
                current_file = line[6:]
                if current_file.endswith(".py") and is_test_file(current_file):
                    modified_py_tests.add(current_file)
            elif line.startswith("+++ /dev/null"):
                current_file = old_file
            elif line.startswith("@@ "):
                m = _HUNK_HEADER.match(line)
                if m:
                    old_line = int(m.group(1))
                    new_line = int(m.group(2))
            elif current_file and is_test_file(current_file):
                if line.startswith("-") and not line.startswith("---"):
                    body = line[1:]
                    told = as_code(old_file, old_line, body, removed=True)
                    for label, pat in TEST_REMOVED_PATTERNS:
                        if pat.search(told):
                            if old_file != current_file or not in_a_loop_now(current_file, old_line):
                                went(current_file, old_line, label, body, told)
                            break
                    old_line += 1
                elif line.startswith("+") and not line.startswith("+++"):
                    body = line[1:]
                    told = as_code(current_file, new_line, body, removed=False)
                    if test := _test_named(told):
                        added.setdefault(current_file, Counter())[test] += 1
                    for label, pat in TEST_ADDED_PATTERNS:
                        if pat.search(told):
                            findings.append(f"{current_file}:{new_line}: {label}: {body.strip()}")
                            break
                    new_line += 1
                elif line.startswith(" "):
                    body = line[1:]
                    label = next((label for label, pat in TEST_REMOVED_PATTERNS if pat.search(body)), None)
                    if label and (told := as_code(old_file, old_line, body, removed=True)).strip() \
                            and not as_code(current_file, new_line, body, removed=False).strip():
                        went(current_file, new_line, label, body, told)
                    old_line += 1
                    new_line += 1
    if gone:
        _settle_gone(findings, gone, added)
    if snapshot and modified_py_tests:
        root = workspace()
        for rel in sorted(modified_py_tests):
            target = root / rel
            if not target.is_file():
                continue
            got, old_src = _run(["git", "show", f"{snapshot}:{rel}"], 10)
            if got != 0:
                continue
            old_n = _parametrize_case_count(old_src)
            new_n = _parametrize_case_count(target.read_text(encoding="utf-8", errors="replace"))
            if old_n is not None:
                old_n -= sum(_parametrize_case_count("\n".join(map(ast.unparse, test.decorator_list))) or 0
                             for test, _ in became_loops(rel))
            if old_n is not None and new_n is not None and new_n < old_n:
                findings.append(f"{rel}: shrunk @pytest.mark.parametrize ({new_n} vs {old_n} cases)")
    in_loops = sum(cases - 1 for name in modified_py_tests for _, cases in became_loops(name))
    if before_count is not None and after_count is not None and after_count < before_count - in_loops:
        findings.append(f"fewer tests collected than at baseline ({after_count} vs {before_count}"
                        + (f", of which {in_loops} are in loops now)" if in_loops else ")"))
    return findings


def _snapshot() -> str | None:
    """A commit of the working tree as it is, made without changing anything (git stash create), or HEAD."""
    if not _is_git():
        return None
    code, out = _run(["git", "stash", "create"], 30)
    if code == 0 and out.strip():
        return out.strip()
    code, out = _run(["git", "rev-parse", "HEAD"], 10)
    return out.strip() if code == 0 else None


def _untracked() -> list[str]:
    return git_names("ls-files", "-z", "--others", "--exclude-standard") or [] if _is_git() else []


def _numstat(*revisions: str) -> list[str]:
    """A line for each changed file: its added and removed lines and its name, unescaped, with tabs between."""
    return _run(["git", "-c", "core.quotePath=false", "diff", "--numstat", *revisions], 30)[1].splitlines()


# Files no test or reviewer needs to look at: a change to only these is done once it's made
DOC_SUFFIXES = {".md", ".markdown", ".mdx", ".rst", ".txt", ".adoc", ".org", ".png", ".jpg", ".jpeg", ".gif",
                ".svg", ".webp", ".ico", ".pdf"}
DOC_NAMES = {"LICENSE", "LICENCE", "NOTICE", "AUTHORS", "CONTRIBUTORS", "CHANGELOG", "CHANGES", "COPYING"}


def is_doc_file(name: str) -> bool:
    path = Path(name)
    return path.suffix.lower() in DOC_SUFFIXES or path.name.upper() in DOC_NAMES


def changed_files_since_baseline() -> list[str] | None:
    """The files changed or created since the baseline (None without a git snapshot to compare with, or when git fails)."""
    before = _baseline.get(workspace(), {})
    snapshot = before.get("snapshot")
    if not snapshot:
        return None
    changed = git_names("diff", "--name-only", "-z", snapshot)
    untracked = git_names("ls-files", "-z", "--others", "--exclude-standard")
    if changed is None or untracked is None:
        return None
    return sorted(set(changed) | (set(untracked) - set(before.get("untracked", []))))


def is_test_file(name: str) -> bool:
    path = Path(name)
    return ("tests" in path.parts or "test" in path.parts or path.name.startswith("test_")
            or path.stem.endswith(("_test", ".test", ".spec")))


def code_lines_since_baseline() -> int:
    """Lines changed since the baseline outside test files and documentation: what the review threshold counts."""
    before = _baseline.get(workspace(), {})
    snapshot = before.get("snapshot")
    if not snapshot:
        return 0
    lines = 0
    for row in _numstat(snapshot):
        added, removed, name = (row.split("\t") + ["0", "0", ""])[:3]
        if not is_test_file(name) and not is_doc_file(name):
            lines += (int(added) if added.isdigit() else 0) + (int(removed) if removed.isdigit() else 0)
    for name in sorted(set(_untracked()) - set(before.get("untracked", []))):
        if not is_test_file(name) and not is_doc_file(name):
            try:
                lines += len((workspace() / name).read_text(encoding="utf-8").splitlines())
            except (OSError, UnicodeDecodeError):
                pass
    return lines


def changes_since_baseline() -> tuple[str | None, list[str], int]:
    """How to see what changed since the baseline: the git diff command, new files, and how many lines changed."""
    before = _baseline.get(workspace(), {})
    snapshot = before.get("snapshot")
    if not snapshot:
        return None, [], 0
    new_files = sorted(set(_untracked()) - set(before.get("untracked", [])))
    lines = 0
    for row in _numstat(snapshot):
        added, removed = (row.split("\t") + ["0", "0"])[:2]
        lines += int(added) if added.isdigit() else 0
        lines += int(removed) if removed.isdigit() else 0
    for name in new_files:
        try:
            lines += len((workspace() / name).read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeDecodeError):
            pass
    return f"git diff {snapshot}", new_files, lines


def changes(since: float, session_id: str | None = None) -> str:
    """/diff in the terminal chat: what the last request changed, as a unified diff ("" when nothing)."""
    shown = rewind.changes(since, session_id)
    return shown or "No files changed since then."


def revert(patch: str) -> str:
    """/review in the terminal chat: take back the hunks you chose of what the last request changed."""
    return rewind.revert(patch)


def undo(since: float, session_id: str | None = None) -> str:
    """
    /undo in the terminal chat: put the files back as they were before the last request, if it was one
    that could change them, and delete files it created. Only the files those requests changed are
    touched (see rewind.py); `since` may reach back several requests.
    """
    seen = rewind.covered(since, session_id)
    said = rewind.restore(since, session_id)
    # Changes the tools can't see (a worktree merged back, say) are put back from the baseline's snapshot
    before = _baseline.get(workspace())
    extra: list[str] = []
    # Shell changes can't be told apart from another task's, so this is skipped while another task of the
    # workspace has recorded work since the baseline (its files are only ever put back by its own /undo)
    if (before and before.get("snapshot") and before.get("at", 0) >= since and _is_git()
            and not rewind.others_since(before["at"])):
        names = _run(["git", "diff", "--name-only", "-z", before["snapshot"]], 60)[1].split("\0")
        for name in sorted(n for n in names if n and n not in seen and not n.startswith(".modulus/")):
            if _run(["git", "checkout", before["snapshot"], "--", name], 60)[0] == 0:
                extra.append(name)
    if extra:
        said = (said + "\n" if said else "") + f"Put back {len(extra)} file(s) changed outside the tools: {', '.join(extra[:10])}"
    if not said:
        return "The last request didn't change files (it was a question), so there's nothing to put back."
    _baseline.pop(workspace(), None)
    return said


def _review_diff(diff_command: str, new_files: list[str]) -> str:
    """This request's changes for the reviewer: the diff since the baseline, then the new files, cut to size."""
    text = _run(diff_command.split(), 60)[1]
    for name in new_files:
        try:
            body = (workspace() / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        text += f"\n--- new file: {name}\n" + "\n".join(f"+{line}" for line in body.splitlines())
    if len(text) > REVIEW_DIFF_CHARS:
        text = text[:REVIEW_DIFF_CHARS] + f"\n[... diff cut at {REVIEW_DIFF_CHARS} characters: run `{diff_command}` for the rest]"
    outside = rewind.outside_diff()
    if outside:
        text += f"\n\nChanged outside the workspace too (applied already; git diff doesn't have it):\n{outside}"
    return text


# A change's related tests when the merge can run the whole suite: more than RELATED_SERIAL files or
# RELATED_SERIAL_TESTS test functions of them run on up to RELATED_WORKERS cores (where the project has pytest-xdist),
# fewer when the machine's are taken (see _share), and so do the ones an agent picks with run_tests. The check's stop
# after RELATED_TIMEOUT seconds with what they found so far: a first look that takes that long isn't worth more, and the
# merge's run decides. Tests that can settle the change get more time on fewer cores, up to RELATED_PATIENCE times as
# much: cut short, they would cost a run of the whole suite
RELATED_SERIAL = 3
RELATED_SERIAL_TESTS = 50
RELATED_WORKERS = 4
RELATED_TIMEOUT = 120
RELATED_PATIENCE = 3
# How many test functions that read a data file made from what changed a first look puts before all others
RECORDED_TESTS = 20
# Related tests that can't settle the change are only a first look, before a run that repeats them: at most this share
# of the suite's test functions, or this many where that's more (see _first_look)
FIRST_LOOK_SHARE = 0.1
FIRST_LOOK_TESTS = 100


def _full_run_at_merge(ctx, changed: list[str]) -> bool:
    """
    Whether the merge can run the whole suite on this request's change (TEST_SCOPE "auto"), so its check needn't. Not
    when no merge follows: it works in the folder itself, it was asked not to commit (`changed`: the change's files),
    or the person decides about the merge (MERGE_APPROVAL = "ask"), who needs to know now whether the tests pass and
    may keep it on its branch.
    """
    from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE

    origin = ORIGIN_BRANCH.get()
    if (_var("TEST_SCOPE") or "auto").strip().lower() != "auto" or not origin or not ORIGIN_WORKSPACE.get():
        return False
    if (_var("MERGE_APPROVAL") or "off").lower() == "ask" or not _is_git():
        return False
    if _run(["git", "branch", "--show-current"], 10)[1].strip() == origin:
        return False
    request = str(getattr(ctx, "request", "") or "")
    return not (ASKS_NOT_TO_COMMIT.search(request) and _asks_not_to_commit(request, changed))


def _quick_check(changed: list[str], trusted: bool = False, at_merge: bool = False) -> dict | None:
    """
    The changed modules' own tests first, when the suite is pytest and hasn't run on these files yet: a
    change that breaks them is sent back in seconds instead of after the whole suite. Returns their
    result when they show new failures, else None (the whole suite runs as usual). With `trusted` (the
    quick route: a small, clearly specified change), passing tests settle it: a whole suite can take
    minutes for a change that took seconds. With `at_merge` the merge runs the whole suite, so what these tests
    don't settle is left to it ("due" in the result) rather than run here as well: they stop at RELATED_TIMEOUT, a run
    cut short settles nothing, and when they couldn't settle the change only the nearest run (see _first_look). Once
    such a first look has passed, the check of a revision runs only the test files changed since ("first_look" in the
    baseline: the files it was on and its result), until one of these runs or the merge's doesn't pass.
    """
    command = test_command()
    state = _tree_state()
    if not command or not state or (workspace(), state) in _results:
        return None

    def left_to_merge(summary: str, result: dict | None = None, tests: dict[str, Any] | None = None) -> dict:
        return {"ok": True, "failing": [], "output": "", **(result or {}), "command": command, "due": True,
                "tests": tests or _tests_fact("none"), "summary": f"{summary}; the whole suite is left to the merge"}

    if "pytest" not in command:
        return left_to_merge("no tests run by the check (picking a change's own needs pytest)") if at_merge else None
    paths = [line[3:].split(" -> ")[-1].strip().strip('"') for line in changed if len(line) > 3]
    # What the agent committed on the branch isn't in git's status
    paths += [name for name in changed_files_since_baseline() or [] if name not in paths]
    files, gap, recorded = _selection(paths)
    if not files:
        return left_to_merge("no tests found for the changed files") if at_merge else None
    # Passing tests settle only a change they fully cover; else they're a first look and the whole suite decides
    trusted = trusted and (gap is None or (_var("TEST_SCOPE") or "").strip().lower() == "related")
    if not trusted and not at_merge and len(files) >= impact.RELATED_MAX:
        # A module most of the suite imports: its tests take nearly as long as the whole suite, which runs anyway
        return None
    base = _baseline.setdefault(workspace(), {})
    look, tree, earlier = base.pop("first_look", None), "", ""
    if at_merge and not trusted:
        tree = _files_tree()
        revised = _tests_changed_since(look["tree"], tree) if look and tree else None
        if look and tree == look["tree"]:
            base["first_look"] = look
            return look["result"]
        if look and revised is not None:
            earlier = f"before the revision, the first look passed: {look['said']}"
            if not revised:
                base["first_look"] = look
                return left_to_merge(f"no tests run on the revised files: no test file was added or changed since the "
                                     f"first look; {earlier}")
            files = revised
    left_out, counts = "", {}
    if at_merge:
        counts = impact.test_counts(workspace())
    if at_merge and not earlier:
        picked = _changed_first(files, paths) if trusted else _first_look(files, paths, counts, recorded)
        if others := len(set(files) - set(_files_of(picked))):
            # related_selection stops at RELATED_MAX files, so there may be more than it lists
            more = "at least " if len(files) >= impact.RELATED_MAX else ""
            left_out = f"; {more}{others} more test file(s) the change can affect weren't run"
        files = picked

    def run(files: list[str]) -> dict:
        quick_cmd = f"{command} {' '.join(shlex.quote(f) for f in files)}"
        parallel = False
        if at_merge:
            # Verbose, so that a run stopped at its limit has named the tests that finished
            quick_cmd += PYTEST_VERBOSE
            parallel = _many_tests(files, counts) and bool(_parallel(command))
        # A copy: the summary is added to below
        return {**_cached_targeted_run(quick_cmd, state, drop_flaky=True, limit=RELATED_TIMEOUT if at_merge else None,
                                       parallel=parallel, settles=trusted)}
    quick = run(files)
    if (missing := quick.get("not_found")) and _files_of(files) != files:
        # The project has its own rules for what is a test, and pytest runs nothing when one of the names isn't
        whole = _files_of([name for name in files if any(path.endswith(name) for path in missing)]) or _files_of(files)
        files = list(dict.fromkeys(file if (file := name.split("::")[0]) in whole else name for name in files))
        quick = run(files)
    if part := len(set(_files_of(files)) - set(files)):
        left_out += f"; {part} test file(s) ran only in part"
    which = f"the changed modules' tests: {', '.join(files)}{left_out}"
    if earlier:
        which = f"only the test files changed since the first look: {', '.join(files)}; {earlier}"
    if quick["ok"]:
        if not trusted and at_merge:
            result = left_to_merge(f"{quick['summary']} ({which})", quick, _tests_fact("related", quick))
            if earlier or tree:
                base["first_look"] = look if earlier else {
                    "tree": tree, "result": result, "said": f"{quick['summary'].strip('= ')}, in {len(_files_of(files))} test file(s)"}
            return result
        if not trusted:
            _passed_related[(workspace(), state)] = (files, quick.get("test_count"), quick.get("counts"))
            return None
        quick["summary"] = (f"{quick['summary']} ({which}; the whole suite wasn't run by the check, going by the "
                            f"change's size or TEST_SCOPE: `{command}` runs it)")
        quick["command"] = command
        return quick
    if quick["failing"]:
        before = _before(quick["failing"], related=True)
        left = set(quick["failing"]) - set(before.get("failing", [])) - _known()
        if not left:
            # They failed before the change too: the whole suite decides
            return left_to_merge(f"{quick['summary']} ({which})", quick,
                                 _tests_fact("related", quick, passed=True)) if at_merge else None
        undecided = _not_compared(left, before)
        if at_merge and len(undecided) == len(left):
            # The merge compares them with the origin branch
            return left_to_merge(f"{quick['summary']} ({which}); {_why_not_compared(undecided)}",
                                 tests=_tests_fact("related", quick))
    elif at_merge:
        # No test failed by name: they ran out of time, or pytest couldn't start or was ended. The merge's run tells
        # whether that's the change's doing, by comparing with the origin branch
        return left_to_merge(f"{which} didn't run to the end ({quick['summary']})", {"ending": quick.get("ending", "")},
                             _tests_fact("related", quick))
    quick["summary"] = f"{quick['summary']} ({which})"
    quick["command"] = command
    return quick


# TEST_SCOPE "auto": a change of at most this many lines of code (tests and docs not counted), in at most
# SMALL_CHANGE_FILES files, is settled by its modules' own tests when they pass and reach every changed module: it lands
# without a run of the whole suite unless the origin branch moved. Any other change gets one
SMALL_CHANGE_LINES = 40
SMALL_CHANGE_FILES = 3


def _code_change_size() -> tuple[int, int]:
    """Lines and files of code changed since the baseline, tests and documentation not counted."""
    snapshot = _baseline.get(workspace(), {}).get("snapshot")
    if not snapshot:
        return 0, 0
    lines = files = 0
    for row in _numstat(snapshot):
        parts = row.split("\t")
        if len(parts) < 3 or is_doc_file(parts[2]) or is_test_file(parts[2]):
            continue
        files += 1
        lines += sum(int(n) for n in parts[:2] if n.isdigit())
    for name in sorted(set(_untracked()) - set(_baseline.get(workspace(), {}).get("untracked", []))):
        if is_doc_file(name) or is_test_file(name):
            continue
        files += 1
        try:
            lines += len((workspace() / name).read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeDecodeError):
            pass
    return lines, files


def _related_tests_settle(quick_route: bool) -> bool:
    """
    Whether a change's own tests, when they pass, are enough (TEST_SCOPE): "full" never, "related" always,
    "auto" (the default) for the quick route and for any small change. The whole suite runs otherwise, at the merge
    when it can (see _full_run_at_merge).
    """
    scope = (_var("TEST_SCOPE") or "auto").strip().lower()
    if scope == "full":
        return False
    if scope == "related" or quick_route:
        return True
    lines, files = _code_change_size()
    return lines <= int(_var("SMALL_CHANGE_LINES") or SMALL_CHANGE_LINES) and files <= SMALL_CHANGE_FILES


def _known() -> set[str]:
    """Failures the person said to leave as known issues for this request (see give_up)."""
    return set(_baseline.get(workspace(), {}).get("known", []))


def check(text: str, ctx) -> str:
    """
    The check step (see _check); what it found is kept for the answer's evidence (see _evidence), and the change so far
    for questions about it: a request that's stopped after this never gets to the merge.
    """
    reported = _check(text, ctx)
    _record_evidence(reported)
    changed = not str(_json(reported).get("summary") or "").startswith("no files changed")
    if changed and last_change.file_of(ctx) is not None:
        _keep_change(ctx, _not_merged("the request was still being checked when this was noted", _current_branch()), reported)
    return reported


def _current_branch() -> str:
    return _run(["git", "branch", "--show-current"], 10)[1].strip() if _is_git() else ""


def _keep_change(ctx, facts: dict, output: str = "") -> None:
    """Keep the request's change for questions about it, with `output`, what the step that's running found of it."""
    if str(facts.get("why_not_merged") or "").startswith(NOTHING_CHANGED):
        return      # an answer without a change: the last change is still an earlier one
    steps = [*(getattr(ctx, "trace", None) or []), {"step": getattr(ctx, "step", ""), "output": output}]
    last_change.keep(ctx, rounds(steps), facts)


def _record_evidence(reported: str) -> None:
    """Keep a passing check's command and result for the answer, with the files it was about (checked_state)."""
    try:
        data = json.loads(reported)
    except ValueError:
        return
    if isinstance(data, dict) and data.get("passed"):
        what = data.get("summary") or ""
        base = _baseline.setdefault(workspace(), {})
        if what.startswith("no files changed"):
            base.pop("evidence", None)
            return
        base["evidence"] = f"`{data['command']}`: {what}" if data.get("command") else what
        if data.get("output"):
            base["evidence"] += f"\nThe end of its output:\n```text\n{data['output']}\n```"
        # A result from before a later change isn't shown as this change's (see _evidence)
        base["evidence_state"] = base.get("checked_state")


def _checked_lines() -> list[str]:
    """Which tests ran on the change, for the answer: the last check's command and result, and the merge's full run."""
    base = _baseline.get(workspace(), {})
    lines = []
    checked = base.get("evidence")
    if checked and base.get("evidence_state") == base.get("checked_state"):
        lines.append(f"Checked: {checked}")
    if base.get("merge_run"):
        lines.append(base["merge_run"])
    elif base.get("full_run_due"):
        lines.append("The whole suite hasn't passed on this change: it was left to the merge.")
    return lines


def _with_checks(answer: str) -> str:
    """The answer for a change that isn't merged, with which tests ran on it (nothing for documentation only)."""
    ran = [line for line in _checked_lines() if not line.startswith("Checked: only documentation changed")]
    return "\n\n".join(part for part in (answer, *ran) if part)


def _evidence(since: str) -> str:
    """
    What a change provably did, for the end of the answer, a paragraph each: which tests ran and their result, and
    each changed file with its added and removed lines, from git rather than from what the agent said it did.
    """
    lines = _checked_lines()
    files = []
    for row in _numstat(f"{since}..HEAD"):
        parts = row.split("\t")
        if len(parts) == 3:
            added, removed, name = parts
            files.append(f"{name} (+{added} -{removed})" if added != "-" else f"{name} (binary)")
    if files:
        more = f" and {len(files) - 12} more" if len(files) > 12 else ""
        lines.append(f"Changed: {', '.join(files[:12])}{more}")
    return "\n\n".join(lines)


def _files_tree() -> str:
    """
    The git tree of the workspace's files as they are, new ones included and caches not: what a commit of all of them
    would hold. Made with an index of its own. "" when it can't be told.
    """
    import subprocess
    import tempfile

    root = workspace()
    index = root / _run(["git", "rev-parse", "--git-path", "index"], 10)[1].strip()
    with tempfile.TemporaryDirectory(prefix="modulus-index-") as folder:
        own = Path(folder) / "index"
        if index.is_file():
            shutil.copy2(index, own)

        def git(*args: str, names: str = "") -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", *args], cwd=root, env={**os.environ, "GIT_INDEX_FILE": str(own)}, input=names,
                                  capture_output=True, text=True)
        new = [name for name in _untracked() if not CACHE_FILES.search(name)]
        if git("add", "-u").returncode != 0:
            return ""
        if new and git("--literal-pathspecs", "add", "--pathspec-from-file=-", "--pathspec-file-nul",
                       names="\0".join(new)).returncode != 0:
            return ""
        made = git("write-tree")
        return made.stdout.strip() if made.returncode == 0 else ""


def _new_failures(result: dict, related: bool = False) -> tuple[bool, list[str], dict[str, str]]:
    """
    Whether a test run is a pass for the change, the tests failing in it that didn't before (see _before), and those that
    couldn't be compared, with the reason: they don't let the change pass either.
    """
    if result["ok"]:
        return True, [], {}
    if result.get("unfinished"):
        return False, [], {}
    if (_var("TEST_BASELINE") or "true").lower() == "false":
        # Nothing to compare with: every failure counts
        new = sorted(set(result["failing"]) - _known())
        return not new and bool(result["failing"]), new, {}
    before = _before(result["failing"], related)
    left = set(result["failing"]) - set(before.get("failing", [])) - _known()
    undecided = _not_compared(left if result["failing"] else [""], before)
    new = sorted(left - set(undecided))
    # Without names for what failed (not pytest), only a run that failed before too is a pass
    return not left and (bool(result["failing"]) or before.get("ok") is False), new, undecided


def _cut_short(ctx, step: str) -> str:
    """Why a step's agent had to stop before it was finished, in words; "" when it ended by itself."""
    from modulus.core.resources.agent import CUT_SHORT

    last = next((entry for entry in reversed(getattr(ctx, "trace", None) or []) if entry.get("step") == step), {})
    return CUT_SHORT.get(last.get("cut_short") or "", "")


def _check(text: str, ctx) -> str:
    """
    After a change: run the tests if any file changed, and compare with the baseline. JSON with "passed": true
    when nothing fails that didn't fail before (or nothing changed), and what failed otherwise.
    """
    root = workspace()
    if ctx is not None and ctx.step == "check_quick" and (cut := _cut_short(ctx, "quick")):
        # Not finished, so there's nothing to test yet
        ctx.notice(f"The lead agent takes over, because the quick agent was cut short: {cut}")
        return json.dumps({"passed": False, "command": None, "summary": f"the quick agent was cut short: {cut}",
                           "new_failures": [], "verdict": "fix", "cut_short": True, "note": (
                               "The quick agent had to stop before it was finished; its change so far is in the working tree, "
                               "and no tests ran on it. Take over: check it with git diff, and do what's left of the "
                               "request. What it said: " + (ctx.outputs.get("quick") or "")[:3000])})
    _watch_step(ctx)
    # A resumed run's leftover work, committed when its worktree closed, is part of the change: back in the working
    # tree it is checked as changed (a clean tree would look like nothing changed) and committed with a real message
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH
    origin = ORIGIN_BRANCH.get()
    if origin:
        _unfold_leftovers(ORIGIN_BASE.get() or origin)
        from code_tools.update import unfinished
        waiting = unfinished()
        if waiting:
            return json.dumps({"passed": False, "command": "update_branch", "summary": waiting, "new_failures": [],
                               "verdict": "fix"})
    before = _baseline.setdefault(root, {})
    # What an earlier round's check left to the merge, or ran in full, was about other files
    before.pop("full_run_due", None)
    before.pop("full_tree", None)
    before.pop("tests_run", None)
    if before.pop("merge_tests", {}).get("status", "passed") != "passed":
        # The whole suite found what the first look hadn't: the next check looks at all of it again
        before.pop("first_look", None)
    state = _tree_state()
    changed = _run(["git", "-c", "core.quotePath=false", "status", "--porcelain"], 30)[1].splitlines() if state else []
    if state and before.get("state") == state:
        _baseline.setdefault(root, {})["checked_state"] = state
        return json.dumps({"passed": True, "summary": "no files changed", "changed": [], "verdict": "done"})
    files = changed_files_since_baseline()
    # Git couldn't say: then the whole suite tells, rather than the tests of the files it did name
    unknown = files is None and bool(before.get("snapshot"))
    if state and before.get("state") and not files and not unknown:
        # HEAD or index changed (e.g. a git commit) without changing any working-tree file contents
        _baseline.setdefault(root, {})["checked_state"] = state
        return json.dumps({"passed": True, "summary": "no files changed since baseline", "changed": changed[:50], "verdict": "done"})
    # Until some run
    before["tests_run"] = _tests_fact("none")
    if files and all(is_doc_file(f) for f in files):
        # Documentation only: no test can fail because of it, and a reviewer on the strong tier would cost
        # more than the change did
        if state:
            _baseline.setdefault(root, {})["checked_state"] = state
        return json.dumps({"passed": True, "summary": f"only documentation changed ({', '.join(files[:10])}): tests "
                                                      f"and review skipped", "changed": changed[:50], "verdict": "done"})
    branch = _run(["git", "branch", "--show-current"], 10)[1].strip() if _is_git() else ""
    static = _run_static_checks(changed_files=files)
    check_notes = static["notes"]
    found = set(static["findings"]) - _known()
    old = _findings_before(before) if found else []
    new_check = sorted(found - set(old or []))
    if new_check:
        _baseline.setdefault(root, {}).pop("checked_state", None)
        summary = f"{len(new_check)} new static check finding(s)"
        if old is None:
            summary = (f"{len(new_check)} static check finding(s); it can't be told which were there before the change "
                       f"(git couldn't check out the files from before it)")
        if check_notes:
            summary += f" ({'; '.join(check_notes)})"
        report = {
            "passed": False,
            "command": "; ".join(static["commands"]),
            "summary": summary,
            "new_failures": new_check,
            "changed": changed[:50],
            "output": static["output"],
            "branch": branch,
            "verdict": "fix",
        }
        if ctx is not None and ctx.step == "check_quick":
            report["note"] = ("The quick agent's change (still in the working tree) introduced static check findings. "
                              "Take over: check its change with git diff, then fix or redo it. What it said: "
                              + (ctx.outputs.get("quick") or "")[:1500])
        return json.dumps(report)
    quick_route = ctx is not None and getattr(ctx, "step", "") == "check_quick"
    scope = (_var("TEST_SCOPE") or "auto").strip().lower()
    # Only a flow with a merge step can leave the whole suite to it
    at_merge = getattr(ctx, "step", "") in ("check", "check_quick") and _full_run_at_merge(ctx, files or [])
    result = None if scope == "full" or unknown else _quick_check(changed, trusted=_related_tests_settle(quick_route),
                                                                  at_merge=at_merge)
    full = result is None
    if result is None:
        tree = _files_tree() if origin and state else ""
        passed_entry = _passed_related.get((root, state)) if state else None
        passed_files, passed_count, passed_counts = passed_entry if passed_entry else (None, None, None)
        result = _test_run(skip_files=passed_files, skipped_count=passed_count, skipped_counts=passed_counts)
        if result["command"] is not None:
            # The merge relies on this run only for exactly these files: not if they changed while it waited its turn
            before["full_tree"] = tree if _results.get((root, state)) is result else ""
    before["full_run_due"] = bool(result.get("due"))
    if result["command"] is None:
        if state:
            _baseline.setdefault(root, {})["checked_state"] = state
        summary = result["summary"]
        if check_notes:
            summary += f"; {'; '.join(check_notes)}"
        return json.dumps({"passed": True, "summary": summary, "changed": changed[:50], "verdict": "done"})
    passed, new, undecided = _new_failures(result, related=not full)
    before["tests_run"] = result.get("tests") or _tests_fact("full" if full else "related", result, passed)
    # Fewer tests than at the baseline means something only when all of them ran
    test_count = result.get("test_count") if full else None
    summary = result["summary"]
    if passed and result["failing"]:
        summary += "; nothing that fails is new"
    if undecided:
        summary += f"; {_why_not_compared(undecided)}"
    if check_notes:
        summary += f"; {'; '.join(check_notes)}"
    # A pass has output only when it was left to the merge because the tests ended without saying what failed
    output = (result.get("ending", "") if result.get("due") else "") if passed else result["output"]
    report = {"passed": passed, "command": result["command"], "summary": summary, "new_failures": new,
              "changed": changed[:50], "branch": branch, "output": output}
    if any(undecided):
        report["not_compared"] = sorted(undecided)
    if passed and state:
        # Re-read after tests run so test-generated artifacts (e.g. __pycache__) don't trigger a spurious recheck
        _baseline.setdefault(root, {})["checked_state"] = _tree_state() or state
    elif not passed:
        _baseline.setdefault(root, {}).pop("checked_state", None)
        before.pop("first_look", None)
    report["verdict"] = "done" if passed else "fix"
    if passed and ctx is not None and ctx.step == "check":
        diff, new_files, lines = changes_since_baseline()
        threshold = int(_var("REVIEW_LINES") or REVIEW_LINES)
        reviews = _baseline.get(root, {}).get("reviews", 0)
        if diff:
            report.update(changed_lines=lines, diff_command=diff, new_files=new_files)
        test_changes = _test_weakening(
            diff,
            _baseline.get(root, {}).get("test_count"),
            test_count,
        )
        if test_changes:
            report["test_changes"] = test_changes
        needs_review = bool(test_changes) or (
            bool(threshold) and bool(diff) and code_lines_since_baseline() >= threshold
        )
        if needs_review and diff and reviews < int(_var("REVIEW_ROUNDS") or REVIEW_ROUNDS):
            _baseline.setdefault(root, {})["reviews"] = reviews + 1
            # A change this size (or one that weakens tests) is read by the reviewer before the code agent reports
            # it, with the diff in hand: reading it with tools would cost turns, each resending everything
            report["verdict"] = "review"
            report["what_the_code_said"] = (ctx.outputs.get("lead") or "")[:3000]
            report["diff"] = _review_diff(diff, new_files)
    elif passed and ctx is not None and ctx.step == "check_quick":
        diff, new_files, lines = changes_since_baseline()
        test_changes = _test_weakening(
            diff,
            _baseline.get(root, {}).get("test_count"),
            test_count,
        )
        if test_changes:
            report["test_changes"] = test_changes
            report["verdict"] = "review"
            report["note"] = (
                "The quick agent's change (still in the working tree) weakened tests: "
                + "; ".join(test_changes[:10])
                + ". Take over: check its change with git diff, restore weakened tests unless the request "
                "asks for it, and fix or redo the change. What it said: "
                + (ctx.outputs.get("quick") or "")[:1500]
            )
    if not passed and ctx is not None and ctx.step == "check_quick":
        report["note"] = ("The quick agent's change (still in the working tree) makes these tests fail. Take over: "
                          "check its change with git diff, then fix or redo it. What it said: "
                          + (ctx.outputs.get("quick") or "")[:1500])
    return json.dumps(report)


# How many times _failing_again starts pytest before it gives up on the tests that are left
RERUN_RUNS = 12


def _failing_again(folder: Path, tests: str, names: list[str], label: str,
                   unfinished: dict[str, str] | None = None) -> tuple[set[str], set[str], str]:
    """
    Run only these pytest tests in `folder`: those that fail, those it can't tell about (they don't exist there, or
    they couldn't run), and the output. A run of a few tests, so it doesn't wait for the full suite's turn, and takes a
    share of the cores once for all its runs. `unfinished` gets those it can't tell about because their run couldn't
    finish, with the reason.
    """
    parallel = len(names) > 1 and bool(_parallel(tests))
    with _share(_workers(len(names)) if parallel else _processes_of(tests), fixed=not parallel) as share:
        return _fail_again_on(folder, tests + (f" -n {share.cores}" if parallel and share.cores > 1 else ""), names, label,
                              unfinished if unfinished is not None else {})


def _fail_again_on(folder: Path, tests: str, names: list[str], label: str,
                   unfinished: dict[str, str]) -> tuple[set[str], set[str], str]:
    """_failing_again, with the command for the cores it has."""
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
        result = _run_tests_in(folder, f"{tests} {chosen}", label)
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


@contextmanager
def _origin_copy(root: Path) -> Iterator[Callable[[], Path | None]]:
    """Gives a function that returns a worktree of the origin branch's tip (HEAD^1 in `root`), made on first use."""
    import subprocess
    import tempfile

    origin_scratch: list[Path] = []

    def _origin_tree() -> Path | None:
        if origin_scratch:
            return origin_scratch[0]
        head1 = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD^1"],
            capture_output=True, text=True,
        )
        if head1.returncode != 0 or not head1.stdout.strip():
            return None
        tmp = Path(tempfile.mkdtemp(prefix="modulus-origin-base-"))
        add = subprocess.run(
            ["git", "-C", str(root), "worktree", "add", "--detach", "--quiet", str(tmp), head1.stdout.strip()],
            capture_output=True, text=True,
        )
        if add.returncode != 0:
            shutil.rmtree(tmp, ignore_errors=True)
            return None
        origin_scratch.append(tmp)
        return tmp

    try:
        yield _origin_tree
    finally:
        for tmp in origin_scratch:
            subprocess.run(["git", "-C", str(root), "worktree", "remove", "--force", str(tmp)],
                           capture_output=True, text=True)
            shutil.rmtree(tmp, ignore_errors=True)


def _verify_merged(folder: str, changed: list[str]) -> str | None:
    """
    Why the merged tree in `folder` is broken, or None. Parses the changed TOML and JSON files first (a
    duplicate key is a parse error), then runs the static checks and the tests (see _test_merged), counting only
    failures that the origin branch's tip (HEAD^1 in `folder`) doesn't already have.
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
                code, out = run_process(command, root, 120, _stopping())
            except TimeoutError:
                return f"{command} didn't finish in 120s on the merged tree"
            if code != 0:
                findings = _parse_check_findings(out)
                if findings:
                    if not set(findings) - _known():
                        continue
                    origin_dir = _origin_tree()
                    if origin_dir is not None:
                        try:
                            _, orig_out = run_process(command, origin_dir, 120, _stopping())
                        except TimeoutError:
                            orig_out = ""
                        new_findings = sorted(set(findings) - set(_parse_check_findings(orig_out)) - _known())
                        if not new_findings:
                            continue
                return f"{command} fails on the merged tree:\n{_clip_middle(out.strip(), 3000)}"
        return _test_merged(root, _origin_tree)


def _verify_rest(folder: str, changed: list[str]) -> str | None:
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
    kept for the answer (see _flaky_note).
    """
    tests = test_command()
    if not tests:
        return None
    whole = tests + _parallel(tests)
    info = _baseline.setdefault(workspace(), {})
    with _full_suite():
        # What it is until it has ended: a merge out of time leaves here
        info["merge_tests"] = {"scope": "full", "status": "stopped"}
        result = _run_tests_in(root, whole, " (on the merged result)")
    problem = None if result["ok"] else _merge_failures(root, tests, whole, result, origin_tree)
    info["merge_tests"] = _tests_fact("full", result, passed=problem is None)
    info.pop("merge_run", None)
    if problem is None:
        old = "" if result["ok"] else " (nothing that fails is new, or it passed when run again)"
        info["merge_run"] = f"Checked at the merge, the whole suite on the result: `{tests}`: {result['summary']}{old}"
    return problem


def _merge_failures(root: Path, tests: str, whole: str, result: dict,
                    origin_tree: Callable[[], Path | None]) -> str | None:
    """What a failed full run on the merged tree says against the change, or None (see _test_merged)."""
    if result.get("unfinished"):
        # Nothing to compare: not even that the origin branch's tests can't finish either makes this a pass
        return f"it can't be told whether the tests pass on the merged tree. {result['output'][-2000:]}"
    new_failing = sorted(set(result["failing"]) - _known())
    if result["failing"] and not new_failing:
        return None
    # The check compared nothing when it left the whole suite to this run: what it lets through, this does too
    due = bool(_baseline.get(workspace(), {}).get("full_run_due"))
    every_failure_counts = due and (_var("TEST_BASELINE") or "true").lower() == "false"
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
            old = _failing_again(origin_dir, tests, there, " (the failing tests, on the origin branch)",
                                 no_word_there)[0] if origin_dir is not None and there else set()
            left = [name for name in new_failing if name not in old]
            if not left:
                return None
            no_word: dict[str, str] = {}
            again, unknown, output = _failing_again(root, tests, left, " (once more on the merged result)", no_word)
            broken = [name for name in left if name in again | unknown]
            flaky = [name for name in left if name not in broken]
            if flaky:
                _baseline.setdefault(workspace(), {})["merge_flaky"] = flaky
            if not broken:
                return None
            # Only what was seen is said to fail, or not to: a rerun that couldn't finish shows neither
            undecided = {name: no_word_there[name] for name in broken if name in no_word_there and name not in no_word}
            seen = [name for name in broken if name not in no_word and name not in undecided]
            more = f" and {len(seen) - 20} more" if len(seen) > 20 else ""
            said = [f"these tests fail on the merged tree and not on the origin branch: {', '.join(seen[:20])}{more}"
                    ] if seen else []
            if undecided:
                said.append(f"tests fail on the merged tree, and {_why_not_compared(undecided, 'on the origin branch')}")
            if no_word:
                said.append(f"it can't be told whether these tests, which failed on the merged tree, pass there when run "
                            f"again: {', '.join(sorted(no_word)[:20])} ({'; '.join(dict.fromkeys(no_word.values()))})")
            return "; ".join(said) + f"\n{output[-2000:]}"
        if origin_dir is not None:
            with _full_suite():
                origin_result = _run_tests_in(origin_dir, whole, " (on the origin branch)")
            new_failing = sorted(set(result["failing"]) - set(origin_result["failing"]) - _known())
            if not new_failing:
                return None
            if origin_result.get("unfinished"):
                not_told = _why_not_compared({"": origin_result["summary"]}, "on the origin branch")
    elif due and not every_failure_counts:
        # No names for what failed (not pytest): a suite that fails on the origin branch too isn't the change's doing
        origin_dir = origin_tree()
        if origin_dir is not None:
            with _full_suite():
                there_too = _run_tests_in(origin_dir, whole, " (on the origin branch)")
            if there_too.get("unfinished"):
                not_told = _why_not_compared({"": there_too["summary"]}, "on the origin branch")
            elif not there_too["ok"]:
                return None
    return (f"the tests fail on the merged tree ({result['summary']}{'; ' + not_told if not_told else ''}): "
            + ", ".join(new_failing[:20]) + "\n" + result["output"][-2000:])


def _flaky_note() -> str:
    """The tests the merge's re-check found flaky, said once for the answer ("" when there are none)."""
    flaky = _baseline.get(workspace(), {}).pop("merge_flaky", [])
    if not flaky:
        return ""
    more = f" and {len(flaky) - 20} more" if len(flaky) > 20 else ""
    return (f"Flaky tests, which failed in the full run on the merged result and passed when run again: "
            f"{', '.join(flaky[:20])}{more}")


# What the commit agent sees of the diff (some 8,000 tokens): every changed file gets a share
COMMIT_DIFF_CHARS = 24_000
COMMIT_RULES_CHARS = 1500
# For what the rounds between the first and the last said, all together
COMMIT_BETWEEN_CHARS = 3000
# The last answer, and what was decided on the way: how many answers to questions, and how much of each
COMMIT_ANSWER_CHARS = 3000
COMMIT_DECISIONS, COMMIT_QUESTION_CHARS, COMMIT_DECISION_CHARS = 5, 500, 1500
# How ask_user's result starts when the question waits for a person who is away (meta.py)
NOT_ANSWERED = "The person is away. Your question ("
_UNUSABLE_SUBJECT_STARTS = ("#", "@", "-", "*", "`")
# A subject's length limit: the usual one, or up to the second where the repository's own subjects run longer
SUBJECT_CHARS, LONGEST_SUBJECT_CHARS = 72, 120
# "fix(profile): ", "feat: ": the prefixes of conventional commits
_SUBJECT_PREFIX = re.compile(r"^(?:(?:feat|fix|docs|style|refactor|perf|tests?|build|ci|chore|revert)(?:\([^)]*\))?"
                             r"|\w+\([^)]*\))!?:(?:\s+|$)", re.IGNORECASE)
_PREFIX_RULE = re.compile(r"conventional.commits?|\btype\(|\b(?:feat|fix|chore)(?:\([^)]*\))?:", re.IGNORECASE)
# A rule against them: the negation comes just before the prefix, in the same clause ("Don't use `feat:` prefixes"), so
# "chore: changes that don't touch src" isn't one, or it follows as "Conventional Commits aren't used here"
_PREFIX_BAN = re.compile(r"(?:\b(?:no|not|never|without|avoid)\b|n't\b)(?!\s+(?:longer|more)\s+than)[^.,;:!?]{0,60}?"
                         r"(?:conventional.commits?|\btype\(|\b(?:feat|fix|chore)(?:\([^)]*\))?:|\b(?:type|scope)\W+prefix)"
                         r"|(?:conventional.commits?|prefix(?:es)?)\s+(?:(?:are|is)\s+not|aren't|isn't)\b", re.IGNORECASE)
# "modulus/core: ", "net/http: ": a folder as the prefix, which some repositories use
_FOLDER_PREFIX = re.compile(r"^[\w.-]+(?:/[\w.-]+)+:\s+(?=\S)")
# A subject that says how many files changed, which older versions wrote
_COUNTS_FILES = re.compile(r"^(?:Update|Change|Modify|Edit) .+ and \d+ (?:other|more) files?$", re.IGNORECASE)


def _commit_rules(root: Path) -> str:
    """
    What AGENTS.md and CONTRIBUTING.md say about commit messages: only the paragraphs and list items about them, since
    whole sections are long enough that cutting them to size loses the rule itself.
    """
    snippets: list[str] = []
    for name in ("AGENTS.md", "CONTRIBUTING.md"):
        path = root / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        blocks: list[tuple[bool, list[str]]] = [(False, [])]    # (under a heading about commits, its lines)
        about, fenced = 0, False                                # that heading's level, 0 outside one
        for line in text.splitlines():
            if line.lstrip().startswith("```"):
                fenced = not fenced
            heading = None if fenced else re.match(r"(#{1,6})\s+(.*)", line)
            if heading:
                level = len(heading.group(1))
                if not about or level <= about:
                    about = level if re.search(r"\bcommits?\b", heading.group(2), re.IGNORECASE) else 0
                blocks.append((bool(about), []))
            elif not fenced and (not line.strip() or re.match(r"[-*+]\s|\d+[.)]\s", line)):
                blocks.append((bool(about), [line] if line.strip() else []))
            else:
                blocks[-1][1].append(line)
        found = [(under, "\n".join(lines).strip()) for under, lines in blocks if lines]
        mentions = [b for under, b in found if under or re.search(r"\bcommits?\b", b, re.IGNORECASE)]
        messages = [b for under, b in found if under or (b in mentions and re.search(
            r"message|subject|imperative|prefix|conventional", b, re.IGNORECASE))]
        if mentions:
            snippets.append(f"From {name}:\n" + "\n\n".join(messages or mentions))
    return _clip_middle("\n\n".join(snippets), COMMIT_RULES_CHARS) if snippets else ""


def _recent_subjects(count: int = 20) -> list[str]:
    """The subjects of the repository's latest commits, without merges and the ones Modulus's worktrees make."""
    from modulus.core.worktree import LEFTOVER_MESSAGE, SNAPSHOT_MESSAGE

    code, out = _run(["git", "log", "--no-merges", f"-{count + 5}", "--format=%s"], 10)
    if code != 0:      # no commits yet
        return []
    return [s for s in out.splitlines() if s.strip() and not _COUNTS_FILES.match(s)
            and not s.startswith((LEFTOVER_MESSAGE, SNAPSHOT_MESSAGE))][:count]


def _uses_prefixes(rules: str, recent: list[str]) -> bool:
    """
    Whether the repository's commits start with type(scope): as its rules say, else (they don't say, or say both) as
    most recent ones do.
    """
    sentences = re.split(r"(?<=[.!?])\s+|\n\s*\n|\n(?=\s*[-*+]\s)", rules)
    banned = [s for s in sentences if _PREFIX_BAN.search(s)]
    asked = [s for s in sentences if _PREFIX_RULE.search(s) and s not in banned]
    if bool(banned) != bool(asked):
        return bool(asked)
    return bool(recent) and 2 * sum(bool(_SUBJECT_PREFIX.match(s)) for s in recent) >= len(recent)


def _subject_limit(recent: list[str]) -> int:
    """How long a subject may be: 72 characters, or as long as the repository's when a quarter or more are longer."""
    longer = [len(s) for s in recent if len(s) > SUBJECT_CHARS]
    return min(max(longer), LONGEST_SUBJECT_CHARS) if longer and 4 * len(longer) >= len(recent) else SUBJECT_CHARS


def _cut_off_request(subject: str, request: str) -> bool:
    """Whether a subject is the request's first words, stopped in the middle of a sentence."""
    words = request.split()
    if words and words[0].lower() in PREFIXES:
        words = words[1:]
    asked, start = " ".join(words).lower(), " ".join(subject.split()).rstrip(".…'\" ").lower()
    rest = asked[len(start):]
    return len(start) >= 30 and asked.startswith(start) and bool(rest) and rest[0] not in ".!?;:,"


def _usable_commit_message(raw: str, rules: str = "", recent: list[str] | None = None, request: str = "",
                           diff: str = "", last: bool = False,
                           files: Iterable[commit_message.Changed] = ()) -> tuple[str | None, str]:
    """
    The commit agent's message ready to use, or None when it can't be, and what was wrong with it ("" for nothing).
    What surrounds the message and a prefix the repository doesn't use are taken off rather than losing the message.
    When the agent won't be asked again (`last`), a subject that's too long is cut where a clause ends, and sentences
    with internal labels are left out. `diff` tells such a label from what the change is about, and `files`, the change's,
    a message that says nothing was built when something was.
    """
    recent = recent or []
    cleaned = commit_message.unwrap(raw or "")
    if not cleaned:
        return None, "it was empty"
    first, _, rest = cleaned.partition("\n")
    first, problem = first.strip(), ""
    prefix = _SUBJECT_PREFIX.match(first)
    if not prefix and not any(_FOLDER_PREFIX.match(s) for s in recent):
        prefix = _FOLDER_PREFIX.match(first)
        if prefix and prefix.group(0).strip() in rules:
            prefix = None
    if prefix and prefix.end() == len(first):
        return None, "its subject was only a prefix"
    if prefix and (prefix.re is _FOLDER_PREFIX or not _uses_prefixes(rules, recent)):
        problem = f"the prefix \"{prefix.group(0).strip()}\" isn't used in this repository"
        first = first[prefix.end():]
        if re.match(r"[a-z]+(\s|$)", first) and 2 * sum(s[0].isupper() for s in recent) >= len(recent):
            first = first[0].upper() + first[1:]
    limit = _subject_limit(recent)
    if first.startswith(_UNUSABLE_SUBJECT_STARTS):
        return None, f"its first line starts with \"{first[0]}\", so it isn't a subject"
    if _COUNTS_FILES.match(first):
        return None, "its subject counts files instead of saying what changed"
    message = f"{first}\n{rest}" if rest else first
    if label := commit_message.find_label(message, diff):
        # One in brackets or in front of the subject comes off. In the body it takes its sentence along, so the agent
        # may write that again first
        bare = commit_message.without_labels(message, diff)
        if bare is None or not last and commit_message.find_label(rest, diff):
            return None, f"it has the internal label \"{label}\", which says nothing to a reader of the history"
        message = bare
        first, _, rest = message.partition("\n")
    if len(first) > limit:
        shorter = commit_message.shorten(first, limit) if last else None
        if shorter is None:
            return None, f"its subject has {len(first)} characters, more than {limit}"
        first, message = shorter, f"{shorter}\n{rest}" if rest else shorter
    if first.endswith(("...", "…")) or _cut_off_request(first, request):
        return None, "its subject is cut off"
    # Not repaired: one that's wrong about this may be about something else altogether
    if denial := commit_message.find_denial(message, files):
        return None, denial
    return message, problem


def _file_kind(name: str) -> str:
    return "test" if is_test_file(name) else "doc" if is_doc_file(name) else "code"


def _commit_files(staged: bool = False) -> tuple[list[commit_message.Changed], str]:
    """
    The files the next commit changes, and its diff: what's staged, or before that everything uncommitted, without the
    new files a commit leaves out (see _held_back). While the origin branch is being merged in, they're compared with
    that branch: its own commits aren't this change.
    """
    against = "MERGE_HEAD" if _run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], 10)[0] == 0 else "HEAD"
    diff = _run(["git", "-c", "core.quotePath=false", "diff", "-M", "--no-ext-diff", "--no-color", "--src-prefix=a/",
                 "--dst-prefix=b/", *(["--cached"] if staged else []), against], 60)[1]
    files = commit_message.read_diff(diff, _file_kind)
    if staged:
        return files, diff
    new = _run(["git", "ls-files", "-z", "--others", "--exclude-standard"], 30)[1].split("\0")
    held = _held_back([rel for rel in new if rel])
    for rel in new:
        path = workspace() / rel
        if not rel or rel in held or path.is_symlink() or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        files.append(commit_message.new_file(rel, text, _file_kind))
        diff += f"\n{text}"
    return commit_message.by_weight(files), diff


def _message_from_diff(files: list[commit_message.Changed], rules: str, recent: list[str]) -> str:
    """A commit message from the staged diff alone, with a type prefix where the repository uses them."""
    if not _uses_prefixes(rules, recent):
        return commit_message.describe(files, _subject_limit(recent))
    kinds = {file.kind for file in files}
    message = commit_message.describe(files, _subject_limit(recent) - len("chore: "))
    kind = ("docs" if kinds == {"doc"} else "test" if kinds == {"test"} else
            "feat" if message.startswith("Add ") else "chore")
    after = [s[m.end():] for s in recent if (m := _SUBJECT_PREFIX.match(s))]
    if 2 * sum(s[:1].islower() for s in after) >= len(after):
        message = message[0].lower() + message[1:]
    return f"{kind}: {message}"


def _commit_attempts(text: str, ctx, quick: bool) -> tuple[list[str], str]:
    """
    What the commit agent wrote for this commit, its second try last, and how its step failed ("" when it didn't).
    Only what this round of steps wrote: `text` is the output of the one that led here.
    """
    commit, check, again = (f"{name}{'_quick' if quick else ''}" for name in ("commit", "check_message", "commit_again"))
    first, second = ctx.outputs.get(commit), ctx.outputs.get(again)
    failed = re.match(r"Step '(\w+)' failed:", text or "")
    if failed and failed[1] in (commit, check, again):
        attempts = [] if failed[1] == commit else [first]
    elif text and text == second:
        attempts = [first, second]
    elif text and text in (first, ctx.outputs.get(check)):
        attempts = [first]
    else:
        return [], ""
    return [a for a in attempts if isinstance(a, str)], " ".join(text.split())[:200] if failed else ""


def check_message(text: str, ctx) -> str:
    """
    Flow step: whether the commit agent's message can be used. JSON with "verdict" "ok", or "again" with what was wrong
    and all the agent had, for its one more try. The run's history keeps both.
    """
    rules, recent = _commit_rules(workspace()), _recent_subjects()
    files, diff = _commit_files()
    message, wrong = _usable_commit_message(text, rules, recent, str(ctx.request or ""), diff, files=files)
    if message is not None:
        return json.dumps({"verdict": "ok", "note": wrong})
    quick = "_quick" if ctx.step.endswith("_quick") else ""
    try:
        given = json.loads(ctx.outputs.get(f"prepare_commit{quick}") or "{}")
    except ValueError:
        given = {}
    return json.dumps({"verdict": "again", "problem": wrong, "rejected_message": (text or "")[:2000], **given})


def _choose_message(text: str, ctx, quick: bool, request: str, rejected: dict) -> tuple[str, str]:
    """
    The message for what's staged, and what the answer says about it ("" for nothing): the commit agent's second try,
    else its first, repaired where that's enough, else one written from the diff. Fills in `rejected` (see _merge).
    """
    rules, recent = _commit_rules(workspace()), _recent_subjects()
    files, diff = _commit_files(staged=True)
    attempts, failed = _commit_attempts(text, ctx, quick) if ctx is not None else ([], "")
    message, note, reasons = None, "", []
    for attempt in reversed(attempts):
        message, note = _usable_commit_message(attempt, rules, recent, request, diff, last=True, files=files)
        if message is not None:
            break
        reasons.insert(0, note)
    # As first written, before any repair: the history says what was wrong even when the message could be used after all
    refused = [{"message": attempt[:2000], "why": why} for attempt in attempts for usable, why in
               [_usable_commit_message(attempt, rules, recent, request, diff, files=files)] if usable is None]
    if failed:
        refused.append({"message": "", "why": failed})
        reasons.append(failed)
    from_diff = message is None
    if message is None:
        message = _message_from_diff(files, rules, recent)
    if refused:
        rejected.update(rejected=refused, used=message.partition("\n")[0],
                        written_by="the diff" if from_diff else "the commit agent")
    if from_diff:
        why = "; then ".join(dict.fromkeys(reasons))
        return message, (f"Commit message: the commit agent's was rejected ({why}), so this one is written from the "
                         f"change.") if why else ""
    return message, f"Commit message: {note}, so it was taken off." if note else ""


def _coauthor_trailer_args(message: str) -> list[str]:
    """Return `git commit --trailer ...` args for COMMIT_COAUTHOR when configured and supported."""
    from code_tools.state import COMMIT_COAUTHOR, _git_has_trailers
    value = _var("COMMIT_COAUTHOR", keep_empty=True)
    coauthor = COMMIT_COAUTHOR if value is None else value.strip()
    if not re.fullmatch(r".+\s<[^<>\s]+@[^<>\s]+>", coauthor or ""):
        return []
    if f"Co-authored-by: {coauthor}".lower() in message.lower() or not _git_has_trailers():
        return []
    return ["--trailer", f"Co-authored-by: {coauthor}"]


def prepare_commit(text: str, ctx) -> str:
    """
    Flow step: gather context for `code_commit` when there is uncommitted work to commit before merge.
    Returns JSON with `needed: false` when there is nothing uncommitted, so the flow skips the agent.
    """
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE

    if "review" in getattr(ctx, "outputs", {}):
        review.tell_not_read(ctx, _json(ctx.outputs["review"]))
    orig_ws = ORIGIN_WORKSPACE.get()
    orig_br = ORIGIN_BRANCH.get()
    if not orig_ws or not orig_br or not _is_git():
        return json.dumps({"needed": False})

    # Work a stopped run's worktree committed as leftovers is this change's too: it gets a real message
    _unfold_leftovers(ORIGIN_BASE.get() or orig_br)
    status = _run(["git", "status", "--porcelain"], 30)[1].strip()
    if not status:
        return json.dumps({"needed": False})

    root = workspace()
    request = (getattr(ctx, "request", "") if ctx is not None else "").strip()
    if ctx is not None and ctx.step == "prepare_commit_quick":
        said = [ctx.outputs.get("quick") or ""]
    elif ctx is not None:
        said = _lead_rounds(ctx) or [ctx.outputs.get("lead") or ctx.outputs.get("quick") or ""]
    else:
        said = [""]

    files, _ = _commit_files()
    rules, recent = _commit_rules(root), _recent_subjects()

    payload: dict[str, object] = {
        "needed": True,
        # What was built in the end, then what was decided on the way. The request comes last: it may have asked for
        # something else at first, such as a design before any code
        "last_round": said[-1][:COMMIT_ANSWER_CHARS],
        **({"decisions": decisions} if (decisions := _decisions(ctx)) else {}),
        # The first round says what the change is for; a later one, only what the tests or the reviewer had it fix
        **({"summary": said[0][:2000]} if len(said) > 1 else {}),
        **({"rounds_between": _rounds_between(said)} if len(said) > 2 else {}),
        "stat": commit_message.stat(files),
        "diff": commit_message.digest(files, COMMIT_DIFF_CHARS),
        "recent_subjects": recent,
        "subject_limit": _subject_limit(recent),
        "type_prefixes": _uses_prefixes(rules, recent),
    }
    if rules:
        payload["commit_rules"] = rules
    payload["request"] = request[:2000]
    return json.dumps(payload)


def _lead_rounds(ctx) -> list[str]:
    """What the lead said at the end of each of its rounds on the work that isn't committed yet, the first round first."""
    rounds: list[str] = []
    for entry in getattr(ctx, "trace", None) or []:
        output = entry.get("output")
        if entry.get("step") == "lead" and isinstance(output, str) and output.strip():
            rounds.append(output)
        elif entry.get("step") in ("merge", "merge_quick") and '"verdict": "recheck"' not in str(output)[:40]:
            rounds = []         # what came before is in a commit
    return rounds


def _decisions(ctx) -> list[dict[str, str]]:
    """
    What the quick and the lead agent asked in this request and what was answered, by the person or a coordinator, oldest
    first: the last COMMIT_DECISIONS of them. Questions without an answer yet aren't decisions.
    """
    found: list[dict[str, str]] = []
    for entry in getattr(ctx, "trace", None) or []:
        for call in entry.get("tool_calls") or [] if entry.get("step") in ("quick", "lead") else []:
            answer = str(call.get("result") or "").strip()
            if call.get("name") != "ask_user" or call.get("is_error") or not answer or answer.startswith(NOT_ANSWERED):
                continue
            question = str((call.get("arguments") or {}).get("question") or "").strip()
            found.append({"question": question[:COMMIT_QUESTION_CHARS], "answer": answer[:COMMIT_DECISION_CHARS]})
    return found[-COMMIT_DECISIONS:]


def _rounds_between(said: list[str]) -> list[str]:
    """
    What the rounds after the first and before the last said, for the commit message: what one of them changed inside a
    function isn't in the diff of a large change, which has only its most telling lines.
    """
    between = said[1:-1]
    return [one[:min(1000, COMMIT_BETWEEN_CHARS // len(between))] for one in between]


def _coding_steps(trace: list[dict]) -> list[dict]:
    """The steps of the last run of the coding flow (flows/coding.toml) in a run's trace, wherever it's nested."""
    if any(step.get("step") == "route" for step in trace):
        return trace
    for entry in reversed(trace):
        steps = _coding_steps(entry.get("steps") or entry.get("trace") or [])
        if steps:
            return steps
    return []


def _sent_back(step: dict) -> str:
    """Why a step of the coding flow sent the change back to its agent, "" when it didn't."""
    name, data = str(step.get("step") or ""), _json(step.get("output"))
    verdict = data.get("verdict")
    said = next((line for line in str(data.get("summary") or "").splitlines() if line.strip()), "")
    if name == "review" and verdict == "revise":
        count = len(data.get("problems") or [])
        return f"the review asked for changes ({count} problem{'' if count == 1 else 's'})"
    if name in ("check", "check_quick"):
        if data.get("cut_short"):
            return said
        if verdict == "fix":
            return f"the checks failed: {said}" if said else "the checks failed"
        if name == "check_quick" and verdict == "review":
            return "the check found weakened tests"
    if name in ("merge", "merge_quick") and verdict == "fix":
        return f"{said[:1].lower()}{said[1:]}" if data.get("command") == "merge approval" else f"it couldn't be merged: {said}"
    if name == "give_up" and verdict == "continue":
        return "the person had it go on"
    return ""


def rounds(trace: list[dict]) -> list[dict[str, str]]:
    """
    The chat's `rounds` function: what the quick and the lead agent answered in each round of a request, oldest first,
    and why it went back to work after it. Those whose work is in a commit already too (unlike _lead_rounds).
    """
    found: list[dict[str, str]] = []
    for step in _coding_steps(trace):
        output = step.get("output")
        if step.get("step") in ("quick", "lead"):
            if isinstance(output, str) and output.strip() and not re.match(r"\s*ESCALATE:", output):
                found.append({"answer": output.strip(), "why": "",
                              **({"cut_short": step["cut_short"]} if step.get("cut_short") else {})})
        elif found:
            why = _sent_back(step)
            if why and (step.get("step") != "give_up" or not found[-1]["why"]):
                found[-1]["why"] = why
    return found


def _unfold_leftovers(base: str) -> int:
    """
    Undo the commits a stopped run's worktree made of its leftover work (LEFTOVER_MESSAGE) at the branch's tip,
    keeping their changes, so this merge commits them with the commit step's message: a run stopped during its
    merge and resumed would otherwise merge them as "modulus: uncommitted work from run ...". Their new files are
    untracked again, not staged: some were left out of the commit on purpose, and _gate_new_files only looks at
    untracked ones. Returns how many.

    A run stopped before it committed a merge of the origin branch left a merge commit: undone, that merge is under way
    again, so the next commit is a merge too. Without its second parent, the origin branch's own changes would pass
    for this one's.
    """
    from modulus.core.worktree import LEFTOVER_MESSAGE

    code, log = _run(["git", "log", "--first-parent", "--format=%P%x1f%s", f"{base}..HEAD"], 10)
    undone: list[list[str]] = []        # each commit's parents, the newest commit first
    for line in log.splitlines() if code == 0 else []:
        parents, _, subject = line.partition("\x1f")
        if not subject.startswith(LEFTOVER_MESSAGE):
            break
        undone.append(parents.split())
    if not undone:
        return 0
    before, merged = undone[-1][0], [parent for parents in undone for parent in parents[1:]]
    if not merged:
        return len(undone) if _run(["git", "reset", "-q", "--mixed", before], 30)[0] == 0 else 0
    # Only the files neither side has are new: the ones the merge brought stay staged
    added = [set(_run(["git", "diff", "--name-only", "-z", "--no-renames", "--diff-filter=A", side, "HEAD"], 30)[1]
                 .split("\0")) for side in (before, *merged)]
    new = sorted(set.intersection(*added) - {""})
    if _run(["git", "reset", "-q", "--soft", before], 30)[0] != 0:
        return 0
    if new:
        _run(["git", "--literal-pathspecs", "reset", "-q", "--", *new], 30)
    # Written as a file: git update-ref refuses this one
    path = _run(["git", "rev-parse", "--git-path", "MERGE_HEAD"], 10)[1].strip()
    (workspace() / path).write_text(f"{merged[0]}\n")
    return len(undone)


NOTHING_CHANGED = "nothing changed"


def _not_merged(why: str, branch: str | None = None, worktree: str | None = None) -> dict:
    """What the `merge` event says of work that didn't land on the origin branch: why, and where it is."""
    return {"merged": False, "why_not_merged": why, **({"branch": branch} if branch else {}),
            **({"worktree": worktree} if worktree else {})}


# How many of a change's files the `merge` event names
PROOF_FILES = 50


def _proof(files: Iterable[str]) -> dict[str, Any]:
    """
    What the `merge` event says of a change besides what became of it: `tests`, the run that decided it (see _tests_fact;
    the merge's, else the check's), and `files`, those it changed: how many, and the names of the first PROOF_FILES.
    """
    names = sorted(files)
    if not names:
        return {}
    info = _baseline.get(workspace(), {})
    tests = info.get("merge_tests") or info.get("tests_run")
    return {**({"tests": tests} if tests else {}), "files": {"count": len(names), "paths": names[:PROOF_FILES]}}


def _tell_merge(ctx, facts: dict | None) -> None:
    """Tell whoever follows the request what became of its work, as data (the chat puts it in `task_done`)."""
    emit = getattr(ctx, "emit", None)
    if facts and emit is not None:
        emit({"event": "merge", **facts})


def merge(text: str, ctx) -> str:
    """
    Flow step: merge the request's change (see _merge), and name in the answer the files it changed outside the
    workspace, with their backups: no branch, diff or merge has those. When the commit agent's message was rejected,
    "commit_message" in the JSON says why, so the run's history has it.
    """
    rejected: dict = {}
    files: list[str] = []
    with _merge_in_time(ctx):
        result = _merge(text, ctx, rejected, files)
    data = json.loads(result)
    if data.get("merge"):
        if data["verdict"] != "queued":      # that one is kept before its merge can end
            _keep_change(ctx, data["merge"])
        data["merge"].update(_proof(files))
        note_outside(files)
        result = json.dumps(data)
    _tell_merge(ctx, data.get("merge"))
    if rejected:
        data["commit_message"] = rejected
        result = json.dumps(data)
    note = rewind.outside_note()
    if not note:
        return result
    if data["verdict"] not in ("fix", "recheck"):    # those come back here
        data["answer"] = "\n\n".join(part for part in (data["answer"], note) if part)
    return json.dumps(data)


def _merge(text: str, ctx, rejected: dict | None = None, files: list[str] | None = None) -> str:
    """
    Flow step: commit uncommitted work in the isolated worktree and merge the flow branch into the
    origin branch. Returns JSON with "verdict" ("merged", "nothing", "recheck", or "fix") and "answer".
    A merge that runs out of time (see _merge_in_time) is "nothing", with where the work is in the answer. For a session
    that reports to a coordinator it's "queued": the merge goes on after the request (see _queue_merge).
    When the request ends here, "merge" holds what became of its work: `merged`, and the `commit` and `branch` it's on,
    or `why_not_merged` and the `branch` or folder (`worktree`) that has it, if any.
    `rejected` is filled in when a message of the commit agent's was: each one with why, and the subject used instead.
    `files` gets the files of the change, once it's known that there is one (for _proof).
    """
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE

    files = files if files is not None else []

    _watch_step(ctx)
    quick = getattr(ctx, "step", "") == "merge_quick"
    if ctx is not None and quick:
        answer = ctx.outputs.get("quick") or ""
    elif ctx is not None:
        answer = ctx.outputs.get("lead") or ctx.outputs.get("quick") or ""
    else:
        answer = text or ""
    if _known():
        answer += "\n\nLeft failing as known issues, as you chose:\n" + "\n".join(f"- {name}" for name in sorted(_known()))

    orig_ws = ORIGIN_WORKSPACE.get()
    orig_br = ORIGIN_BRANCH.get()
    _baseline.get(workspace(), {}).pop("merge_run", None)
    if not orig_ws or not orig_br or not _is_git():
        files += changed_files_since_baseline() or []
        return json.dumps({"verdict": "nothing", "answer": _with_checks(answer), "merge": _not_merged(
            "it worked in the folder itself, with no branch to merge", worktree=str(workspace()))})

    root = workspace()
    # Started from a snapshot of the person's uncommitted files: the snapshot isn't the change
    base = ORIGIN_BASE.get()
    start = _baseline.get(root, {}).get("start")
    # Before the leftovers are taken apart: that's no change of this request
    untouched = bool(start and on_hold() and _tree_state() == start)
    _unfold_leftovers(base or orig_br)
    status = _run(["git", "status", "--porcelain"], 30)[1].strip()
    ahead_out = _run(["git", "rev-list", "--count", f"{base or orig_br}..HEAD"], 10)[1].strip()
    has_commits = ahead_out.isdigit() and int(ahead_out) > 0
    began = _baseline.get(root, {}).get("began") or _baseline.get(root, {}).get("snapshot")
    if not status and not has_commits and began and landed_by_hand(root, orig_br, began):
        note = f"This work is already on {orig_br}: there was nothing left to merge."
        answer = _with_checks(answer)
        return json.dumps({"verdict": "merged", "answer": f"{answer}\n\n{note}" if answer else note, "merge": {
            "merged": True, "branch": orig_br, "commit": _run(["git", "rev-parse", orig_br], 10)[1].strip()}})
    if not status and not has_commits:
        return json.dumps({"verdict": "nothing", "answer": answer, "merge": _not_merged(NOTHING_CHANGED)})
    request = str(getattr(ctx, "request", "") or "") if ctx is not None else ""
    asked = request.partition(EARLIER_REQUEST)[0]
    on_branch = _run(["git", "branch", "--show-current"], 10)[1].strip()
    stays = held_back(asked, on_branch, orig_br, untouched)
    if has_commits and not status and start and _tree_state() == start and (stays or not ASKS_TO_MERGE.search(asked)):
        # This request changed nothing: what's on the branch is an earlier request's unmerged work, which waits to
        # be asked for rather than going in with an answer to something else
        note = f"Earlier unmerged work is still on {on_branch} (`git diff {orig_br}...{on_branch}` shows it): " + (
            f"{stays}." if stays else f"say \"merge it\" to merge it into {orig_br}.")
        return json.dumps({"verdict": "nothing", "answer": f"{answer}\n\n{note}" if answer else note,
                           "merge": _not_merged(stays or f"{NOTHING_CHANGED}, and an earlier request's work still isn't "
                                                "merged", on_branch)})

    state = _tree_state()
    checked_state = _baseline.get(root, {}).get("checked_state")
    due = bool(_baseline.get(root, {}).get("full_run_due"))
    if state and checked_state != state or due and not _full_run_at_merge(ctx, changed_files_since_baseline() or []):
        # The files changed since the check, or a setting did and the merge won't run what the check left to it
        return json.dumps({"verdict": "recheck", "answer": answer})

    branch = _run(["git", "branch", "--show-current"], 10)[1].strip()
    held: dict[str, str] = {}
    caches: list[str] = []
    staged = False
    if status:
        caches, held = _gate_new_files()
        _run(["git", "add", "-A"], 60)
        if caches or held:
            _run(["git", "reset", "-q", "--", *caches, *held], 60)
        staged = _run(["git", "diff", "--cached", "--quiet"], 30)[0] != 0
    left_out = ""
    if held:
        note = ", ".join(f"{f} ({why})" for f, why in held.items())
        left_out = (f"\n\nNew files left out of the commit, copied to your working tree uncommitted for you to "
                    f"decide: {note}")
        answer += left_out
    if status and not staged and not has_commits:
        _hand_over(held, caches, orig_ws)
        files += held
        return json.dumps({"verdict": "nothing", "answer": answer, "merge": _not_merged(
            "it only made new files that were left out of the commit, uncommitted in the checkout",
            worktree=orig_ws) if held else _not_merged(NOTHING_CHANGED)})
    if status and staged:
        identity: list[str] = []
        if _run(["git", "config", "user.name"], 10)[0] != 0:
            identity += ["-c", "user.name=modulus"]
        if _run(["git", "config", "user.email"], 10)[0] != 0:
            identity += ["-c", "user.email=modulus@localhost"]
        message, wrong = _choose_message(text, ctx, quick, request, rejected if rejected is not None else {})
        trailer_args = _coauthor_trailer_args(message)
        code, out = _run(["git", *identity, "commit", *trailer_args, "-m", message], 60)
        if code != 0:
            return json.dumps({
                "verdict": "fix",
                "answer": answer,
                "command": "git commit",
                "summary": f"Could not commit changes: {out.strip()}",
                "new_failures": [],
                "branch": branch,
                "reason": out.strip(),
            })
        if wrong:
            answer = f"{answer}\n\n{wrong}" if answer else wrong

    if not branch:
        sha = _run(["git", "rev-parse", "--short", "HEAD"], 10)[1].strip()
        branch = f"modulus/detached-{sha}"
        code, out = _run(["git", "checkout", "-b", branch], 30)
        if code != 0:
            return json.dumps({
                "verdict": "fix",
                "answer": answer,
                "command": "git checkout",
                "summary": f"Could not put detached HEAD on a branch: {out.strip()}",
                "new_failures": [],
                "branch": branch,
                "reason": out.strip(),
            })
    if branch == orig_br:
        files += changed_files_since_baseline() or []
        tip = _run(["git", "rev-parse", "HEAD"], 10)[1].strip()
        return json.dumps({"verdict": "nothing", "answer": _with_checks(answer),
                           "merge": {"merged": True, "commit": tip, "branch": branch}})

    since = work_start(root, orig_br, base)
    files += _own_files(orig_br, since if base else None)
    if stays:
        _hand_over(held, caches, orig_ws)
        said = f"Left on branch {branch}, not merged into {orig_br}: {stays}."
        return json.dumps({"verdict": "nothing", "answer": "\n\n".join(part for part in (_with_checks(answer), said) if part),
                           "merge": _not_merged(stays, branch)})
    if ASKS_NOT_TO_COMMIT.search(request) and _asks_not_to_commit(request, files):
        said, facts = _leave_uncommitted(_with_checks(answer), branch, orig_ws, orig_br, base, root, held, caches)
        return json.dumps({"verdict": "nothing", "answer": said, "merge": facts})
    decided = _merge_decision(branch, orig_br, since)
    if decided is not None:
        verdict, said = decided
        if verdict == "fix":
            return json.dumps({"verdict": "fix", "answer": answer, "command": "merge approval",
                               "summary": f"The person didn't merge it yet, and said: {said}", "new_failures": [],
                               "branch": branch, "reason": said})
        _hand_over(held, caches, orig_ws)
        answer = _with_checks(answer)
        return json.dumps({"verdict": "nothing", "answer": f"{answer}\n\n{said}" if answer else said,
                           "merge": _not_merged('left on its branch for the person to merge (MERGE_APPROVAL = "ask")',
                                                branch)})
    since, tree = _run(["git", "rev-parse", f"{since}^{{commit}}", "HEAD^{tree}"], 10)[1].split()[-2:]
    # A full run at the check counts only for exactly the files being merged: not when some were left out of the commit,
    # or a commit hook changed them
    due = due or _baseline.get(root, {}).get("full_tree", tree) != tree
    change = _Change(answer, branch, orig_ws, orig_br, base, root, held, caches, left_out, since, due, tuple(files))
    return _queue_merge(change, ctx) or _land(change, ctx)


@dataclass(frozen=True)
class _Change:
    """A change committed on its branch, with all its merge needs to know."""

    # What the lead said, which the merge's own words are added to
    answer: str
    branch: str
    orig_ws: str
    orig_br: str
    # The snapshot of the person's uncommitted files the branch started from, if any
    base: str | None
    root: Path
    # New files left out of the commit, with why, and the caches among them; and what the answer says of the first
    held: dict[str, str]
    caches: list[str]
    left_out: str
    # The commit the change is compared with, for the evidence
    since: str
    # The whole suite hasn't passed on exactly these files
    due: bool
    # The files it changed
    files: tuple[str, ...] = ()


def _land(change: _Change, ctx, on_landed: Callable[[str], None] | None = None) -> str:
    """Merge a committed change into the origin branch: the merge step's JSON (see _merge)."""
    from modulus.core.resources.agent import Stopped
    from modulus.core.resources.flow import merge_flow_branch

    answer, branch, orig_ws, orig_br, base = change.answer, change.branch, change.orig_ws, change.orig_br, change.base
    root, held, caches, left_out, since = change.root, change.held, change.caches, change.left_out, change.since
    landed: list[str] = []

    def note_landed(commit: str) -> None:
        landed.append(commit)
        if on_landed is not None:
            on_landed(commit)
    try:
        ok, msg = merge_flow_branch(orig_ws, orig_br, branch, worktree=str(root), verify=_verify_merged, base=base,
                                    stopped=_stopping(), on_landed=note_landed,
                                    verify_rest=_verify_rest if change.due else None)
    except Stopped as exc:
        if ctx is None or not getattr(ctx, "timeout", None) or ctx.stopped():
            raise       # the person stopped the request
        # Nothing is handed over to the person's checkout: what was left out of the commit stays with the work (the
        # worktree commits it to the branch when it closes), except the caches
        _hand_over({}, caches, orig_ws)
        if left_out:
            answer = answer.replace(left_out, left_out.replace("copied to your working tree uncommitted",
                                                               "kept on the branch in a commit of their own"))
        notes = [_with_checks(answer), f"not merged: the check timed out; the work is on branch {branch}"]
        if str(exc) != str(Stopped()):
            notes.append(str(exc))
        return json.dumps({"verdict": "nothing", "answer": "\n\n".join(note for note in notes if note),
                           "merge": _not_merged("the check timed out", branch)})
    flaky = _flaky_note()
    if flaky:
        answer = f"{answer}\n\n{flaky}" if answer else flaky
    if not ok and msg.startswith(PERSON_SIDE):
        # Refused by the state of the person's checkout (another branch, their own uncommitted files in the way):
        # nothing the lead can change fixes that, so the answer goes out now and says where the work is
        note = f"Not merged yet: {msg}"
        answer = _with_checks(answer)
        return json.dumps({"verdict": "nothing", "answer": f"{answer}\n\n{note}" if answer else note,
                           "merge": _not_merged(msg, branch)})
    if not ok:
        return json.dumps({
            "verdict": "fix",
            "answer": answer,
            "command": "merge",
            "summary": msg,
            "new_failures": [],
            "branch": branch,
            "reason": msg,
        })
    # A queued merge has no brief here: the next request finds the branch without work (baseline)
    no_work_left()
    _hand_over(held, caches, orig_ws)
    merged_line = msg if msg.startswith(("Applied", "Everything on")) else f"Merged {branch} into {orig_br}."
    evidence = _evidence(since)
    if evidence:
        # Paragraphs of their own: the answer is shown as Markdown, which would run single lines together
        merged_line += "\n\n" + evidence
    merged_answer = f"{answer}\n\n{merged_line}" if answer else merged_line
    if msg.startswith("Applied"):
        facts = _not_merged("applied uncommitted to the checkout, because it needs the uncommitted files there",
                            worktree=orig_ws)
    else:
        facts = {"merged": True, "branch": orig_br, **({"commit": landed[0]} if landed else {})}
    return json.dumps({"verdict": "merged", "answer": merged_answer, "merge": facts})


# How long a queued merge may work (seconds), its waits for its turn, the locks and the test slot not counted, nor its
# pytest runs, which have limits of their own (suite_watch): with another test command, two runs of the whole suite of up
# to TEST_TIMEOUT each, as the merge step's own limit in flows/coding.toml
QUEUED_MERGE_SECONDS = 2100


def _conflicting_files(change: _Change) -> list[str]:
    """
    The files in which a committed change conflicts with the origin branch as it is now, for the lead to settle. None
    when that can't be told, or when it isn't the lead's to settle: then the merge finds out, and says so.
    """
    from modulus.core.worktree import _flatten_merges, _replay_after

    folder, branch, base = change.orig_ws, change.branch, change.base
    try:
        found = git(folder, "rev-parse", "--verify", "-q", f"refs/heads/{change.orig_br}^{{commit}}")
        head = found.stdout.strip()
        if found.returncode != 0 or is_ancestor(folder, head, branch):
            return []
        merged = merge_trees(folder, head, branch)
        files = merged.conflicts if merged is not None else []
        if base:
            persons = merge_trees(folder, head, base)
            if persons is None or persons.conflicts:
                return []       # update_branch refuses: only the person can settle their own uncommitted files
            # What lands is the work without those files, so it's replayed as the merge does it
            start, target, problem = _flatten_merges(folder, change.orig_br, head, branch, base)
            if not problem:
                files = _replay_after(folder, head, target, start or base, None)[2]
        return [] if not files or already_on(folder, head, branch, base) else files
    except Exception as exc:
        print(f"[modulus] warning: couldn't tell whether {branch} conflicts with {change.orig_br}, so its merge will: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return []


def _queue_merge(change: _Change, ctx) -> str | None:
    """
    For a session that reports to a coordinator: queue the merge of a committed change (modulus/core/merge_queue.py),
    which goes on after the request and takes over its worktree. How it ends is told to the coordinator, not to the
    lead: a failure's fix is a request of its own. A change that conflicts with the origin branch already isn't queued:
    it goes back to the lead. The merge step's JSON, or None when the merge belongs in the request: no coordinator, no
    worktree of its own to leave it, MERGE_APPROVAL = "ask", or a queue that can't be written.
    """
    from modulus.core import merge_queue
    from modulus.core.session_bus import coordinator_of, current_session_context, with_session_context
    from modulus.core.worktree import current_flow_worktree

    session, tree = current_session_context(), current_flow_worktree()
    coordinator = coordinator_of() if ctx is not None and session and tree is not None else None
    if coordinator is None or session is None or tree is None or _asks_before_merging():
        return None
    conflicts = _conflicting_files(change)
    if conflicts:
        why = (f"Merge conflict merging {change.branch} into {change.orig_br}: commits made to {change.orig_br} since "
               f"conflict with the change in {', '.join(conflicts)}. It wasn't queued to merge: bring {change.orig_br} "
               f"into the branch with update_branch, settle the conflict, and report again.")
        return json.dumps({"verdict": "fix", "answer": change.answer, "command": "merge", "summary": why,
                           "new_failures": [], "branch": change.branch, "reason": why})
    # The merge's own copy: it reads whether the full run is due, and notes that run and its flaky tests
    info = copy.deepcopy(_baseline.get(change.root, {}))
    teller = _Teller(change, coordinator.session_id, session, last_change.file_of(ctx))

    def work(stopped: Callable[[], bool]) -> tuple[dict, str]:
        _after_request.set(True)
        with tree.entered(), with_session_context(**session):
            _baseline[change.root] = info
            try:
                facts, said = _land_queued(change, stopped, teller.landed)
                return {**facts, **_proof(change.files)}, said
            finally:
                _baseline.pop(change.root, None)

    try:
        # On a context of its own, with nothing of the request's: its stop flag, its clocks, its agent
        queued = merge_queue.QueuedMerge(change.orig_ws, change.branch, str(change.root),
                                         lambda stopped: contextvars.Context().run(work, stopped), teller.ended)
    except OSError:
        return None
    try:
        teller.queued(queued.lock)
    except OSError:
        queued.withdraw()
        return None
    facts = {**_not_merged("it's queued to merge", change.branch, str(change.root)), "queued": True}
    _keep_change(ctx, facts)
    tree.hand_over()
    queued.start(tree.released)
    after = f", after {queued.ahead} other merge{'' if queued.ahead == 1 else 's'}" if queued.ahead else ""
    note = (f"Queued to merge: branch {change.branch} merges into {change.orig_br}{after}. How it went comes in a "
            f"report of its own.")
    answer = change.answer
    if change.left_out:
        copied = "copied to your working tree uncommitted"
        answer = answer.replace(change.left_out, change.left_out.replace(copied, f"{copied} once it merges"))
    return json.dumps({"verdict": "queued", "answer": "\n\n".join(p for p in (_with_checks(answer), note) if p),
                       "merge": facts})


def _land_queued(change: _Change, stopped: Callable[[], bool], on_landed: Callable[[str], None]) -> tuple[dict, str]:
    """Land a queued change when its turn comes: what became of it (see _not_merged), and the rest of what to say."""
    from modulus.core.worktree import remove_worktree, uncommitted_files

    where = (change.branch, str(change.root))
    if _asks_before_merging():
        return _not_merged('MERGE_APPROVAL was set to "ask" while it was queued, so the person decides', *where), ""
    ctx = SimpleNamespace(timeout=QUEUED_MERGE_SECONDS, stopped=stopped)
    with _merge_in_time(ctx):
        # The request's answer has the lead's words already
        done = json.loads(_land(replace(change, answer="", left_out=""), ctx, on_landed))
    if done["verdict"] == "fix":
        # Its first line says what failed; the tests or the conflict follow it
        why = done["summary"].splitlines()[0]
        facts, said = _not_merged(why, *where), "" if why == done["summary"] else done["summary"]
        said = "\n\n".join(part for part in (said, done["answer"]) if part)
    else:
        facts, said = done["merge"], done["answer"]
    if done["verdict"] != "merged":
        # The folder stays with the work in it, and nothing that would keep it from being tidied away one day
        _hand_over({}, change.caches, change.orig_ws)
        facts = {**facts, "worktree": str(change.root)}
    elif not uncommitted_files(str(change.root)):       # a held-back file the checkout has one of its own for stays here
        remove_worktree({"path": str(change.root), "repo_root": change.orig_ws})
    return facts, said


class _Teller:
    """What a queued merge tells the coordinator, through the mailbox its requests' outcomes go to."""

    def __init__(self, change: _Change, coordinator: str, session: dict, kept: Path | None = None):
        self._change, self._coordinator = change, coordinator
        # Where the change is kept for questions about it (last_change.py)
        self._kept = kept
        self._who = {"session_id": str(session["session_id"]), "task_id": int(session["task_id"])}
        self._lock: Path | None = None
        self._commit = ""
        self._proved: dict[str, Any] = {}

    def _push(self, facts: dict, said: str, if_gone: Path | None = None) -> str | None:
        from modulus.core.resources.runtime.terminal.outcomes import push_merge

        said = "\n\n".join(part for part in (said.strip(), *self._notes(facts)) if part)
        return push_merge(self._coordinator, self._change.branch, facts, said, if_gone=if_gone, **self._who)

    def _notes(self, facts: dict) -> Iterator[str]:
        """How to go on with work that is still on its branch, and where the files left out of the commit are."""
        change = self._change
        if not facts["merged"] and facts.get("branch"):
            bring = f"git merge --squash {change.branch}"
            if change.base:
                # Without the person's uncommitted files it started from. Once the origin branch was merged into it, its
                # commits after them aren't only its own, and one is a merge: then what it changed since both
                own = f"{change.base[:12]}..{change.branch}"
                updated = git(change.orig_ws, "rev-list", "--merges", "-n1", own).stdout.strip()
                bring = (f"git diff --binary {change.since[:12]} {change.branch} | git apply --3way" if updated
                         else f"git cherry-pick --no-commit {own}")
            fine = ("Nothing is wrong with the change: the checkout is in its way. Once that's settled, go on"
                    if str(facts.get("why_not_merged", "")).startswith(PERSON_SIDE) else "To go on")
            yield (f"{fine} with a new request to a worker: it starts from {change.orig_br}, and `{bring}` brings this "
                   f"change in.")
        if change.held:
            listed = ", ".join(f"{name} ({why})" for name, why in change.held.items())
            here = [name for name in change.held if (change.root / name).is_file()]
            yield (f"New files left out of the commit: {listed}. "
                   + (f"In {change.root}, uncommitted: {', '.join(here)}." if here else
                      f"They were copied to {change.orig_ws}, uncommitted, for the person to decide."))

    def queued(self, lock: Path) -> None:
        """It joined the queue: leave what is to be told if this process dies before the merge has ended."""
        self._lock = lock
        problem = self._push(
            _not_merged("the worker's session ended without closing, before its merge did", self._change.branch,
                        str(self._change.root)),
            f"It may have been cut off while it landed: `git log {self._change.orig_br}` shows whether it did, and "
            f"`git stash list` whether uncommitted work in {self._change.orig_ws} was put aside for it.", if_gone=lock)
        if problem:
            raise OSError(problem)

    def landed(self, commit: str) -> None:
        self._commit, self._proved = commit, _proof(self._change.files)
        self._push(self._merged(), "The worker's session ended right after that.", if_gone=self._lock)

    def _merged(self) -> dict:
        return {"merged": True, "branch": self._change.orig_br, "commit": self._commit, **self._proved}

    def ended(self, outcome: tuple[dict, str]) -> None:
        facts, said = outcome
        if self._commit and not facts.get("merged"):
            # Something broke after it landed
            facts, said = self._merged(), f"Then: {facts.get('why_not_merged')}. {said}"
        last_change.settled(self._kept, self._change.branch,
                            {key: value for key, value in facts.items() if key not in ("tests", "files")})
        problem = self._push(facts, said)
        if problem:
            raise OSError(problem)


# A request that says not to commit: its change is left in the person's working tree, uncommitted
ASKS_NOT_TO_COMMIT = re.compile(
    r"\b(do\s*n[o'\u2019]?t|no\s+need\s+to|without)\s+(git\s+)?commit(ting)?\b|"
    r"\bleave\s+(it|them|this|that|the\s+changes?|everything)\s+uncommitted\b|"
    r"\bno\s+commits?\b|"
    # These two only as an order (_ORDERED). "Never commit" takes the change itself as its object, where that ends: not
    # "this file", "the change log" or "anything secret"
    r"(?P<order>\b(?:git\s+)?commit\s+nothing\b(?!\s+(?:else|but|except|other|besides|apart|beyond|more)\b)|"
    r"\bnever\s+(?:git\s+)?commit\b(?=\s+(?:anything|(?:it|this|that|them|(?:the|my|your)\s+changes?)(?P<own>))\b"
    r"(?:\s*(?:$|\n)|[.,;:!?)\"'`*\u201d\u2019](?!\w)|\s+[-\u2013\u2014&]|"
    r"\s+(?:and|or|nor|yet|either|until|now|here|please|at\s+all)\b|"
    r"(?(own)\s+(?:\(|(?:but|for|unless|without|before|because|since|as|if|when|while)\b)|(?!)))))", re.IGNORECASE)
# Before an order: its clause starts here, or it's said to "you". "The agent must never commit it" is about someone else
_ORDERED = re.compile(r"(?:^|[^\w\s]|\b(?:and|but|or|so|then|also|just|please|you|you\s+(?:must|should)))\s*$|\n\s*$", re.IGNORECASE)
# Text a request may only quote: a fenced block, a block quote, a parametrized test's name, a code span, quotation marks.
# One that isn't closed in its paragraph, or may be an apostrophe or inches, is none: what it holds counts as said
_QUOTE = re.compile(
    r"^[ \t]*(?P<fence>`{3,}|~{3,})[^\n`]*\n(?:(?![ \t]*(?P=fence)).*\n)*[ \t]*(?P=fence)[ \t]*$"
    r"|^[ \t]*>(?!=).*(?:\n[ \t]*>.*)*"
    r"|\btest\w*\[[^\]\n]{0,500}\]"
    r"|(?<![\w`])(?P<ticks>`+)(?![\s`])(?:(?!\n\s*\n)[^`])+(?<!\s)(?P=ticks)(?![\w`])"
    r"|(?P<marks>(?<![\w\"])\"(?![\s\"])(?:(?!\n\s*\n)[^\"])+(?<!\s)\"(?!\w)"
    r"|\u201c(?:(?!\n\s*\n)[^\u201c\u201d])+\u201d"
    r"|(?<![\w'])'(?=\w)(?:[^'\n]|(?<=\w)'(?=\w))+(?<!\s)'(?!\w)"
    r"|\u2018(?:[^\u2018\u2019\n]|(?<=\w)\u2019(?=\w))+\u2019(?!\w))", re.MULTILINE)
# Before a quote that passes an instruction on: 'the owner said: "..."', "Do this:" and a block
_PASSED_ON = re.compile(r"\b(?:(?:said|asked|wrote|told|instructed|requested)(?:\s+(?:me|us|you|to|that|for\s+(?:this|it)))*\s*[:,]?"
                        r"|(?:do|follow|implement|following|task|request|instructions?|brief|prompt)(?:\s+\w+){0,2}\s*:)\s*$",
                        re.IGNORECASE)
# Around quotation marks that only stress the words: 'fix it, "do not commit".'
_STRESSED_AFTER = re.compile(r"(?:[.!?,;]|\b(?:and|but|so|please))\s*$", re.IGNORECASE)
_STRESSED_BEFORE = re.compile(r"\s*(?:please\s*)?(?:[.!;)\n]|$)", re.IGNORECASE)
# The files such a request names right after it ("do not commit uv.lock or build/"): a name with an extension, or a folder
_NAMED_FILE = r"[`\"']?(?!(?:e\.g|i\.e)\b)[\w@~./-]*(?:\.[a-z][a-z0-9_-]*|\w/)(?![\w/])[`\"']?"
_NAMED_FILES = re.compile(r"\s+(?:(?:the|your|my|that|this|any|an?)\s+)?(?:(?:untracked|uncommitted|local|new|generated|stray)\s+)?"
                          rf"(?:file\s+)?({_NAMED_FILE}(?:(?:\s*,)?\s+(?:(?:and|or|nor)\s+)?{_NAMED_FILE})*)")
# Or a kind of file, which isn't the change: "any untracked files (like uv.lock)", "the lockfile"
_FILE_KIND = re.compile(r"\s+(?:any\s+of\s+)?(?:(?:the|your|my|that|this|those|these|any|an?)\s+)?"
                        r"(?:(?:(?:untracked|local|generated|stray)\s+)+files?|(?P<lock>(?:\w+\s+)?lock[\s-]?files?))\b"
                        rf"(?:,?\s+\(?(?:like|such\s+as|e\.g\.|including)\s+(?P<names>{_NAMED_FILE}"
                        rf"(?:(?:\s*,)?\s+(?:(?:and|or)\s+)?{_NAMED_FILE})*))?", re.IGNORECASE)
# What goes on with a list of such files, after what more its sentence says of them ("in the checkout", "(it's mine)")
_LIST_GOES_ON = re.compile(r"(?:\((?!(?:or|and|nor|plus)\b|&)[^()]*\)|[^(.;:!?\n]|\.(?=\w))*?"
                           r"(?<!\s)\s*\(?(?:(?:[,;]\s*)?(?<!\w)(?:(?P<sure>and/or|or|nor|plus|&|as\s+well\s+as|along\s+with|together\s+with)"
                           r"|and)|,)(?=\s)", re.IGNORECASE)
# What comes next is the change, or may be, unless it's known not to be: the next instruction ("and run the tests"). A word
# that is a noun too has to have its object after it ("and fix the parser", not "and test code" or "and work in progress")
_INSTRUCTION = re.compile(
    r"\s+(?:but\b|please\s*(?:$|[.!;\n])|"
    r"(?:(?:then|also|just|please|always|instead|finally|so)\s+)*(?:"
    r"(?:don['\u2019]?t|do\s+not|never)\b|"
    r"(?:run|rerun|say|tell|ask|make|keep|leave|let|add|write|remove|delete|ignore|skip|restore|revert|undo|install|verify|"
    r"ensure|explain|describe|mention|send|give|put|get|go|carry|continue|finish|wait|stop|start|see|read|find|rename|move|"
    r"create|clean|avoid|remember|use|follow|open|close|show|implement|refactor|rewrite|replace|simplify|look|try|bring|be)\b"
    r"(?!\s+(?:(?!(?:the|an?|my|your|our|this|that|these|those|its|all|any)\b)\w+\s+){0,2}"
    r"(?:changes?|edits?|fix(?:es)?|modifications?|commits?|work|code|stuff|refactorings?)\b)|"
    r"(?:fix|test|build|commit|merge|change|update|check|document|release|review|report|push|tag|format|lint|patch|edit|debug|"
    r"handle|address|solve|note|list|plan|search|set|call|pull|rebase|stage|deploy|publish)\s+"
    r"(?:the|an?|my|your|our|this|that|these|those|its?|them|all|any|every\w*|both|only|what|whether|how|why|when|if|again|back|"
    rf"{_NAMED_FILE})(?!\w)))", re.IGNORECASE)
# Or more about the files (", it's mine"), after which the list may still go on
_REMARK = re.compile(
    r"\s+(?:(?:it|this|that|these|those|they|you|there|here)(?:['\u2019]\w+|\s+(?:is|isn|are|aren|was|wasn|were|must|should|"
    r"shouldn|will|won|would|has|have|had|can|cannot|may|might|came|appeared|belongs?|stays?)\b)|"
    r"(?:i(?!\.)|we|he|she|they|which|who|because|since|as|if(?!\s+any\b)|when|once|unless|until|while|although|though)\b)",
    re.IGNORECASE)
# After "or", what else not to do that says nothing of the change
_NOT_TO_DO = re.compile(r"\s+(?:push|tag|publish|release|deploy|stage|touch|modify|delete|remove)\b", re.IGNORECASE)
_LOCK_FILE = re.compile(r"(?:^|/)(?:[^/]*[.-]lock(?:b|\.\w+)?|npm-shrinkwrap\.json|go\.sum)$")
# A file said to be untracked, which "don't commit it" can be about: "an untracked uv.lock", "uv.lock is untracked"
_UNTRACKED_FILE = re.compile(rf"\buntracked\s+(?:file\s+)?(?P<after>{_NAMED_FILE})"
                             rf"|(?P<before>{_NAMED_FILE})\s+(?:is|was)\s+untracked\b", re.IGNORECASE)
# A request that asks for an earlier request's unmerged work to be merged
ASKS_TO_MERGE = re.compile(r"\bmerge\b", re.IGNORECASE)
# Heads the text of an unfinished request in the one that carries on from it (escalate.py): not the person's words now
EARLIER_REQUEST = "## The unfinished request this follows"


def _own_files(orig_br: str, base: str | None) -> list[str]:
    """The files the branch's own commits changed: neither the person's snapshot nor what it merged from the origin."""
    def names(since: str) -> set[str]:
        return set(git_names("diff", "--name-only", "-z", "--no-renames", since) or [])
    changed = names(f"{orig_br}...HEAD")
    return sorted(changed & names(f"{base}..HEAD") if base else changed)


def _it_is_untracked(request: str, asked: re.Match[str]) -> str | None:
    """
    The untracked file that "it" is in "don't commit it", as in "An untracked uv.lock appeared. Don't commit it". None when
    it's the change, or may be: once anything else was named or asked for in between ("Fix the parser, don't commit it").
    """
    if not re.search(r"\bit\b", asked.group(), re.IGNORECASE) and not re.match(r"\s+it\b", request[asked.end():]):
        return None
    line = request[request.rfind("\n", 0, asked.start()) + 1:asked.start()]
    found = None
    for found in _UNTRACKED_FILE.finditer(line):
        pass
    if found is None or re.search(_NAMED_FILE, line[found.end():]):
        return None
    # What follows the file in its own clause is about it, and so is a later one that says "it" too
    own, *later = re.split(r"[.;:!?]\s+", line[found.end():])
    for clause in [*re.split(r",|\b(?:and|so|but|then)\b", own, flags=re.IGNORECASE)[1:], *later]:
        if not re.fullmatch(r"\W*(?:(?:and|so|but|also|please)\W*)*", clause, re.IGNORECASE) \
                and not re.search(r"\bit\b", clause, re.IGNORECASE):
            return None
    return found["after"] or found["before"]


def _only_quoted(request: str) -> list[tuple[int, int]]:
    """
    Where `request` quotes words about not committing rather than saying them: 'the rule about "don't commit"'. A quote
    that is or may be the instruction isn't among them: all of the request, someone's words passed on, or stressed ones.
    """
    quotes = [quote for quote in _QUOTE.finditer(request) if ASKS_NOT_TO_COMMIT.search(quote.group())]
    if not re.search(r"\w", re.sub(r"\A\s*@\w+|^#+ .*$", "", _QUOTE.sub("", request), flags=re.MULTILINE)):
        return []

    def stressed(quote: re.Match[str]) -> bool:
        before = request[max(0, quote.start() - 500):quote.start()]
        sentence = re.split(r"[.!?]\s|\n", before.rstrip())[-1]
        return bool(quote["marks"] and _STRESSED_AFTER.search(before[-20:]) and not _QUOTE.search(sentence)
                    and (quote.group()[-2] in ".!" or _STRESSED_BEFORE.match(request, quote.end())))

    return [quote.span() for quote in quotes
            if not _PASSED_ON.search(request[max(0, quote.start() - 80):quote.start()]) and not stressed(quote)]


def _asks_not_to_commit(request: str, changed: list[str]) -> bool:
    """
    Whether `request` asks for its change to be left uncommitted. "Do not commit uv.lock" names what to keep out of
    the commit, so it asks that only of a change with that file in it (`changed` is the change's files). So does "don't
    commit it" about an untracked file, and "don't commit the lockfile". Which files are "untracked files" the names
    don't tell: that asks it of no change, except for the files given as examples. When the list of files goes on with
    anything but an instruction or a remark ("uv.lock and the change"), it does ask it: work left uncommitted by mistake
    can still be committed, and the other way round it's against the request. Words it only quotes ask nothing.
    """
    def touches(name: str) -> bool:
        name = name.strip("`\"',").removeprefix("./")
        return any(f"/{path}".endswith(f"/{name}") or name.endswith("/") and f"/{name}" in f"/{path}" for path in changed)

    def files_at(at: int) -> tuple[int, bool] | None:
        """Where the files named at `at` end, and whether the change has one of them. None when none are named there."""
        if named := _NAMED_FILES.match(request, at):
            return named.end(), any(touches(name) for name in re.findall(_NAMED_FILE, named.group(1)))
        if kind := _FILE_KIND.match(request, at):
            return kind.end(), (any(touches(name) for name in re.findall(_NAMED_FILE, kind["names"] or ""))
                                or bool(kind["lock"]) and any(_LOCK_FILE.search(path) for path in changed)
                                or not kind["lock"] and bool(re.match(r"\s+(?:changes|edits|modifications)\b", request[kind.end():])))
        return None

    quoted = _only_quoted(request)
    for asked in ASKS_NOT_TO_COMMIT.finditer(request):
        if any(start <= asked.start() and asked.end() <= end for start, end in quoted):
            continue
        if asked["order"] and not _ORDERED.search(request[max(0, asked.start() - 40):asked.start()]):
            continue
        files = files_at(asked.end())
        if files is None and (untracked := _it_is_untracked(request, asked)):
            it = re.compile(r"\s+it\b", re.IGNORECASE).match(request, asked.end())
            files = it.end() if it else asked.end(), touches(untracked)
        if files is None:
            return True
        while files is not None:
            end, touched = files
            if touched:
                return True
            files = None
            if more := _LIST_GOES_ON.match(request, end):
                files = files_at(more.end())
                if files is None and not more["sure"] and _REMARK.match(request, more.end()):
                    files = more.end(), False
                elif files is None and not (_NOT_TO_DO if more["sure"] else _INSTRUCTION).match(request, more.end()):
                    return True
    return False


def _leave_uncommitted(answer: str, branch: str, orig_ws: str, orig_br: str, base: str | None, root: Path,
                       held: dict[str, str], caches: list[str]) -> tuple[str, dict]:
    """
    Apply the branch's change to the person's working tree, uncommitted, as the request asked: the answer, and what
    became of the work (see _not_merged).
    """
    from modulus.core.worktree import apply_flow_branch

    files, error = apply_flow_branch(orig_ws, orig_br, branch, base)
    if error:
        return (f"{answer}\n\nYou asked not to commit, and putting the change in your working tree failed: {error}. "
                f"It's kept on branch {branch}."), _not_merged(
                    f"the request said not to commit, and applying it to the checkout failed: {error}", branch)
    _hand_over(held, caches, orig_ws)
    _run(["git", "checkout", "-q", "--detach"], 30)
    _run(["git", "-C", orig_ws, "branch", "-D", branch], 30)
    names = ", ".join(files[:8]) + (f" and {len(files) - 8} more" if len(files) > 8 else "")
    note = f"Left in your working tree, uncommitted, as you asked: {names or 'no files'}."
    return (f"{answer}\n\n{note}" if answer else note,
            _not_merged("applied uncommitted to the checkout, as the request asked", worktree=orig_ws))


# How merge_flow_branch starts a refusal that comes from the person's checkout rather than from the change
PERSON_SIDE = ("Origin checkout (", "Could not stash", "Uncommitted changes in", "The change needs your uncommitted files")


# New files that are never the change itself: caches and environments tools fill on their own
CACHE_FILES = re.compile(r"(^|/)(__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|node_modules|\.venv|venv|\.tox)/"
                         r"|\.py[co]$|(^|/)\.DS_Store$")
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


def _secret_line(text: str) -> int | None:
    """The line of the first likely credential in `text`, skipping obvious placeholders; None if there's none."""
    for match in SECRET_TEXT.finditer(text):
        if match.group(0).startswith("-----BEGIN") or not PLACEHOLDER_SECRET.search(match.group(0)):
            return text.count("\n", 0, match.start()) + 1
    return None


# New files at least this big are left out of a commit unless the person says otherwise (bytes)
LARGE_NEW_FILE = 1_000_000


def _held_back(files: list[str]) -> dict[str, str]:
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
        elif (line := _secret_line(head.decode("utf-8", errors="replace"))) is not None:
            held[rel] = f"looks like it holds a secret on line {line}"
    return held


def _gate_new_files() -> tuple[list[str], dict[str, str]]:
    """
    Which new files to leave out of this commit: caches always, and the rest of _held_back unless the person
    (when someone can answer) says to commit them. Returns (caches, others with why).
    """
    from modulus.core.resources.human import can_ask_now

    held = _held_back(_untracked())
    caches = [f for f, why in held.items() if why == "cache"]
    others = {f: why for f, why in held.items() if why != "cache"}
    if others and can_ask_now():
        listing = ", ".join(f"{f} ({why})" for f, why in list(others.items())[:20])
        more = f" and {len(others) - 20} more" if len(others) > 20 else ""
        choice = ask_user(f"This change made new files that usually aren't committed: {listing}{more}. Leave them out "
                          f"of the commit (they're copied to your working tree, uncommitted), or commit them too?",
                          ["leave them out", "commit them too"])
        if choice.strip().lower().startswith("commit"):
            others = {}
    return caches, others


def _hand_over(files: dict[str, str], caches: list[str], origin: str) -> list[str]:
    """
    Move files left out of the commit into the person's working tree (never over a file of theirs), and delete
    the caches: the worktree is then clean, so it isn't kept for unfinished work.
    """
    root, moved = workspace(), []
    for rel in files:
        target = Path(origin) / rel
        if target.exists() or not (root / rel).is_file():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(root / rel), target)
        moved.append(rel)
    for rel in caches:
        (root / rel).unlink(missing_ok=True)
    return moved


def _asks_before_merging() -> bool:
    return (_var("MERGE_APPROVAL") or "off").lower() == "ask"


def _merge_decision(branch: str, origin_branch: str, since: str) -> tuple[str, str] | None:
    """
    With MERGE_APPROVAL = "ask", the person decides before a change merges into their branch: None to merge,
    ("kept", why) to leave it on its branch, or ("fix", their words) for the lead to act on. With no one to ask,
    it stays on its branch rather than merging unseen.
    """
    from modulus.core.resources.human import NoOneToAsk

    if not _asks_before_merging():
        return None
    stat = _run(["git", "diff", "--stat", f"{since}..HEAD"], 30)[1].strip()
    keep = (f"Left on branch {branch}, not merged into {origin_branch}. Look at it with `git diff "
            f"{origin_branch}...{branch}`, and merge it with `git merge {branch}`.")
    try:
        choice = ask_user(f"Merge these changes into {origin_branch}?\n\n{_clip_middle(stat, 3000)}",
                          ["merge", "keep it on its branch"])
    except NoOneToAsk:
        return ("kept", keep)
    picked = choice.strip().lower()
    if picked == "merge":
        return None
    if picked.startswith("keep"):
        return ("kept", keep)
    return ("fix", choice.strip())


def give_up(text: str, ctx) -> str:
    """
    Flow step when the rounds of fixing run out. A person watching decides: keep going, leave the failures
    as known issues, or stop; their own words go to the lead agent with another set of rounds. With nobody
    to ask it stops. JSON with "verdict" ("continue", "known" or "stopped"), and for "stopped" the "answer":
    why, and the branch keeping the work.
    """
    from modulus.core.resources.human import can_ask_now

    lead = (ctx.outputs.get("lead") or "") if ctx is not None else ""
    branch = _run(["git", "branch", "--show-current"], 10)[1].strip() if _is_git() else ""
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        data = {}
    failures: list[str] = []
    if isinstance(data, dict) and (data.get("summary") or data.get("command")):
        details = (f"The checks still fail after every round of fixing (`{data.get('command') or 'check'}`): "
                   f"{data.get('summary') or ''}")
        failures = [str(f) for f in data.get("new_failures") or []]
        if failures:
            details += "\n\nNew failures:\n" + "\n".join(f"- {f}" for f in failures[:20])
            if len(failures) > 20:
                details += f"\n- and {len(failures) - 20} more"
        # The summary says why; they can be left as known issues like the new ones
        failures += [str(f) for f in data.get("not_compared") or []]
    else:
        data = {}
        details = "The flow reached its round limit before the changes could be checked and merged."
    if ctx is not None and can_ask_now():
        more, known, stop = "keep fixing", "leave them as known issues and carry on", "stop here"
        said = ask_user(f"{details}\n\nKeep going?", [more, known, stop] if failures else [more, stop]).strip()
        if failures and said == known:
            _baseline.setdefault(workspace(), {})["known"] = sorted(_known() | set(failures))
            ctx.more_rounds()
            return json.dumps({"verdict": "known", "known_issues": failures})
        if said.lower().rstrip(".!") not in ("", "no", "stop", stop):
            ctx.more_rounds()
            note = "The person was asked and wants you to keep going."
            if said != more:
                note = f"The person was asked how to go on, and said: {said}"
            return json.dumps({**data, "verdict": "continue", "note": note})
    failing = " ".join(str(data.get("summary") or "").split())[:500]
    facts = _not_merged(("the checks still fail" + (f": {failing}" if failing else "")) if data else
                        "the rounds of fixing ran out before it could be checked and merged", branch)
    changed = changed_files_since_baseline() or []
    note_outside(changed)
    _tell_merge(ctx, {**facts, **_proof(changed)})
    _keep_change(ctx, facts)
    where = f"on branch `{branch}`" if branch else "in the workspace"
    parts = [lead, "---", details, f"The changes were kept {where} (`git diff` shows them), and your next message "
                                   f"here carries on from them. Tell me how to proceed.",
             rewind.outside_note()]
    return json.dumps({"verdict": "stopped", "answer": "\n\n".join(p for p in parts if p)})


def merge_to_origin() -> str:
    """
    Merge the current isolated flow branch into the user's origin branch and delete the flow branch.
    Serializes merges across concurrent sessions and /parallel tasks, and safely stashes/restores
    uncommitted changes in the origin checkout. Commit your tested changes on the flow branch first.
    """
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE
    from modulus.core.resources.flow import merge_flow_branch

    orig_ws = ORIGIN_WORKSPACE.get()
    orig_br = ORIGIN_BRANCH.get()
    if not orig_ws or not orig_br:
        return "Not running in an isolated flow worktree; nothing to merge."
    if not _is_git():
        return "Workspace is not a git repository."
    if why := on_hold():
        return f"Not merged: {why}. It stays on its branch."
    branch = _run(["git", "branch", "--show-current"], 10)[1].strip()
    if branch == orig_br:
        return f"Current branch ({branch}) is not a separate flow branch."
    status = _run(["git", "status", "--porcelain"], 30)[1].strip()
    if status:
        return "Uncommitted changes remain in the flow worktree; commit them before calling merge_to_origin."
    if not branch:
        # A detached HEAD (after merging main in, or a review round) holds commits no branch points at:
        # give them a branch so they're merged and never lost.
        sha = _run(["git", "rev-parse", "--short", "HEAD"], 10)[1].strip()
        branch = f"modulus/detached-{sha}"
        code, out = _run(["git", "checkout", "-b", branch], 30)
        if code != 0:
            return f"Could not put the detached HEAD on a branch: {out.strip()}"
    ok, msg = merge_flow_branch(orig_ws, orig_br, branch, worktree=str(workspace()), verify=_verify_merged,
                                base=ORIGIN_BASE.get())
    flaky = _flaky_note()
    return (msg if ok else f"Merge failed: {msg}") + (f"\n\n{flaky}" if flaky else "")
