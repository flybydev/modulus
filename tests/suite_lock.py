# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A run of the whole suite takes its turn on this machine, whoever starts it: pytest from a shell and scripts/check.sh
share the lock the code agent's own full runs take (modulus/core/state/machine_lock.py). Two at once make both slow, and
tests that depend on timing fail. A run of some of the tests doesn't take it or wait for it; the code
agent's take fewer cores while a whole run goes or waits (machine_lock.share).
"""

import pytest

from modulus.core.state import machine_lock

WAITING = "waiting for another session's full test run"

_turn = pytest.StashKey[machine_lock.MachineLock]()


def runs_everything(config) -> bool:
    """Whether this pytest runs the whole suite: no path, -k or -m picks tests, and it does run them."""
    option = config.option
    picks = ("keyword", "lf", "stepwise", "collectonly", "setupplan", "showfixtures", "show_fixtures_per_test",
             "looponfail")
    if any(getattr(option, name, None) for name in picks):
        return False
    if option.markexpr and not option.markexpr.startswith("not "):      # -m "not slow" is still most of it
        return False
    whole = {config.rootpath, config.rootpath / "tests"}
    return any((config.invocation_params.dir / arg).resolve() in whole for arg in config.args)


@pytest.hookimpl(tryfirst=True)     # before pytest-xdist starts its workers
def pytest_sessionstart(session):
    config = session.config
    # An xdist worker runs under the pytest that has the turn
    if hasattr(config, "workerinput") or not runs_everything(config):
        return

    reporter = config.pluginmanager.get_plugin("terminalreporter")

    def say(line: str) -> None:
        if reporter is not None:
            reporter.ensure_newline()
            reporter.write_line(line, flush=True)

    try:
        if machine_lock.held_above(machine_lock.FULL_TEST_RUN):     # the code agent took it for this run
            return
        config.stash[_turn] = machine_lock.hold(machine_lock.FULL_TEST_RUN, on_wait=lambda: say(WAITING))
    except OSError as e:
        say(f"not taking turns with other full test runs: {e}")     # a sandbox, or a home folder that's read-only


@pytest.hookimpl(trylast=True)      # after pytest-xdist has stopped its workers
def pytest_sessionfinish(session):
    turn = session.config.stash.get(_turn, None)
    if turn is not None:
        turn.release()
