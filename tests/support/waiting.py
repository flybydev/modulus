# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Waiting in a test, with a deadline, for what a thread, a server or an app does.

In an async test, `await wait_for(...)` or `await soon(...)`, which let the app run meanwhile and say whether it happened.
Elsewhere, `wait_until(...)`, which fails the test at its deadline, or `happened(...)`, which says whether it happened.
"""
import asyncio
import time


def wait_for(pred, tries=100):
    async def _w():
        for _ in range(tries):
            if pred():
                return True
            await asyncio.sleep(0.05)
        return False
    return _w()


def soon(check):
    return wait_for(check, tries=200)


def wait_until(check, what="it to happen", timeout=60.0):
    """What `check` returns, once that's true."""
    deadline = time.monotonic() + timeout
    while not (found := check()):
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)
    return found


def happened(check, timeout=10.0) -> bool:
    deadline = time.monotonic() + timeout
    while not check() and time.monotonic() < deadline:
        time.sleep(0.02)
    return bool(check())
