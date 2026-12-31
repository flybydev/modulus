# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
When to end a pytest run that has to finish (a whole suite, a rerun that decides a merge): not after a set time in all,
but once no test finishes any more. What its tests do comes from a plugin loaded into the run (pytest_progress.py), not
from its output, which depends on the project's options and on pytest-xdist, and which people and agents read.
"""
from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path

from code_tools.checks import pytest_progress

# Seconds without a test finishing, or getting from its fixtures to its own code, before a run is ended. Longer than the
# limits projects set for one test, so that the project's own message about a hung test comes first
NO_PROGRESS = 720
# The same while a test is in its fixtures, or none runs (collecting, starting pytest-xdist's workers, the end of the
# run): one slow step can stand for the whole suite there
BETWEEN_TESTS = 900
# Seconds a run gets at most, however well it goes
LONGEST = 3600
# How much longer than the project's own limit for a test (pytest-timeout's) a run waits for one
AFTER_OWN_LIMIT = 60

PLUGIN = "modulus_test_progress"
NAMED = 5


def _time(seconds: float) -> str:
    return f"{seconds / 60:.0f} minutes" if seconds >= 120 else f"{seconds:.0f} seconds"


class SuiteWatch:
    """
    Follows one pytest run through a file in `folder`, which is the run's own. Until pytest is heard from (it runs in a
    container, say), the run has `unheard` seconds, as any other command. `on_heard` is called once when it is.
    """

    def __init__(self, folder: Path, unheard: float, no_progress: float = NO_PROGRESS,
                 on_heard: Callable[[], object] | None = None):
        self._folder, self._unheard, self._on_heard = folder, unheard, on_heard
        self._no_progress = no_progress
        self._file = folder / "progress"
        self._read = 0
        # Each running test: when it was first seen, and whether its own code runs (rather than its fixtures')
        self._running: dict[str, tuple[float, bool]] = {}
        self._last = 0.0
        self.heard = False
        self.finished = 0
        self.failed: list[str] = []
        self.why = ""
        shutil.copyfile(pytest_progress.__file__, folder / f"{PLUGIN}.py")

    def env(self, python_path: list[str]) -> dict[str, str]:
        """The environment for the run, with `python_path` as its PYTHONPATH."""
        plugins = [name for name in (os.environ.get("PYTEST_PLUGINS"), PLUGIN) if name]
        return {"PYTHONPATH": os.pathsep.join([*python_path, str(self._folder)]), "PYTEST_PLUGINS": ",".join(plugins),
                pytest_progress.FILE: str(self._file)}

    def expired(self, elapsed: float) -> bool:
        """Whether to end the run now, `elapsed` seconds after it began; `why` then says the reason."""
        self._catch_up(elapsed)
        if not self.heard:
            if elapsed > self._unheard:
                self.why = f"the tests didn't finish in {self._unheard:g}s"
            return bool(self.why)
        in_tests = bool(self._running) and all(own for _, own in self._running.values())
        allowed = self._no_progress if in_tests else max(self._no_progress, BETWEEN_TESTS)
        done = f"{self.finished} test{'' if self.finished == 1 else 's'} had finished"
        if elapsed > LONGEST:
            self.why = f"couldn't finish: still going after {_time(elapsed)}, the longest a run may take; {done}"
        elif elapsed - self._last > allowed:
            self.why = f"couldn't finish: no test finished for {_time(elapsed - self._last)}; {done}"
        else:
            return False
        self.why += f"; {self._still_running(elapsed)}"
        return True

    def _still_running(self, elapsed: float) -> str:
        if not self._running:
            return "no test was running (pytest was collecting tests, starting its workers, or ending the run)"
        # The one that has run longest is the likeliest to hang
        oldest = sorted(self._running.items(), key=lambda test: test[1][0])
        names = [f"{name} (for {_time(elapsed - since)}{'' if own else ', in its fixtures'})"
                 for name, (since, own) in oldest[:NAMED]]
        more = f" and {len(oldest) - NAMED} more" if len(oldest) > NAMED else ""
        return f"still running: {', '.join(names)}{more}"

    def _catch_up(self, elapsed: float) -> None:
        try:
            with self._file.open("rb") as file:
                file.seek(self._read)
                new = file.read()
        except OSError:
            return
        # A line may be half written
        new = new[:new.rfind(b"\n") + 1]
        self._read += len(new)
        for line in new.splitlines():
            self._take(json.loads(line), elapsed)
        if new:
            self._last = elapsed
            if not self.heard:
                self.heard = True
                if self._on_heard is not None:
                    self._on_heard()

    def _take(self, event: list, elapsed: float) -> None:
        what, about = event
        if what == "session":
            self._running.clear()
            if about:
                self._no_progress = max(self._no_progress, about + AFTER_OWN_LIMIT)
        elif what == "start":
            self._running[about] = (elapsed, False)
        elif what in ("called", "after") and about in self._running:
            self._running[about] = (self._running[about][0], what == "called")
        elif what == "failed" and about not in self.failed:
            self.failed.append(about)
        elif what == "end":
            self._running.pop(about, None)
            self.finished += 1
