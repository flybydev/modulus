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

The machine's cores are shared out to test runs the same way (`share`), one lease per core. A run of the whole suite
takes FULL_TEST_RUN and every core, whoever has them; runs of some tests take cores that are free, and only a few of
them while a full run goes or waits. A wait for cores ends after SHARE_WAIT seconds: a run that got none goes on with
one process, so it can't starve, and nothing can wait for ever for its own caller.
"""
from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar, Token

from modulus.core.process import ancestors, is_pid_alive
from modulus.core.resources.human import clocks_paused
from modulus.core.state import leases
from modulus.core.state.store import LocalStateStore, StateStore

# The lock of a whole test suite's run
FULL_TEST_RUN = "full-test-run"

# Seconds a holder may go without renewing before another session takes over, and between a waiter's tries
TTL = 60.0
POLL = 0.5

# Seconds a run of some tests waits for free cores before it goes on with one process
SHARE_WAIT = 30.0
# How many of the machine's cores runs of some tests have between them beside a full run (at least one)
BESIDE_FULL = 0.3

# Cores the `with` block around the running code has for tests: a test run inside it uses those, and takes no others
_sharing: ContextVar[int] = ContextVar("modulus_test_cores", default=0)


def cores() -> int:
    """How many cores this process may use."""
    allowed = getattr(os, "sched_getaffinity", None)     # not on macOS
    return (len(allowed(0)) if allowed is not None else os.cpu_count()) or 1


def machine_store() -> StateStore:
    """Where this machine's sessions keep what they share: the home project's state folder, whatever project they run."""
    from modulus.core.project import home

    return LocalStateStore(home() / ".modulus")


def _new_owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"


def _process_gone(owner: str) -> bool:
    host, _, pid = owner.rpartition(":")[0].rpartition(":")
    return host == socket.gethostname() and pid.isdigit() and not is_pid_alive(int(pid))


def _pid(owner: str | None) -> int | None:
    pid = (owner or "").rpartition(":")[0].rpartition(":")[2]
    return int(pid) if pid.isdigit() else None


def held_above(*names: str) -> bool:
    """
    Whether a process this one runs under holds one of these locks: the code agent takes it and then starts pytest,
    which would wait for ever for its own caller. Asked of the process tree, not an environment variable, so it's also
    right under a caller that says nothing about the lock it took.
    """
    store = machine_store()
    pids = {_pid(leases.holder(store, name, now=lambda: 0.0)) for name in names}     # expiry says nothing, see _Stale
    pids -= {None, os.getpid()}
    return bool(pids) and not pids.isdisjoint(ancestors())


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
    """
    What this process holds (a lock, or a share of the cores), until the end of the `with` block or of the process it was
    handed to. `cores` is how many a test run may use with it, 0 for a lock that isn't about them.
    """

    def __init__(self, *held: leases.Lease, name: str = "", cores: int = 0):
        self.name, self.cores = name, cores
        self._leases = list(held)
        self._done = threading.Event()
        self._releasing = threading.Lock()
        self._handed_over = False
        self._outer: Token[int] | None = None
        self._renewer = threading.Thread(target=self._renew, daemon=True) if held else None
        if self._renewer is not None:
            self._renewer.start()

    def _renew(self) -> None:
        lost: set[str] = set()
        while not self._done.wait(TTL / 4):
            for lease in self._leases:
                try:
                    if lease.name not in lost and not lease.renew():
                        lost.add(lease.name)
                except OSError:
                    continue    # a full or slow disk: try again before the time is up

    def release(self) -> None:
        with self._releasing:
            if self._done.is_set():
                return
            self._done.set()
            if self._renewer is not None:
                self._renewer.join(5)
            _give_back(self._leases)

    def keep_until_exit(self, process: subprocess.Popen) -> None:
        """Hold the lock until `process` exits, past the end of the `with` block (a command left in the background)."""
        self._handed_over = True

        def wait() -> None:
            process.wait()
            self.release()

        threading.Thread(target=wait, daemon=True).start()

    def __enter__(self) -> MachineLock:
        if self.cores:
            self._outer = _sharing.set(self.cores)
        return self

    def __exit__(self, *exc: object) -> None:
        if self._outer is not None:
            _sharing.reset(self._outer)
            self._outer = None
        if not self._handed_over:
            self.release()


def _give_back(held: list[leases.Lease]) -> None:
    for lease in held:
        try:
            lease.release()
        except OSError:
            pass    # no longer renewed, so it runs out


def _next_in_line(name: str) -> str:
    """The lease of a session that waits for the lock `name`: any one of them, so that others see it's wanted."""
    return f"{name}-next"


def _stand_in_line(store: StateStore, name: str, owner: str) -> MachineLock | None:
    try:
        lease = _take_free(store, _next_in_line(name), owner)
    except OSError:
        return None     # only a sign for others: the wait goes on without it
    return MachineLock(lease) if lease is not None else None


def _take_free(store: StateStore, name: str, owner: str) -> leases.Lease | None:
    """
    Take a lease that's free, whose process is gone or whose time ran out. Unlike a lock's (see _Stale), a live holder's
    can be taken after the machine slept: these leases only count, and that costs a busy minute rather than two at once.
    """
    return leases.acquire(store, name, owner, TTL) or leases.acquire(
        store, name, owner, TTL, stale=lambda holder, _: _process_gone(holder))


def hold(name: str, on_wait: Callable[[], None] | None = None, stopped: Callable[[], bool] | None = None) -> MachineLock:
    """
    Take the lock `name`, waiting for as long as another session holds it. `on_wait` is called once if there's a
    wait, and `stopped()` turning true ends it with Stopped.
    """
    from modulus.core.resources.agent.stopping import Stopped

    store, owner, stale = machine_store(), _new_owner(), _Stale(TTL)

    def take() -> leases.Lease | None:
        return leases.acquire(store, name, owner, TTL, stale=stale)

    lease = take()
    if lease is None:
        place: MachineLock | None = None
        try:
            with clocks_paused():
                if on_wait is not None:
                    on_wait()
                while lease is None:
                    if stopped is not None and stopped():
                        raise Stopped()
                    place = place or _stand_in_line(store, name, owner)
                    time.sleep(POLL)
                    lease = take()
        finally:
            # After the lock is taken, so that there's no moment in which it looks unwanted
            if place is not None:
                place.release()
    return MachineLock(lease, name=name, cores=cores() if name == FULL_TEST_RUN else 0)


def _core(number: int) -> str:
    return f"test-core-{number}"


def _full_run_wanted(store: StateStore) -> bool:
    """Whether a run of a whole suite goes on this machine, or waits to."""
    owners = [leases.holder(store, name) for name in (FULL_TEST_RUN, _next_in_line(FULL_TEST_RUN))]
    return any(owner and not _process_gone(owner) for owner in owners)


def _take_cores(store: StateStore, owner: str, wanted: int, least: int, beside_full: bool) -> list[leases.Lease]:
    """
    Take up to `wanted` cores that are free, or none when that's fewer than `least` (or than the machine has): beside a
    full run too, where a run that needs more than its part gets none.
    """
    for_these = cores()
    most = min(wanted, for_these)
    if beside_full:
        for_these = max(1, int(for_these * BESIDE_FULL))
        most = min(wanted, (for_these + 1) // 2)       # something is left for a second run
    held: list[leases.Lease] = []
    try:
        for number in range(for_these):
            if len(held) == most:
                break
            lease = _take_free(store, _core(number), owner)
            if lease is not None:
                held.append(lease)
    except OSError:
        _give_back(held)
        raise
    if len(held) < min(least, cores()):
        _give_back(held)
        return []
    return held


def share(wanted: int, least: int = 1, on_wait: Callable[[bool], None] | None = None,
          stopped: Callable[[], bool] | None = None) -> MachineLock:
    """
    Cores for a run of some tests: up to `wanted` of those that are free, and `cores` of the result says how many
    processes it may use. When fewer than `least` are free (for a run whose number of processes can't be changed) it
    waits, SHARE_WAIT seconds at most, then goes on with what there is, or as one process with none. `on_wait` is
    called once if there's a wait, with whether it's a full run that has the cores, and `stopped()` turning true ends
    it with Stopped. Inside another test run's share, here or in a process above, it's part of that one and never
    waits. When the shared state can't be read or written there's nothing to share by, and it gets what it wants.
    """
    from modulus.core.resources.agent.stopping import Stopped

    wanted = max(1, wanted)
    around = _sharing.get()
    if around:
        return MachineLock(cores=min(wanted, around))
    try:
        store, owner = machine_store(), _new_owner()
        if held_above(FULL_TEST_RUN, *(_core(number) for number in range(cores()))):
            return MachineLock(cores=1)
        beside_full = _full_run_wanted(store)
        held = _take_cores(store, owner, wanted, least, beside_full)
        if not held:
            with clocks_paused():
                if on_wait is not None:
                    on_wait(beside_full)
                until = time.monotonic() + SHARE_WAIT
                while not held and time.monotonic() < until:
                    if stopped is not None and stopped():
                        raise Stopped()
                    time.sleep(POLL)
                    held = _take_cores(store, owner, wanted, least, _full_run_wanted(store))
                held = held or _take_cores(store, owner, wanted, 1, _full_run_wanted(store))
    except OSError:
        return MachineLock(cores=min(wanted, cores()))
    return MachineLock(*held, cores=len(held) or 1)
