# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What a deployment looks after by itself every few seconds, on a thread of its own: runs that wait for a lock or for the
month's budget carry on once they can, and triggers that fire on their own (schedules, polls) start theirs.

Several processes may serve the same flow. Leases and compare-and-swap writes in the state store decide which of them
resumes a run or fires a schedule.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from typing import TYPE_CHECKING

from modulus.core import budget
from modulus.core.state import leases, locks
from modulus.core.state.store import Conflict

if TYPE_CHECKING:
    from modulus.core.serving.deployment import Deployment

# Schedules are kept to the minute, so while there are any the sweeper looks at least this often, in seconds
SCHEDULE_INTERVAL = 30.0


class Sweeper:
    def __init__(self, deployment: Deployment):
        self.deployment = deployment
        self.every = float(deployment.config.params.get("sweep_every", 30))
        self._lock = threading.Lock()
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None

    @property
    def interval(self) -> float:
        """Seconds between two looks."""
        every = min(self.every, SCHEDULE_INTERVAL) if self.deployment.scheduled_nodes() else self.every
        return max(0.05, every)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Look once now, then every `interval` seconds on a daemon thread."""
        with self._lock:
            if self.running:
                return
            stop = self._stop = threading.Event()
            self._look("initial sweep")

            def loop() -> None:
                interval = self.interval
                while not stop.wait(interval):
                    self._look("sweep")

            self._thread = threading.Thread(target=loop, name=f"modulus-sweep-{self.deployment.name}", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            stop, thread = self._stop, self._thread
            self._stop = self._thread = None
        if stop is not None:
            stop.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def _look(self, what: str) -> None:
        try:
            self.sweep()
            self.fire_schedules()
            self.deployment.poller.tick()
        except Exception as e:
            print(f"[modulus] warning: {what} failed: {e}", file=sys.stderr)

    def lock_released(self, _name: str) -> None:
        """A step let go of its lock: whoever waits for it needn't wait for the next look."""
        try:
            self.sweep()
        except Exception as e:
            print(f"[modulus] warning: sweep after lock release failed: {e}", file=sys.stderr)

    def sweep(self) -> list[str]:
        """Carry on with the runs whose lock or budget is free now, and return their ids."""
        given = [self._give_lock(name) for name in locks.list_queues(self.deployment.state)]
        return [run_id for run_id in given if run_id is not None] + self._resume_budget_waits()

    def _give_lock(self, name: str) -> str | None:
        """
        Give a lock that is free (or whose holder's lease expired) to the first run in its queue that still waits for
        it, and carry on with that run. Returns its id.
        """
        state, runs = self.deployment.state, self.deployment.run_store
        while queue := locks.peek_queue(state, name):
            run_id = queue[0]
            record = runs.get(run_id)
            if record is not None and record.status == "running":
                return None     # its step is about to take the lock
            wait = record.data.get("wait") if record is not None and record.status == "waiting" else None
            if not isinstance(wait, dict) or (wait.get("kind"), wait.get("lock")) != ("lock", name):
                locks.dequeue(state, name, run_id)
                continue
            lease = leases.acquire(state, locks.lease_name(name), run_id, ttl=30.0)
            if lease is None:
                return None
            claimed = runs.claim_lock_wait(run_id, name)
            if claimed is None:
                lease.release()
            locks.dequeue(state, name, run_id)
            if claimed is not None:
                return self.deployment.carry_on(claimed, {name: lease})
        return None

    def _resume_budget_waits(self) -> list[str]:
        settings = budget.load_budget_config(self.deployment.root)
        if settings is not None and budget.get_spend(self.deployment.state) >= settings.monthly:
            return []
        resumed, runs = [], self.deployment.run_store
        for record in runs.list():
            if record.status == "waiting" and (claimed := runs.claim_budget_wait(record.id)) is not None:
                resumed.append(self.deployment.carry_on(claimed))
        return resumed

    def fire_schedules(self, now: float | None = None) -> list[str]:
        """
        Start a run for every schedule that's due (see modulus.core.serving.schedule), returning the run ids. When each
        last fired is kept in the state store, claimed with compare-and-swap, so a schedule fires once even
        when several processes serve the flow, and a restart doesn't fire it again early. The first look at a
        schedule only remembers the time, unless it says at_start.
        """
        deployment = self.deployment
        now = time.time() if now is None else now
        started: list[str] = []
        for node in deployment.scheduled_nodes():
            nt = deployment._node_type(node)
            assert nt is not None
            if not nt.has_callable("due"):
                continue
            config = deployment._node_config(node, nt)
            key = f"schedules/{deployment.name}/{node.name}.json"
            entry = deployment.state.get(key)
            try:
                last = json.loads(entry.data).get("last") if entry is not None else None
                fire = bool(config.get("at_start")) if last is None else bool(nt.module().due(config, last, now))
            except Exception as e:
                print(f"[modulus] warning: schedule {node.name}: {e}", file=sys.stderr)
                continue
            if last is not None and not fire:
                continue
            try:
                # Claimed from the state as it was read: whoever writes first fires it
                deployment.state.put(key, json.dumps({"last": now}).encode(),
                                     if_generation=entry.generation if entry is not None else None)
            except Conflict:
                continue
            if fire:
                started.append(deployment._source_context(node).start_run(
                    str(config.get("message", "")), session_id=config.get("session") or None))
        return started
