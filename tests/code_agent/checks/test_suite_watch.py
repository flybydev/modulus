# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
When the code agent ends a pytest run that has to finish: once no test finishes any more, rather than after a set time.
The clock is a number each test passes in; real pytest runs only where what it reports matters.
"""
import json
import re
import sys
from pathlib import Path

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.human import pause_on_ask
from tests.support.tool_parts import git_flow

load_function(f"{HOME_TEMPLATE}/functions/code.check")      # puts code_tools on sys.path

from code_tools.checks import suite_watch  # noqa: E402

A, B = "tests/test_a.py::test_a", "tests/test_b.py::test_b[x y]"
STALL, BETWEEN, LONGEST = suite_watch.NO_PROGRESS, suite_watch.BETWEEN_TESTS, suite_watch.LONGEST


def say(watch, *events):
    with (watch._folder / "progress").open("a") as file:
        file.writelines(json.dumps(event) + "\n" for event in events)


def heard(tmp_path, *events, own_limit=None, **options):
    """A watch on a run whose pytest has started, and has said this at second 1."""
    watch = suite_watch.SuiteWatch(tmp_path, unheard=900, **options)
    say(watch, ["session", own_limit], *events)
    assert not watch.expired(1)
    return watch


# ----------------------------
# When a run is ended
# ----------------------------

def test_a_slow_suite_goes_on_while_its_tests_finish_up_to_the_longest_time(tmp_path):
    watch = heard(tmp_path)
    now = 1
    while now + STALL - 1 <= LONGEST:
        now += STALL - 1
        say(watch, ["start", A], ["called", A], ["after", A], ["end", A], ["start", B], ["called", B])
        assert not watch.expired(now), watch.why
    assert now > 900 * 2
    assert watch.expired(LONGEST + 1)
    assert "still going after 60 minutes, the longest a run may take" in watch.why and B in watch.why


def test_a_stuck_suite_is_ended_naming_the_tests_that_were_running(tmp_path):
    watch = heard(tmp_path, ["start", "t.py::done"], ["called", "t.py::done"], ["end", "t.py::done"],
                  ["start", A], ["called", A], ["start", B], ["called", B])
    assert not watch.expired(1 + STALL)
    assert watch.expired(2 + STALL)
    assert watch.why == (f"couldn't finish: no test finished for 12 minutes; 1 test had finished; still running: "
                         f"{A} (for 12 minutes), {B} (for 12 minutes)")


def test_one_stuck_test_does_not_end_a_run_whose_others_go_on(tmp_path):
    watch = heard(tmp_path, ["start", A], ["called", A])
    for now in range(500, 2000, 500):
        say(watch, ["start", B], ["called", B], ["end", B])
        assert not watch.expired(now)
    assert watch.expired(1500 + STALL + 1) and watch.why.endswith(f"still running: {A} (for 37 minutes)"), watch.why


@pytest.mark.parametrize("events, said", [
    ([], "no test was running (pytest was collecting tests"),               # or xdist starts its workers
    ([["start", A]], f"{A} (for 15 minutes, in its fixtures)"),             # a session fixture, say
    ([["start", A], ["called", A], ["after", A]], "in its fixtures)"),      # its teardown
    ([["start", A], ["called", A], ["start", B]], f"{B} (for 15 minutes, in its fixtures)")])
def test_what_is_not_a_test_has_an_allowance_of_its_own(tmp_path, events, said):
    watch = heard(tmp_path, *events)
    assert not watch.expired(1 + BETWEEN)
    assert watch.expired(2 + BETWEEN) and said in watch.why


def test_a_projects_own_limit_for_a_test_comes_first(tmp_path):
    watch = heard(tmp_path, ["start", A], ["called", A], own_limit=1200)
    assert not watch.expired(1 + 1200 + 30)
    assert watch.expired(1 + 1200 + 120)
    # tests/support/time_limit.py isn't a limit anyone can ask for: the default is above it, and above what AGENTS.md suggests
    from tests.support import time_limit
    assert STALL > 600 + time_limit.GRACE and STALL > time_limit.TIME_LIMIT


def test_a_run_that_pytest_says_nothing_about_has_the_limit_of_any_other_command(tmp_path):
    watch = suite_watch.SuiteWatch(tmp_path, unheard=900)
    assert not watch.expired(900) and watch.expired(901) and not watch.heard


def test_a_half_written_line_waits_for_its_end(tmp_path):
    watch = heard(tmp_path)
    with (tmp_path / "progress").open("a") as file:
        file.write(json.dumps(["start", A])[:9])
    assert not watch.expired(2) and watch._running == {}
    with (tmp_path / "progress").open("a") as file:
        file.write(json.dumps(["start", A])[9:] + "\n")
    assert not watch.expired(3) and list(watch._running) == [A]


# ----------------------------
# Which runs, and the limits around them
# ----------------------------

class Limit:
    """A time limit around the run, as a flow step's."""
    paused = 0

    def pause(self):
        self.paused += 1

    def resume(self):
        self.paused -= 1


@pytest.fixture
def runner(monkeypatch):
    """A fake process runner: what it was asked, and `during`, which runs while the command does."""
    asked = {}

    def run(command, folder, timeout, stopped=None, env=None, **options):
        asked.update(command=command, timeout=timeout, env=env, expired=options.get("expired"))
        if "during" in asked:
            asked["during"]()
        return 0, "1 passed"
    monkeypatch.setattr(git_flow, "run_process", run)
    return asked


def test_the_limits_around_a_run_stand_still_once_pytest_is_heard_from(tmp_path, runner):
    limit = Limit()

    def during():
        assert not runner["expired"](5) and limit.paused == 0
        Path(runner["env"]["MODULUS_TEST_PROGRESS"]).write_text('["session", null]\n')
        assert not runner["expired"](6) and limit.paused == 1
    runner["during"] = during
    with pause_on_ask(limit):
        assert git_flow._run_tests_in(tmp_path, "pytest -q", "")["ok"]
    assert limit.paused == 0 and not Path(runner["env"]["MODULUS_TEST_PROGRESS"]).parent.exists()


@pytest.mark.parametrize("command, limit, seconds", [("npm test", None, 900), ("pytest a.py", 120, 120)])
def test_other_commands_and_runs_with_a_limit_keep_it(tmp_path, runner, command, limit, seconds):
    git_flow._run_tests_in(tmp_path, command, "", limit=limit)
    assert runner["timeout"] == seconds and runner["expired"] is None and "PYTEST_PLUGINS" not in runner["env"]


@pytest.mark.parametrize("value, seconds", [("1500", 1500), ("", STALL), ("soon", STALL), ("0", STALL)])
def test_the_time_without_progress_is_a_setting(monkeypatch, value, seconds):
    from modulus.core import settings
    settings.set_var("TEST_NO_PROGRESS", value)
    assert git_flow._no_progress() == seconds


# ----------------------------
# With pytest itself
# ----------------------------

TESTS = """import os
import time

import pytest


@pytest.fixture(scope="session")
def ready():
    return True


def test_good(ready):
    # A pytest run that a test starts isn't the one that's watched
    assert not any("modulus_test_progress" in value for value in os.environ.values())
    assert "MODULUS_TEST_PROGRESS" not in os.environ


def test_bad():
    assert False
"""
STUCK = "\n\ndef test_stuck():\n    time.sleep(600)\n"


def project(folder: Path, addopts: str, *more: str) -> str:
    (folder / "pytest.ini").write_text(f"[pytest]\naddopts = {addopts}\n")
    (folder / "test_some.py").write_text(TESTS + "".join(more))
    return f"{sys.executable} -m pytest -p no:cacheprovider"


@pytest.mark.parametrize("workers", ["", " -n 2"])
@pytest.mark.parametrize("addopts", ["-qq", "-v"])
def test_a_real_run_that_gets_stuck_says_which_test_was_running(tmp_path, monkeypatch, workers, addopts):
    class ClockThatJumps(suite_watch.SuiteWatch):
        """Hours pass once the other two have finished and the last one's own code runs."""
        def expired(self, elapsed):
            stuck = self.finished == 2 and any(own for _, own in self._running.values())
            return super().expired(elapsed + (STALL + 60 if stuck else 0))
    monkeypatch.setattr(suite_watch, "SuiteWatch", ClockThatJumps)
    result = git_flow._run_tests_in(tmp_path, project(tmp_path, addopts, STUCK) + workers, "")
    assert result["unfinished"] and not result["ok"] and result["failing"] == [], result
    assert "2 tests had finished; still running: test_some.py::test_stuck (for " in result["summary"]
    assert "Failed before that: test_some.py::test_bad" in result["output"]


@pytest.mark.parametrize("workers", ["", " -n 2"])
def test_the_output_of_a_watched_run_is_the_same(tmp_path, workers):
    command = project(tmp_path, "-q") + workers
    # pytest-xdist prints which worker had which test
    watched, plain = ({**result, "output": re.sub(r"in [\d.]+s|\[gw\d\]", "", result["output"])} for result in (
        git_flow._run_tests_in(tmp_path, command, ""), git_flow._run_tests_in(tmp_path, command, "", limit=300)))
    assert watched["failing"] == ["test_some.py::test_bad"] and "1 failed, 1 passed" in watched["summary"], watched
    assert sorted(watched["output"]) == sorted(plain["output"])


def test_a_crashed_worker_does_not_leave_its_test_running(tmp_path, monkeypatch):
    seen = []

    class Kept(suite_watch.SuiteWatch):
        def __init__(self, *args, **options):
            super().__init__(*args, **options)
            seen.append(self)

        def env(self, python_path):
            self._file = tmp_path / "progress"      # kept after the run
            return super().env(python_path)
    monkeypatch.setattr(suite_watch, "SuiteWatch", Kept)
    command = project(tmp_path, "-q", "\n\ndef test_crash():\n    os._exit(1)\n") + " -n 2"
    result = git_flow._run_tests_in(tmp_path, command, "")
    assert "test_some.py::test_crash" in result["failing"], result
    [watch] = seen
    watch.expired(0)
    assert watch._running == {} and watch.finished == 3


def test_a_python_that_cannot_load_the_plugin_runs_the_tests_without_it(tmp_path):
    command = project(tmp_path, "-q").replace(" -m ", " -I -m ")
    result = git_flow._run_tests_in(tmp_path, command, "")
    assert result["failing"] == ["test_some.py::test_bad"], result
