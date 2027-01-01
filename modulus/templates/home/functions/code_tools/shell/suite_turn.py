# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Which commands run tests, and what they wait for on this machine: one full test run at a time, and cores for the others.
"""

import os
import shlex
from contextlib import AbstractContextManager, nullcontext

from code_tools.checks.running_tests import full_suite_turn, processes_of, share_of_cores, test_command
from code_tools.shell.parsing import SHELLS, inner_commands
from code_tools.state import workspace
from modulus.core.state.machine_lock import MachineLock

# The script a repository runs all its checks with, the whole test suite included
CHECK_SCRIPT = "check.sh"
# pytest options that keep it from running the whole suite: they pick tests, or run none
_PYTEST_PARTIAL = {"--lf", "--last-failed", "--sw", "--stepwise", "--co", "--collect-only", "--version", "-V", "--help",
                   "-h", "--fixtures", "--markers"}
# Those of them that run none
_PYTEST_NO_TESTS = _PYTEST_PARTIAL - {"--lf", "--last-failed", "--sw", "--stepwise"}
# pytest options whose value can be a path that isn't a test to run
_PYTEST_PATH_OPTIONS = {"--ignore", "--deselect", "--rootdir", "--confcutdir", "--junitxml", "--junit-xml", "-c",
                        "--basetemp"}


def _whole_pytest(args: list[str]) -> bool:
    """Whether pytest with these arguments runs the whole suite, rather than the tests a path, -k or -m names."""
    root = workspace().resolve()
    whole = {root, root / "tests", root / "test"}
    before = ""
    for arg in args:
        option, before = before, arg
        if option in _PYTEST_PATH_OPTIONS:
            continue
        if option == "-m":
            if not arg.startswith("not "):    # `-m "not slow"` is still most of it
                return False
        elif arg in _PYTEST_PARTIAL or arg.startswith("-k"):
            return False
        elif not arg.startswith("-"):
            path = (root / arg).resolve()
            if "::" in arg or arg.endswith(".py") or (path.exists() and path not in whole):
                return False
    return True


def _runs_full_suite(command: str) -> bool:
    """Whether a command runs a whole test suite on this machine: check.sh, pytest over everything, or the test command."""
    suite = test_command() or ""
    if command.strip() == suite:
        return True
    try:
        suite_words = [word for word in shlex.split(suite) if not word.startswith("-")]
    except ValueError:
        suite_words = []
    for (program, *args), host in inner_commands(command):
        if host is not None:
            continue
        script = next((a for a in args if not a.startswith("-")), "") if program in SHELLS else program
        if os.path.basename(script) == CHECK_SCRIPT:
            return True
        given = _pytest_arguments(program, args)
        if given is not None:
            if _whole_pytest(given):
                return True
        elif suite_words and [program, *(a for a in args if not a.startswith("-"))] == suite_words:
            return True
    return False


def _pytest_arguments(program: str, args: list[str]) -> list[str] | None:
    """What pytest gets from a command that runs it (`pytest`, `python -m pytest`, `uv run pytest`; not `grep pytest`)."""
    if program == "pytest":
        return args
    at = next((i for i, a in enumerate(args, 1) if a == "pytest"), None)
    if at is None or not (args[0] == "run" or (program.startswith("python") and args[at - 2:at - 1] == ["-m"])):
        return None
    return args[at:]


def _processes_of_some_tests(command: str) -> int:
    """How many processes the pytest runs in a command use at most, 0 when it runs none here."""
    most = 0
    for (program, *args), host in inner_commands(command):
        given = _pytest_arguments(program, args) if host is None else None
        if given is not None and not _PYTEST_NO_TESTS & set(given):
            most = max(most, processes_of(shlex.join(["pytest", *given])))
    return most


def turn_for(command: str) -> AbstractContextManager[MachineLock | None]:
    """What a command waits for before it runs: the full test run's turn, cores for a run of some tests, or nothing."""
    if _runs_full_suite(command):
        return full_suite_turn()
    processes = _processes_of_some_tests(command)
    return share_of_cores(processes, fixed=True) if processes else nullcontext()
