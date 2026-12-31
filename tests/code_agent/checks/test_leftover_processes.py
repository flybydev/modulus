# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a test run leaves behind is ended with it, with real processes: other processes, and run_command's, aren't touched."""
import contextlib
import importlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.agent import Stopped
from tests.support.paths import ROOT
from tests.support.tool_parts import git_flow

run_tests = load_function(f"{HOME_TEMPLATE}/functions/code.run_tests")
run_command = load_function(f"{HOME_TEMPLATE}/functions/code.run_command")

# Longer than any of these tests waits, and not forever should one of them fail
LEAVES_ONE = "sleep 120 > /dev/null 2>&1 & echo $! > left.pid; "


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # Killed, and not collected yet by the process that took it over
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()[:1] not in ("", "Z")


def within(seconds, done):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if done():
            return True
        time.sleep(0.05)
    return done()


@pytest.fixture
def left(repo):
    """The process a run in the workspace left, once it's started."""
    file = repo / "left.pid"

    def pid():
        assert within(20, lambda: file.is_file() and file.read_text().strip())
        return int(file.read_text())
    yield pid
    if file.is_file() and file.read_text().strip():
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(file.read_text()), signal.SIGKILL)


@pytest.fixture
def neighbour():
    """A process that no test run started."""
    process = subprocess.Popen(["sleep", "120"])
    yield process
    process.kill()
    process.wait()


@pytest.mark.parametrize("ending, says", [("echo 1 passed", "1 passed"), ("echo 1 failed; exit 1", "1 failed")])
def test_what_a_test_run_leaves_is_ended_when_it_passes_or_fails(left, neighbour, monkeypatch, ending, says):
    monkeypatch.setenv("CODE_TEST_COMMAND", LEAVES_ONE + ending)
    assert says in run_tests()
    assert within(10, lambda: not alive(left())) and neighbour.poll() is None


def test_what_a_test_run_leaves_is_ended_when_it_signals_its_whole_group(left, neighbour, monkeypatch):
    # The process left behind ignores what ends the run itself
    monkeypatch.setenv("CODE_TEST_COMMAND", "(trap '' TERM; exec sleep 120) > /dev/null 2>&1 & echo $! > left.pid; sleep 1; kill 0")
    run_tests()
    assert within(10, lambda: not alive(left())) and neighbour.poll() is None


def test_what_a_test_run_leaves_is_ended_when_its_time_is_up_or_its_request_is_stopped(repo, left, neighbour, monkeypatch):
    run = f"{LEAVES_ONE} sleep 120"
    assert git_flow._run_tests_now(repo, run, "", 1, False)["code"] == 124
    first = left()
    assert within(10, lambda: not alive(first))
    (repo / "left.pid").unlink()
    monkeypatch.setattr(git_flow, "_stopping", lambda: lambda: (repo / "left.pid").is_file())
    with pytest.raises(Stopped):
        git_flow._run_tests_now(repo, run, "", 60, False)
    assert within(10, lambda: not alive(left())) and neighbour.poll() is None


@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGHUP, signal.SIGTERM])
def test_a_test_run_ends_with_its_session_however_that_ends(repo, left, neighbour, how):
    session = subprocess.Popen(
        [sys.executable, "-c", "import sys\nfrom modulus.core.build import load_function\nload_function(sys.argv[1])()",
         f"{HOME_TEMPLATE}/functions/code.run_tests"],
        env={**os.environ, "CODE_TEST_COMMAND": f"{LEAVES_ONE} echo $$ > run.pid; sleep 120",
             "PYTHONPATH": str(ROOT)}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert alive(left()) and within(10, lambda: (repo / "run.pid").is_file() and (repo / "run.pid").read_text().strip())
        main = int((repo / "run.pid").read_text())
    finally:
        session.send_signal(how)
        session.wait()
    assert within(10, lambda: not alive(left()) and not alive(main)) and neighbour.poll() is None


def test_a_command_may_still_leave_a_process_running(repo, left, monkeypatch):
    monkeypatch.setenv("CODE_APPROVALS", "allow")
    (repo / "start.sh").write_text(LEAVES_ONE)
    assert "exit code 0" in run_command("sh start.sh")
    time.sleep(1)
    assert alive(left())


def test_the_line_matcher_ends_without_its_timer(monkeypatch, tmp_path):
    """The mistake that left three of them running for hours: the timer was gone, and so was the one that asked."""
    matcher = importlib.import_module("code_tools.editing.line_matcher")
    source = Path(str(matcher.__file__)).read_text()
    broken = tmp_path / "line_matcher.py"
    broken.write_text(re.sub(r"signal\.setitimer\(.*\)", "pass", source))
    assert "setitimer" in source and "setitimer" not in broken.read_text()
    process = subprocess.Popen([sys.executable, "-I", "-S", str(broken)], stdin=subprocess.PIPE, text=True)
    try:
        assert process.stdin is not None
        process.stdin.write(json.dumps(["(a+)+$", 0, 1, ["a" * 60 + "!"]]) + "\n")
        process.stdin.close()
        # Its time counts only while it runs: a busy machine gives it less
        assert process.wait(60) == -signal.SIGXCPU
    finally:
        process.kill()
        process.wait()
    # What it says then is what the timer says
    monkeypatch.setattr(matcher, "__file__", str(broken))
    monkeypatch.setattr(matcher, "SLOW_SECONDS", 1)
    with matcher.LineMatcher(re.compile("(a+)+$")) as lines, pytest.raises(matcher.TooSlow):
        lines.matching(["a" * 60 + "!"])
