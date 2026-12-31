# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Leases: "this instance is working on X", with an expiry, kept in a StateStore under leases/<name>.json.

A holder that crashes stops renewing, so its lease runs out and someone else can take it. Every change
is a compare-and-swap, so two instances racing for a lease have exactly one winner.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable

from modulus.core.state.store import Conflict, StateStore, check_key


def _key(name: str) -> str:
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ValueError(f"Invalid lease name {name!r}: it can't be empty or contain '/' or '..'")
    return check_key(f"leases/{name}.json")


def _read(store: StateStore, key: str) -> tuple[dict | None, str | None]:
    entry = store.get(key)
    if entry is None:
        return None, None
    try:
        data = json.loads(entry.data)
    except ValueError:
        data = None
    return (data if isinstance(data, dict) else {}), entry.generation


class Lease:
    def __init__(self, store: StateStore, name: str, owner: str, expires: float, ttl: float,
                 generation: str, now: Callable[[], float] = time.time):
        self.store, self.name, self.owner, self.expires, self.ttl = store, name, owner, expires, ttl
        self._generation = generation
        self._now = now

    def renew(self, ttl: float | None = None) -> bool:
        """Extend the lease. False when it was lost: someone else holds it now, or it was deleted."""
        ttl = self.ttl if ttl is None else ttl
        expires = self._now() + ttl
        try:
            self._generation = self.store.put(
                _key(self.name), _payload(self.owner, expires), if_generation=self._generation)
        except Conflict:
            return False
        self.expires, self.ttl = expires, ttl
        return True

    def release(self) -> None:
        """Give the lease up, unless someone else holds it by now."""
        try:
            self.store.delete(_key(self.name), if_generation=self._generation)
        except Conflict:
            pass


def _payload(owner: str, expires: float) -> bytes:
    return json.dumps({"owner": owner, "expires": expires}).encode()


def acquire(store: StateStore, name: str, owner: str, ttl: float, now: Callable[[], float] = time.time,
            stale: Callable[[str, str], bool] | None = None) -> Lease | None:
    """
    Take the lease if it's free or expired; None when someone else holds a live one. With `stale`, a held lease is
    taken over when `stale(owner, generation)` says so, whatever its expiry time (the generation changes each time
    the holder renews).
    """
    key = _key(name)
    data, generation = _read(store, key)
    if data is not None and generation is not None:
        over = data.get("expires", 0) <= now() if stale is None else stale(str(data.get("owner") or ""), generation)
        if not over:
            return None
    expires = now() + ttl
    try:
        new = store.put(key, _payload(owner, expires), if_generation=generation)
    except Conflict:
        return None
    return Lease(store, name, owner, expires, ttl, new, now)


def holder(store: StateStore, name: str, now: Callable[[], float] = time.time) -> str | None:
    """The owner of the live lease, if there is one."""
    data, _ = _read(store, _key(name))
    if data is None or data.get("expires", 0) <= now():
        return None
    return data.get("owner")
