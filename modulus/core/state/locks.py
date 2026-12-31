# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Named locks for flow steps, backed by leases and FIFO queues in the deployment's StateStore.

A step with `lock = "<name>"` holds the lease `lock-<name>` while it runs (including retries),
renews it on a background daemon thread, and releases it on exit. A run that arrives while the lock
is held (or while earlier runs are already queued) joins `lock-queues/<name>.json` and raises
`Waiting(kind="lock", lock=name)` so its thread can exit without blocking.
"""
import contextvars
import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from modulus.core.resources.human import Waiting
from modulus.core.state import leases
from modulus.core.state.leases import Lease
from modulus.core.state.store import Conflict, StateStore

QUEUE_PREFIX = "lock-queues/"

_on_release: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "modulus_lock_on_release", default=None,
)
_preacquired: contextvars.ContextVar[dict[str, Lease] | None] = contextvars.ContextVar(
    "modulus_lock_preacquired", default=None,
)


def lease_name(name: str) -> str:
    return f"lock-{name}"


def queue_key(name: str) -> str:
    return f"{QUEUE_PREFIX}{name}.json"


def _parse_queue(data: bytes) -> list[str]:
    try:
        items = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return []
    return [str(x) for x in items] if isinstance(items, list) else []


def peek_queue(store: StateStore, name: str) -> list[str]:
    entry = store.get(queue_key(name))
    return _parse_queue(entry.data) if entry is not None else []


def list_queues(store: StateStore) -> list[str]:
    names: list[str] = []
    for key in store.list(QUEUE_PREFIX):
        if key.startswith(QUEUE_PREFIX) and key.endswith(".json"):
            names.append(key[len(QUEUE_PREFIX):-len(".json")])
    return sorted(names)


def enqueue(store: StateStore, name: str, run_id: str) -> list[str]:
    """Append `run_id` to the FIFO queue for `name` if not already present."""
    key = queue_key(name)
    while True:
        entry = store.get(key)
        items = _parse_queue(entry.data) if entry is not None else []
        if run_id in items:
            return items
        updated = [*items, run_id]
        payload = json.dumps(updated).encode("utf-8")
        try:
            store.put(key, payload, if_generation=None if entry is None else entry.generation)
            return updated
        except Conflict:
            continue


def dequeue(store: StateStore, name: str, run_id: str) -> list[str]:
    """Remove `run_id` from the FIFO queue for `name` (deleting the key when empty)."""
    key = queue_key(name)
    while True:
        entry = store.get(key)
        if entry is None:
            return []
        items = _parse_queue(entry.data)
        if run_id not in items:
            return items
        updated = [x for x in items if x != run_id]
        try:
            if not updated:
                store.delete(key, if_generation=entry.generation)
            else:
                store.put(key, json.dumps(updated).encode("utf-8"), if_generation=entry.generation)
            return updated
        except Conflict:
            continue


@contextmanager
def lock_context(
    on_release: Callable[[str], None] | None = None,
    preacquired: dict[str, Lease] | None = None,
) -> Iterator[None]:
    """Install the release callback and any pre-acquired leases for the current run."""
    t_rel = _on_release.set(on_release)
    t_pre = _preacquired.set(preacquired)
    try:
        yield
    finally:
        _on_release.reset(t_rel)
        _preacquired.reset(t_pre)


@contextmanager
def step_lock(store: StateStore, name: str, run_id: str, ttl: float, step: str) -> Iterator[None]:
    """
    Acquire the named lock `name` for `run_id`, renew it while the block runs, release it on exit,
    and wake the next waiter. Raises `Waiting(kind="lock", lock=name)` if the lock is busy.
    """
    lease: Lease | None = None
    pre = _preacquired.get()
    if pre is not None and name in pre:
        candidate = pre.pop(name)
        if candidate.renew(ttl=ttl):
            lease = candidate

    if lease is None:
        queue = peek_queue(store, name)
        if queue and queue[0] != run_id:
            enqueue(store, name, run_id)
            raise Waiting("", "", step=step, kind="lock", lock=name)
        lease = leases.acquire(store, lease_name(name), run_id, ttl=ttl)
        if lease is None:
            updated = enqueue(store, name, run_id)
            # Double-check in case the holder released between acquire() and enqueue()
            if updated[:1] == [run_id]:
                lease = leases.acquire(store, lease_name(name), run_id, ttl=ttl)
            if lease is None:
                raise Waiting("", "", step=step, kind="lock", lock=name)

    dequeue(store, name, run_id)
    stop_renew = threading.Event()
    interval = max(0.1, min(ttl / 3.0, 60.0))

    def _renew() -> None:
        while not stop_renew.wait(interval):
            if not lease.renew(ttl=ttl):
                break

    renewer = threading.Thread(target=_renew, daemon=True)
    renewer.start()
    try:
        yield
    finally:
        stop_renew.set()
        renewer.join(timeout=1.0)
        lease.release()
        callback = _on_release.get()
        if callback is not None:
            callback(name)
