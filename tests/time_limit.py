# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A time limit for each test, so a hung test ends with its name and every thread's stack instead of hanging the run.

The process is ended rather than the test interrupted: an exception raised in a hung test can hang again in its
cleanup (joining the thread it waits for). Under pytest-xdist only that worker ends: xdist reports the test as failed
and starts another worker for the rest. Without xdist the run ends there.
"""

import faulthandler
import os
import threading

import pytest

# Seconds for a test with its fixtures. The slowest takes about 50 on a busy machine; @pytest.mark.time_limit(seconds)
# gives one test another limit.
TIME_LIMIT = 300
# How much later faulthandler's own timer, which needs no Python code to run, ends a test that never releases the GIL
GRACE = 5

_stderr = pytest.StashKey[int]()


def pytest_configure(config):
    # Copied while pytest isn't capturing: during a test, fd 2 is a file nobody reads if the test never ends
    config.stash[_stderr] = os.dup(2)


def pytest_unconfigure(config):
    if (fd := config.stash.get(_stderr, None)) is not None:
        del config.stash[_stderr]
        os.close(fd)


def _end(nodeid: str, limit: float, fd: int) -> None:
    os.write(fd, f"\n\n{nodeid} was still running after {limit:g} seconds. Every thread's stack:\n\n".encode())
    faulthandler.dump_traceback(file=fd, all_threads=True)
    os._exit(1)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item):
    marker = item.get_closest_marker("time_limit")
    limit = marker.args[0] if marker else TIME_LIMIT
    fd = item.config.stash[_stderr]
    timer = threading.Timer(limit, _end, (item.nodeid, limit, fd))
    timer.name, timer.daemon = "test-time-limit", True
    faulthandler.dump_traceback_later(limit + GRACE, exit=True, file=fd)
    timer.start()
    try:
        return (yield)
    finally:
        timer.cancel()
        faulthandler.cancel_dump_traceback_later()
