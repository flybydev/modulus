# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Polled triggers: a trigger whose node.py defines poll(config, ctx) is asked at intervals what there is, and each
event it returns (modulus.core.nodes.PollEvent) starts one run.

The deployment's sweeper calls Poller.tick() about every 30 seconds. A look at one trigger runs on a thread of its own,
so a slow one holds up neither locks nor schedules, under a lease, so one process looks at a time.

What was seen is one entry in the state store per trigger (polls/<flow>/<node>.json), written with compare-and-swap. An
event's key is claimed there together with the id its run will have and the event itself, before the run starts. The
event is dropped from the claim once its run is saved, so a claim that still has it after RESTART_AFTER belongs to a
process that died in between: the run is started again under the same id, and the run store refuses an id it already has.

A claim is kept for as long as poll() returns its key, and KEEP_KEYS after it last did. Only a look that worked counts,
so a trigger that fails, or a Modulus that was off for months, forgets nothing it is about to see again.
"""
from __future__ import annotations

import json
import secrets
import sys
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from modulus.core.crash import scrub_secrets
from modulus.core.nodes import NodeType, PollEvent
from modulus.core.serving.schedule import parse_every
from modulus.core.state import leases
from modulus.core.state.store import Conflict

if TYPE_CHECKING:
    from modulus.core.models.deployment import NodeConfig
    from modulus.core.serving.deployment import Deployment

# How often a trigger is asked when it doesn't say
EVERY = "2m"
# The longest a hook can put off its next look: one that reads a reset time wrong shouldn't go quiet for good
LONGEST_WAIT = 86400.0
# A process that dies during a look holds up the others this long; the sweeper renews the lease while a look goes on
LEASE_TTL = 120.0
RESTART_AFTER = 600.0
KEEP_KEYS = 30 * 86400.0


def problems(config: dict[str, Any]) -> list[str]:
    """What's wrong with the settings every polled trigger takes (nodes.POLL_SETTINGS)."""
    found = []
    try:
        parse_every(config.get("every") or EVERY)
    except ValueError as e:
        found.append(f"has invalid 'every': {e}")
    if not isinstance(config.get("at_start") or False, bool):
        found.append("has invalid 'at_start': expected true or false")
    try:
        minutes = config.get("max_minutes")
        valid = minutes is None or (not isinstance(minutes, bool) and float(minutes) > 0)
    except (TypeError, ValueError):
        valid = False
    if not valid:
        found.append("has invalid 'max_minutes': expected the longest one run may take, in minutes, like 10")
    return found


class Poller:
    """Looks after a deployment's polled triggers."""

    def __init__(self, deployment: Deployment):
        self.deployment = deployment
        self._looks: dict[str, tuple[threading.Thread, leases.Lease]] = {}
        self._lease_lock = threading.Lock()
        # Triggers whose last look failed: said once, until one works again
        self._failing: set[str] = set()

    def tick(self, now: float | None = None) -> None:
        """Start a look at each trigger whose time has come, and stop the runs that are over their max_minutes."""
        now = time.time() if now is None else now
        for node in self.deployment.source_nodes():
            nt = self.deployment._node_type(node)
            if nt is None or not self.deployment._is_polled(node.name):
                continue
            try:
                config = self.deployment._node_config(node, nt)
                self._stop_overtime(node, config, now)
                self._look_if_due(node, nt, config, now)
            except Exception as e:
                self._failed(node, e)

    def join(self, timeout: float | None = None) -> None:
        """Wait for the looks under way."""
        for thread, _ in list(self._looks.values()):
            thread.join(timeout)

    def _stop_overtime(self, node: NodeConfig, config: dict[str, Any], now: float) -> None:
        limit = config.get("max_minutes")
        if limit is None:
            return
        for event in self.deployment.active_runs():
            if event.origin == node.name and event.began and now - event.began > float(limit) * 60 \
                    and not event.cancel.is_set():
                event.stop_reason = f"Stopped: it ran longer than max_minutes = {limit}"
                event.cancel.set()

    def _look_if_due(self, node: NodeConfig, nt: NodeType, config: dict[str, Any], now: float) -> None:
        thread, lease = self._looks.get(node.name, (None, None))
        if thread is not None and lease is not None and thread.is_alive():
            with self._lease_lock:
                lease.renew()
            return
        data, _ = self._read(node)
        if now < max(data.get("looked", 0) + parse_every(config.get("every") or EVERY), data.get("until", 0)):
            return
        lease = leases.acquire(self.deployment.state, f"poll@{self.deployment.name}@{node.name}",
                               secrets.token_hex(8), LEASE_TTL)
        if lease is None:
            return
        thread = threading.Thread(target=self._look, args=(node, nt, config, now, lease),
                                  name=f"modulus-poll-{node.name}", daemon=True)
        self._looks[node.name] = (thread, lease)
        thread.start()

    def _look(self, node: NodeConfig, nt: NodeType, config: dict[str, Any], now: float, lease: leases.Lease) -> None:
        until = now
        problem: Exception | None = None

        def next_poll(seconds: float) -> None:
            nonlocal until
            until = now + max(0.0, min(float(seconds), LONGEST_WAIT))

        try:
            ctx = self.deployment._source_context(node)
            ctx._next_poll = next_poll
            # Read anew each time, so it's a copy; the event of a run that's about to start stays out of it
            ctx._claims = lambda: {key: {k: v for k, v in claim.items() if k != "event"}
                                   for key, claim in self._read(node)[0].get("events", {}).items()}
            events: dict[str, dict[str, Any]] | None = None
            try:
                events = _by_key(nt.module().poll(config, ctx))
            except Exception as e:
                problem = e
            # Also after a failed look: the next one keeps its distance, and runs that a crash cut off still start
            to_start = self._update(node, lambda data: _settle(data, events, bool(config.get("at_start")), now, until))
            self._start(node, ctx, to_start)
        except Exception as e:
            problem = problem or e
        finally:
            with self._lease_lock:
                lease.release()
        if problem is not None:
            self._failed(node, problem)
        else:
            self._failing.discard(node.name)

    def _start(self, node: NodeConfig, ctx: Any, claims: dict[str, dict[str, Any]]) -> None:
        started: list[str] = []
        problem: Exception | None = None
        for key, claim in claims.items():
            event = claim["event"]
            try:
                ctx.start_run(event["message"], reply_to=event["reply_to"], max_cost=event["max_cost"],
                              run_id=claim["run"])
                started.append(key)
            except Exception as e:   # the claim stays, and is tried again after RESTART_AFTER
                problem = e

        def confirm(data: dict[str, Any]) -> None:
            for key in started:
                data["events"].get(key, {}).pop("event", None)

        if started:
            self._update(node, confirm)
        if problem is not None:
            raise problem

    def _key(self, node: NodeConfig) -> str:
        return f"polls/{self.deployment.name}/{node.name}.json"

    def _read(self, node: NodeConfig) -> tuple[dict[str, Any], str | None]:
        entry = self.deployment.state.get(self._key(node))
        if entry is None:
            return {}, None
        try:
            data = json.loads(entry.data)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            # Not taken as a first look: that would forget which events were started
            raise ValueError(f"its saved state ({self._key(node)}) can't be read; delete it to start afresh")
        return data, entry.generation

    def _update(self, node: NodeConfig, change: Callable[[dict[str, Any]], Any]) -> Any:
        """Change what's saved for a trigger, from its newest version, and return what `change` returned."""
        for _ in range(10):
            data, generation = self._read(node)
            result = change(data)
            try:
                self.deployment.state.put(self._key(node), json.dumps(data, ensure_ascii=False).encode(),
                                          if_generation=generation)
                return result
            except Conflict:
                continue
        raise Conflict(f"{self._key(node)} keeps changing")

    def _failed(self, node: NodeConfig, error: Exception) -> None:
        if node.name not in self._failing:
            self._failing.add(node.name)
            why = scrub_secrets(f"{type(error).__name__}: {error}")
            print(f"[modulus] warning: trigger '{node.name}' couldn't be polled, and is tried again (said once until it "
                  f"works): {why}", file=sys.stderr)


def _by_key(found: Any) -> dict[str, dict[str, Any]]:
    """What poll() returned, by key, as it's saved. Raises for anything that can't be."""
    events: dict[str, dict[str, Any]] = {}
    for event in found or []:
        if not isinstance(event, PollEvent) or not isinstance(event.key, str) or not event.key:
            raise TypeError(f"poll() returns PollEvents with a key, not {type(event).__name__} {str(event)[:80]!r}")
        if event.skip:
            events[event.key] = {"skipped": str(event.skip)}
            continue
        # With a reply_to a run has a turn of its own, rather than waiting for the trigger's other runs
        reply_to = event.reply_to if event.reply_to is not None else {"key": event.key}
        events[event.key] = {"message": str(event.message), "reply_to": reply_to, "max_cost": event.max_cost}
    json.dumps(events)
    return events


def _settle(data: dict[str, Any], events: dict[str, dict[str, Any]] | None, at_start: bool, now: float,
            until: float) -> dict[str, dict[str, Any]]:
    """Claim what's new in `data` after a look (`events` is None when it failed). Returns the claims to start now."""
    claims: dict[str, dict[str, Any]] = data.setdefault("events", {})
    to_start = {key: claim for key, claim in claims.items()
                if "event" in claim and now - claim["claimed"] >= RESTART_AFTER}
    if events is not None:
        # Like a schedule's, the first look only remembers what is there, unless the trigger says at_start
        starts = at_start or "first" in data
        data.setdefault("first", now)
        for key, event in events.items():
            if key not in claims and "skipped" in event:
                claims[key] = dict(event)
            elif key not in claims:
                claims[key] = {"run": secrets.token_hex(6), "claimed": now, "event": event} if starts else {}
                if starts:
                    to_start[key] = claims[key]
            claims[key]["seen"] = now
        data["events"] = {key: claim for key, claim in claims.items()
                          if "event" in claim or now - claim["seen"] < KEEP_KEYS}
    data.update(looked=now, until=until)
    return to_start
