# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Runs that can be paused and resumed.

Every request a deployment handles is a run, with a file in .modulus/runs/<deployment>/<id>.json:
the message, and a checkpoint of each flow it goes through, written after every step (which steps are
waiting and with what, each step's latest answer, loop counts, the trace so far). A flow step's own
flow is checkpointed under it ("gps_integration/extract").

A run that's stopped (Ctrl+C, the chat page's Stop), or whose process ends (killed, crashed), keeps its
file: resuming it carries on from the step it was on, and flows that had finished give their saved
answer. The step that was running when it stopped runs again from its start.

A run that finishes keeps its file too, as history: its status becomes "done", and it keeps the answer,
the cost and the whole trace (each step's turns, tool calls, timings), without the checkpoints. The
newest `keep_runs` (under [deployment]) are kept, so `modulus runs` can show what happened and
`modulus replay` can run the same request again after a change.
"""
from __future__ import annotations

import builtins
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from modulus.core.approvals.scope import persons_words
from modulus.core.invariants import invariant
from modulus.core.process import is_pid_alive as _alive
from modulus.core.state.store import ANY, Conflict, LocalStateStore, StateStore

RUNS_DIR = Path(".modulus") / "runs"
# Statuses: "running" (in this or another process), "waiting" (asked a question via a sink),
# "paused" (stopped), "failed" (a step failed), "done"
RESUMABLE = ("paused", "failed", "interrupted")
ALLOWED_STATUS_TRANSITIONS: dict[str, set[str]] = {
    "running": {"paused", "failed", "done", "interrupted", "waiting"},
    "waiting": {"running", "paused", "failed"},
    "paused": {"running"},
    "interrupted": {"running"},
    "failed": {"running"},
    "done": set(),
}
# Unfinished runs kept per deployment, and for how long
KEEP_RUNS = 50
KEEP_DAYS = 14
# Finished runs kept per deployment, unless its keep_runs says otherwise
KEEP_FINISHED = 200
# The newest record format this version of Modulus understands
FORMAT = 1


class RunRecord:
    """One run's file."""

    def __init__(self, path: Path | str, data: dict[str, Any], store: StateStore | None = None):
        # Without a store, `path` is a file and its folder becomes a local store; else it names the record in the store
        if store is None:
            path = Path(path)
            store, path = LocalStateStore(path.parent), path.name
        self.store = store
        self.name = str(path)
        self.data = data
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        """The record's file, for a local store."""
        return Path(getattr(self.store, "root", ".")) / self.name

    @property
    def id(self) -> str:
        return self.data["id"]

    @property
    def format(self) -> int:
        fmt = self.data.get("format", 1)
        return fmt if isinstance(fmt, int) and not isinstance(fmt, bool) else 1

    @property
    def status(self) -> str:
        """The saved status, or "interrupted" for a run whose process is gone without saying so."""
        status = self.data.get("status", "running")
        if status == "running" and not _alive(int(self.data.get("pid", 0) or 0)):
            return "interrupted"
        return status

    def save(self, if_generation: Any = ANY) -> None:
        with self._lock:
            self.data["updated"] = time.time()
            self.data["format"] = self.format
            payload = json.dumps(self.data, ensure_ascii=False, default=str)
            self.store.put(self.name, payload.encode("utf-8"), if_generation=if_generation)

    def set(self, **values) -> None:
        with self._lock:
            if "status" in values:
                current = self.status
                new_status = values["status"]
                if new_status != current:
                    allowed = ALLOWED_STATUS_TRANSITIONS.get(current, set())
                    invariant(
                        new_status in allowed,
                        "RunRecord invalid status transition",
                        lambda current=current, new_status=new_status: f"run={self.id!r} {current!r} -> {new_status!r}",
                    )
            self.data.update(values)
        self.save()

    def get(self, section: str, key: str) -> dict[str, Any] | None:
        with self._lock:
            return self.data.setdefault(section, {}).get(key)

    def put(self, section: str, key: str, state: dict[str, Any]) -> None:
        """Store a checkpoint under the lock: parallel steps save while another thread writes the file."""
        with self._lock:
            self.data.setdefault(section, {})[key] = state
        self.save()

    def remove(self) -> None:
        if wt := self.data.get("worktree"):
            from modulus.core.git.worktree import remove_worktree
            remove_worktree(wt)
        self.store.delete(self.name)

    def own_worktree(self, path: str) -> None:
        """This run works in the worktree at `path` now: removing the run that left it must not remove the folder."""
        prefix = self.name.rpartition("/")[0]
        for name in self.store.list(prefix + "/" if prefix else ""):
            entry = self.store.get(name) if name != self.name and name.endswith(".json") else None
            try:
                data = json.loads(entry.data.decode("utf-8")) if entry else None
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            left = data.get("worktree")
            if isinstance(left, dict) and left.get("path") == path:
                RunRecord(name, data, self.store).set(worktree={k: v for k, v in left.items() if k != "path"})

    def finish(self, output: str | None, cost: float, trace: list[dict[str, Any]], keep: bool = True) -> None:
        """Done: kept as history with its answer, cost and trace (the checkpoints aren't needed any more), or removed."""
        if not keep:
            self.remove()
            return
        self.data.pop("flows", None)
        self.data.pop("agent_steps", None)
        self.data.pop("wait", None)
        self.data.pop("wait_answers", None)
        self.set(status="done", output=output, cost=round(cost, 6), trace=trace, error=None, finished=time.time())

    def record_outcome(self, cost: float, trace: list[dict[str, Any]]) -> None:
        """What a stopped or failed run had cost and done so far, for the history (it keeps its checkpoints)."""
        self.data.update(cost=round(cost, 6), trace=trace)

    def checkpoint(self, key: str) -> Checkpoint:
        return Checkpoint(self, key)

    def describe(self) -> dict[str, Any]:
        return {"id": self.id, "status": self.status, "node": self.data.get("node"),
                "text": persons_words(str(self.data.get("text", ""))),
                "started": self.data.get("started"), "updated": self.data.get("updated"),
                "step": self.data.get("step"), "error": self.data.get("error"), "cost": self.data.get("cost"),
                "wait": self.data.get("wait")}


class Checkpoint:
    """Where one flow of a run saves its progress, and finds it again."""

    def __init__(self, record: RunRecord, key: str, section: str = "flows"):
        self.record = record
        self.key = key
        self.section = section

    def load(self) -> dict[str, Any] | None:
        return self.record.get(self.section, self.key)

    def save(self, state: dict[str, Any]) -> None:
        # A snapshot: the flow goes on changing its lists after this
        state = json.loads(json.dumps(state, ensure_ascii=False, default=str))
        self.record.put(self.section, self.key, state)

    def child(self, step: str) -> Checkpoint:
        """The checkpoint of the flow a flow step runs."""
        return Checkpoint(self.record, f"{self.key}/{step}")

    def agent(self, step: str) -> Checkpoint:
        """Where the agent a step runs saves its progress inside the request (kept apart from the flows')."""
        return Checkpoint(self.record, f"{self.key}/{step}", "agent_steps")

    def carry(self, saved: dict[str, Any], budget: Any, outermost: bool) -> str:
        """
        Charge a resumed flow's `budget` with what it had spent: what its `saved` steps cost and, for the run's outermost
        flow, all that the record counted, which the steps are part of. Returns why the run can't go on when that
        used up its limit and nobody is there to raise it, else "".
        """
        from modulus.core.resources.human import can_ask_now
        from modulus.core.serving.deployment import carried_usage
        if outermost:
            budget.resume(carried_usage(self.record.data)["cost"])
        budget.carry(sum(float(entry.get("cost") or 0.0) for entry in saved.get("trace", [])))
        if not outermost or can_ask_now() or budget.exceeded() is not budget:
            return ""
        flow = self.record.name.rpartition("/")[0].rpartition("/")[2]
        own = "" if self.record.data.get("max_cost") is not None else f", or raise max_cost in flows/{flow}.toml"
        return (f"The run had spent {budget.amount(budget.spent)} before it was resumed, and its max_cost is "
                f"{budget.amount(budget.limit)}, so no model was called. To go on, give it a higher limit for the whole run: "
                f"modulus resume {flow} {self.record.id} --max-cost <dollars>{own}")


class RunStore:
    """A deployment's runs."""

    def __init__(self, root: Path, deployment: str, keep_finished: int | None = None, store: StateStore | None = None):
        self.folder = Path(root) / ".modulus" / "runs" / deployment
        self.store = store if store is not None else LocalStateStore(Path(root) / ".modulus")
        self.prefix = f"runs/{deployment}/"
        self.keep_finished = KEEP_FINISHED if keep_finished is None else keep_finished

    def create(self, run_id: str, node: str, text: str, session_id: str | None,
               reply_to: Any = None, once: bool = False, max_cost: float | None = None) -> RunRecord:
        """A new run's record, saved. With `once`, raises Conflict when there's a run with this id already."""
        now = time.time()
        self.prune(now)
        data: dict[str, Any] = {
            "id": run_id, "node": node, "text": text, "session_id": session_id, "status": "running",
            "pid": os.getpid(), "started": now, "updated": now, "flows": {}, "format": FORMAT,
            "reply_to": reply_to,
        }
        if max_cost is not None and max_cost != float("inf"):   # a lifted limit (budget.NO_LIMIT) isn't kept
            data["max_cost"] = max_cost
        from modulus.core.sessions.bus import current_session_context
        # The chat's address: its conversation can go on in another chat (addresses.py)
        if address := (current_session_context() or {}).get("session_id"):
            data["address"] = address
        record = RunRecord(f"{self.prefix}{run_id}.json", data, self.store)
        record.save(if_generation=None if once else ANY)
        return record

    def carry_worktree(self, record: RunRecord) -> None:
        """
        Give a new run the git worktree or branch its session's last unmerged request left (stopped, failed,
        cut off by a restart, or given up), so it carries on there instead of starting from HEAD.
        """
        from modulus.core.git.worktree import has_work
        session = record.data.get("session_id")
        if not session:
            return
        for earlier in self.list():
            if earlier.id == record.id or earlier.data.get("session_id") != session:
                continue
            left = earlier.data.get("worktree") or earlier.data.get("kept_branch")
            if earlier.status in ("running", "waiting"):
                return
            if isinstance(left, dict) and has_work(left):
                record.set(worktree={**left, "carried": True})
                return

    def prune(self, now: float | None = None) -> None:
        """Forget old runs: unfinished ones past KEEP_DAYS or beyond the newest KEEP_RUNS, finished ones beyond keep_finished."""
        now = time.time() if now is None else now
        records = self.list()
        unfinished = [r for r in records if r.status in RESUMABLE]
        finished = [r for r in records if r.status == "done"]
        old = [r for i, r in enumerate(unfinished) if i >= KEEP_RUNS or now - r.data.get("updated", now) > KEEP_DAYS * 86400]
        old += finished[self.keep_finished:]
        for record in old:
            record.remove()

    def get(self, run_id: str) -> RunRecord | None:
        name = f"{self.prefix}{run_id}.json"
        try:
            entry = self.store.get(name)
            data = json.loads(entry.data.decode("utf-8")) if entry else None
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or "id" not in data:
            return None
        return RunRecord(name, data, self.store)

    def list(self) -> list[RunRecord]:
        """Every run with a file, newest first."""
        records = []
        for name in self.store.list(self.prefix):
            rest = name[len(self.prefix):]
            if "/" in rest or not rest.endswith(".json"):
                continue
            record = self.get(rest[:-len(".json")])
            if record is not None:
                records.append(record)
        return sorted(records, key=lambda r: r.data.get("started", 0), reverse=True)

    def resumable(self) -> builtins.list[RunRecord]:
        return [r for r in self.list() if r.status in RESUMABLE and r.format <= FORMAT]

    def claim_wait(self, wait_key: str, answer: str) -> RunRecord:
        """
        Atomically claim a waiting run by its wait_key using StateStore compare-and-swap.
        Records the answer, clears the wait, transitions status to "running", and returns the record.
        Raises KeyError if no waiting run has that key or another caller claimed it first.
        """
        for name in self.store.list(self.prefix):
            rest = name[len(self.prefix):]
            if "/" in rest or not rest.endswith(".json"):
                continue
            entry = self.store.get(name)
            if entry is None:
                continue
            try:
                data = json.loads(entry.data.decode("utf-8"))
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            wait = data.get("wait")
            if data.get("status") != "waiting" or not isinstance(wait, dict) or wait.get("key") != wait_key:
                continue
            data["status"] = "running"
            data["pid"] = os.getpid()
            data["error"] = None
            data["updated"] = time.time()
            data.pop("wait", None)
            data.setdefault("wait_answers", {})[wait_key] = answer
            payload = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
            try:
                self.store.put(name, payload, if_generation=entry.generation)
            except Conflict:
                raise KeyError(wait_key) from None
            return RunRecord(name, data, self.store)
        raise KeyError(wait_key)

    def claim_lock_wait(self, run_id: str, lock_name: str) -> RunRecord | None:
        """
        Atomically claim a run waiting on `lock_name`: mark it running and clear its wait.
        Returns the updated RunRecord, or None if the run is no longer waiting on that lock or
        another process claimed it first.
        """
        name = f"{self.prefix}{run_id}.json"
        entry = self.store.get(name)
        if entry is None:
            return None
        try:
            data = json.loads(entry.data.decode("utf-8"))
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        wait = data.get("wait")
        if (
            data.get("status") != "waiting"
            or not isinstance(wait, dict)
            or wait.get("kind") != "lock"
            or wait.get("lock") != lock_name
        ):
            return None
        data["status"] = "running"
        data["pid"] = os.getpid()
        data["error"] = None
        data["updated"] = time.time()
        data.pop("wait", None)
        payload = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        try:
            self.store.put(name, payload, if_generation=entry.generation)
        except Conflict:
            return None
        return RunRecord(name, data, self.store)

    def claim_budget_wait(self, run_id: str) -> RunRecord | None:
        """
        Atomically claim a run waiting on the monthly budget: mark it running and clear its wait.
        Returns the updated RunRecord, or None if the run is no longer waiting on the budget or
        another process claimed it first.
        """
        name = f"{self.prefix}{run_id}.json"
        entry = self.store.get(name)
        if entry is None:
            return None
        try:
            data = json.loads(entry.data.decode("utf-8"))
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        wait = data.get("wait")
        if (
            data.get("status") != "waiting"
            or not isinstance(wait, dict)
            or wait.get("kind") != "budget"
        ):
            return None
        data["status"] = "running"
        data["pid"] = os.getpid()
        data["error"] = None
        data["updated"] = time.time()
        data.pop("wait", None)
        payload = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        try:
            self.store.put(name, payload, if_generation=entry.generation)
        except Conflict:
            return None
        return RunRecord(name, data, self.store)

    def stop_waiting(self, run_id: str | None = None) -> builtins.list[str]:
        """Mark waiting run(s) as stopped ("paused") and clear their wait. Returns stopped run IDs."""
        from modulus.core.state import locks

        stopped: builtins.list[str] = []
        for name in self.store.list(self.prefix):
            rest = name[len(self.prefix):]
            if "/" in rest or not rest.endswith(".json"):
                continue
            rid = rest[:-len(".json")]
            if run_id is not None and rid != run_id:
                continue
            entry = self.store.get(name)
            if entry is None:
                continue
            try:
                data = json.loads(entry.data.decode("utf-8"))
            except ValueError:
                continue
            if not isinstance(data, dict) or data.get("status") != "waiting":
                continue
            wait = data.get("wait")
            lock_name = wait.get("lock") if isinstance(wait, dict) and wait.get("kind") == "lock" else None
            data["status"] = "paused"
            data["error"] = "Stopped"
            data["updated"] = time.time()
            data.pop("wait", None)
            payload = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
            try:
                self.store.put(name, payload, if_generation=entry.generation)
            except Conflict:
                continue
            stopped_id = data.get("id", rid)
            if isinstance(lock_name, str) and lock_name:
                locks.dequeue(self.store, lock_name, stopped_id)
            stopped.append(stopped_id)
        return stopped

    def lookup(self, wanted: str, records: builtins.list[RunRecord] | None = None) -> RunRecord | None:
        """Any run by id, the start of one, or its number in `records` (every run, newest first, by default)."""
        records = self.list() if records is None else records
        if wanted.isdigit() and 1 <= int(wanted) <= len(records) and len(wanted) < 4:
            return records[int(wanted) - 1]
        return next((r for r in records if r.id.startswith(wanted)), None)

    def find(self, wanted: str | None = None) -> RunRecord | None:
        """A resumable run by id (or the start of one, or its number in resumable()), or the newest."""
        runs = self.resumable()
        if not wanted:
            return runs[0] if runs else None
        if wanted.isdigit() and 1 <= int(wanted) <= len(runs) and len(wanted) < 4:
            return runs[int(wanted) - 1]
        found = next((r for r in runs if r.id.startswith(wanted)), None)
        if found is None:
            newer = next((r for r in self.list() if r.format > FORMAT and r.id.startswith(wanted)), None)
            if newer is not None:
                raise ValueError(f"Run {newer.id} was saved by a newer Modulus (record format {newer.format}, "
                                 f"this version understands up to {FORMAT}): upgrade Modulus to resume it")
        return found
