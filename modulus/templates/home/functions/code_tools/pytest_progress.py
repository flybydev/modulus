# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A pytest plugin that writes down which test starts and ends, for the code agent's full runs (suite_watch.py), which
copies it into a folder of its own and names it in PYTEST_PLUGINS. pytest's output stays as it is, and with pytest-xdist
the main process hears of every worker's tests. It runs in the project's Python, so it needs nothing but the standard
library and says nothing when something is wrong.

Each line of the file is a JSON list: ["session", the project's own limit for a test in seconds, or null],
["start", test], ["called", test] (its setup is done, its own code runs), ["after", test] (that has ended, its teardown
runs), ["failed", test], ["end", test].
"""
import json
import os
import sys

FILE = "MODULUS_TEST_PROGRESS"

_path = os.environ.pop(FILE, None)
# As they are now: a test may have replaced them when a hook runs
_open, _write, _close, _dumps = os.open, os.write, os.close, json.dumps


def _leave():
    """Take the plugin out of the environment: pytest runs that the tests start themselves aren't the one watched."""
    here = os.path.dirname(os.path.abspath(__file__))
    for name, separator, own in (("PYTEST_PLUGINS", ",", __name__), ("PYTHONPATH", os.pathsep, here)):
        left = [part for part in os.environ.get(name, "").split(separator) if part != own]
        if any(left):
            os.environ[name] = separator.join(left)
        else:
            os.environ.pop(name, None)
    sys.path[:] = [folder for folder in sys.path if folder != here]


if _path:
    _leave()


def _say(*event):
    if not _path:
        return
    try:
        file = _open(_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            _write(file, (_dumps(event) + "\n").encode())
        finally:
            _close(file)
    except Exception:
        pass


def _seconds(value):
    try:
        return float(value) or None
    except (TypeError, ValueError):
        return None


def _ini(config, name):
    try:
        return config.getini(name)
    except (KeyError, ValueError):
        return None


def pytest_configure(config):
    # pytest-timeout's limit, from where it reads it
    limits = (config.getoption("timeout", None), os.environ.get("PYTEST_TIMEOUT"), _ini(config, "timeout"))
    _say("session", next((s for s in map(_seconds, limits) if s), None))


def pytest_runtest_logstart(nodeid):
    _say("start", nodeid)


def pytest_runtest_logreport(report):
    if report.failed:
        _say("failed", report.nodeid)
    if report.when == "setup":
        _say("called" if report.passed else "after", report.nodeid)
    elif report.when == "call":
        _say("after", report.nodeid)
    elif report.when != "teardown":
        _say("end", report.nodeid)      # pytest-xdist's report of a worker that crashed: there's no other end


def pytest_runtest_logfinish(nodeid):
    _say("end", nodeid)
