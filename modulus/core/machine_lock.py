# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Locks shared by every Modulus session on this machine, for work that should run one at a time whatever project or
worktree it's for (a full test suite, which takes every core).

Each is a lease in the home project's state folder (~/.modulus/.modulus/leases/<name>.json, or under $MODULUS_HOME),
renewed on a thread while it's held. Waiting for one stops the time limits around the waiter (human.clocks_paused).
A holder whose process is gone loses it at once. One whose process is alive keeps it for as long as it renews:
renewals are timed on the waiter's own monotonic clock, not by the lease's expiry time, so a machine that slept
doesn't look like a dead holder when it wakes.
"""
from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Callable

from modulus.core import leases
from modulus.core.process import ancestors, is_pid_alive
from modulus.core.resources.human import clocks_paused
from modulus.core.state import LocalStateStore, StateStore

# The lock of a whole test suite's run
FULL_TEST_RUN = "full-test-run"

# Seconds a holder may go without renewing before another session takes over, and between a waiter's tries
TTL = 60.0
POLL = 0.5


def machine_store() -> StateStore:
    """Where this machine's sessions keep what they share: the home project's state folder, whatever project they run."""
    from modulus.core.project import home

    return LocalStateStore(home() / ".modulus")


def _new_owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"


def _process_gone(owner: str) -> bool:
    host, _, pid = owner.rpartition(":")[0].rpartition(":")
    return host == socket.gethostname() and pid.isdigit() and not is_pid_alive(int(pid))


def held_above(name: str) -> bool:
    """
    Whether a process this one runs under holds the lock `name`: the code agent takes it and then starts pytest, which
    would wait for ever for its own caller. Asked of the process tree, not an environment variable, so it's also right
    under a caller that says nothing about the lock it took.
    """
    owner = leases.holder(machine_store(), name, now=lambda: 0.0) or ""     # its expiry says nothing, see _Stale
    pid = owner.rpartition(":")[0].rpartition(":")[2]
    return pid.isdigit() and int(pid) in ancestors()


class _Stale:
    """Whether a held lease can be taken over: its process is gone, or it hasn't been renewed for `ttl` seconds."""

    def __init__(self, ttl: float):
        self._ttl = ttl
        self._seen: str | None = None
        self._since = 0.0

    def __call__(self, owner: str, generation: str) -> bool:
        if _process_gone(owner):
            return True
        now = time.monotonic()
        if generation != self._seen:
            self._seen, self._since = generation, now
        return now - self._since >= self._ttl


class MachineLock:
    """A lock this process holds, until the end of the `with` block or of the process it was handed to."""

    def __init__(self, lease: leases.Lease):
        self._lease = lease
        self._done = threading.Event()
        self._releasing = threading.Lock()
        self._handed_over = False
        self._renewer = threading.Thread(target=self._renew, daemon=True)
        self._renewer.start()

    def _renew(self) -> None:
        while not self._done.wait(self._lease.ttl / 4):
            try:
                if not self._lease.renew():
                    return
            except OSError:
                continue    # a full or slow disk: try again before the time is up

    def release(self) -> None:
        with self._releasing:
            if self._done.is_set():
                return
            self._done.set()
            self._renewer.join(5)
            try:
                self._lease.release()
            except OSError:
                pass    # no longer renewed, so it runs out

    def keep_until_exit(self, process: subprocess.Popen) -> None:
        """Hold the lock until `process` exits, past the end of the `with` block (a command left in the background)."""
        self._handed_over = True

        def wait() -> None:
            process.wait()
            self.release()

        threading.Thread(target=wait, daemon=True).start()

    def __enter__(self) -> MachineLock:
        return self

    def __exit__(self, *exc: object) -> None:
        if not self._handed_over:
            self.release()


def hold(name: str, on_wait: Callable[[], None] | None = None, stopped: Callable[[], bool] | None = None) -> MachineLock:
    """
    Take the lock `name`, waiting for as long as another session holds it. `on_wait` is called once if there's a
    wait, and `stopped()` turning true ends it with Stopped.
    """
    from modulus.core.resources.agent import Stopped

    store, owner, stale = machine_store(), _new_owner(), _Stale(TTL)

    def take() -> leases.Lease | None:
        return leases.acquire(store, name, owner, TTL, stale=stale)

    lease = take()
    if lease is None:
        with clocks_paused():
            if on_wait is not None:
                on_wait()
            while lease is None:
                if stopped is not None and stopped():
                    raise Stopped()
                time.sleep(POLL)
                lease = take()
    return MachineLock(lease)
