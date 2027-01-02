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
from contextlib import suppress
from pathlib import Path
from typing import Any

from modulus.core.approvals.scope import persons_words
from modulus.core.invariants import invariant
from modulus.core.process import is_pid_alive
from modulus.core.state.store import ANY, Conflict, LocalStateStore, StateStore
from modulus.core.text import numbered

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
# How often a running run's file is rewritten just to keep its token and cost totals current (seconds): a
# crash loses at most this much of the count, and a large run file isn't rewritten after every model call
USAGE_SAVE_INTERVAL = 5.0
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
        self._usage_saved = time.monotonic()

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
        if status == "running" and not is_pid_alive(int(self.data.get("pid", 0) or 0)):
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
        from modulus.core.git.worktree import remove_worktree
        for wt in (*(self.data.get("worktrees") or {}).values(), self.data.get("worktree")):
            remove_worktree(wt)
        self.store.delete(self.name)

    def own_worktree(self, path: str) -> None:
        """This run works in the worktree at `path` now: removing the run that left it must not remove the folder."""
        prefix = self.name.rpartition("/")[0]
        for name in self.store.list(prefix + "/" if prefix else ""):
            found = _read_record(self.store, name) if name != self.name and name.endswith(".json") else None
            left = found[0].data.get("worktree") if found else None
            if found and isinstance(left, dict) and left.get("path") == path:
                found[0].set(worktree={k: v for k, v in left.items() if k != "path"})

    def usage(self) -> dict[str, Any]:
        """The run's saved totals: {"cost", "input_tokens", "output_tokens"}, zero for what wasn't saved."""
        saved = self.data.get("usage")
        usage: dict[str, Any] = saved if isinstance(saved, dict) else {}
        return {"cost": float(usage.get("cost") or self.data.get("cost") or 0.0),
                "input_tokens": int(usage.get("input_tokens") or 0), "output_tokens": int(usage.get("output_tokens") or 0)}

    def add_usage(self, turn: dict[str, Any]) -> None:
        """Add one model call (a "turn_done" event) to the totals, saving the file at most every USAGE_SAVE_INTERVAL."""
        with self._lock:
            usage = self.usage()
            usage["cost"] = round(usage["cost"] + float(turn.get("cost") or 0), 6)
            for tokens in ("input_tokens", "output_tokens"):
                usage[tokens] += int(turn.get(tokens) or 0)
            self.data["usage"] = usage
        if time.monotonic() - self._usage_saved >= USAGE_SAVE_INTERVAL:
            self._usage_saved = time.monotonic()
            with suppress(OSError):
                self.save()

    def finish(self, output: str | None, cost: float, trace: list[dict[str, Any]]) -> None:
        """Done: kept as history with its answer, cost and trace (the checkpoints aren't needed any more)."""
        for section in ("flows", "agent_steps", "wait", "wait_answers"):
            self.data.pop(section, None)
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


def _read_record(store: StateStore, name: str) -> tuple[RunRecord, Any] | None:
    """The run saved as `name`, and the generation to save it over if nobody else has since. None if it isn't a run."""
    entry = store.get(name)
    try:
        data = json.loads(entry.data.decode("utf-8")) if entry else None
    except ValueError:
        return None
    if entry is None or not isinstance(data, dict) or "id" not in data:
        return None
    return RunRecord(name, data, store), entry.generation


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

    def child(self, step: str, round_: int) -> Checkpoint:
        """The checkpoint of the flow a flow step runs: each round of a loop has its own, and the first has no number."""
        # A step's name may have any character: escaped, "a/b" isn't step b of the flow that step a runs
        step = step.replace("%", "%25").replace("/", "%2F").replace("#", "%23")
        return Checkpoint(self.record, f"{self.key}/{step}" + (f"#{round_}" if round_ > 1 else ""))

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
        if outermost:
            budget.resume(self.record.usage()["cost"])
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
                record.set(worktree={k: v for k, v in left.items() if k != "flow"} | {"carried": True})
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
        with suppress(OSError):
            found = _read_record(self.store, f"{self.prefix}{run_id}.json")
            return found[0] if found else None

    def _ids(self) -> builtins.list[str]:
        names = [name[len(self.prefix):] for name in self.store.list(self.prefix)]
        return [name[:-len(".json")] for name in names if name.endswith(".json") and "/" not in name]

    def list(self) -> list[RunRecord]:
        """Every run with a file, newest first."""
        records = [record for run_id in self._ids() if (record := self.get(run_id)) is not None]
        return sorted(records, key=lambda r: r.data.get("started", 0), reverse=True)

    def resumable(self) -> builtins.list[RunRecord]:
        return [r for r in self.list() if r.status in RESUMABLE and r.format <= FORMAT]

    def claim_wait(self, wait_key: str, answer: str) -> RunRecord:
        """
        Claim the run waiting for an answer under `wait_key`, and record the answer.
        Raises KeyError if no waiting run has that key or another caller claimed it first.
        """
        for run_id in self._ids():
            if found := self._waiting(run_id, key=wait_key):
                found[0].data.setdefault("wait_answers", {})[wait_key] = answer
                if record := self._claim(*found):
                    return record
        raise KeyError(wait_key)

    def claim_lock_wait(self, run_id: str, lock_name: str) -> RunRecord | None:
        """Claim a run waiting for the lock `lock_name`, or None if it isn't any more or another process claimed it first."""
        found = self._waiting(run_id, kind="lock", lock=lock_name)
        return self._claim(*found) if found else None

    def claim_budget_wait(self, run_id: str) -> RunRecord | None:
        """Claim a run waiting for the monthly budget, or None if it isn't any more or another process claimed it first."""
        found = self._waiting(run_id, kind="budget")
        return self._claim(*found) if found else None

    def _waiting(self, run_id: str, **wanted: str) -> tuple[RunRecord, Any] | None:
        """A run that waits with these values in its wait, and the generation of its file."""
        found = _read_record(self.store, f"{self.prefix}{run_id}.json")
        if found is None or found[0].data.get("status") != "waiting":
            return None
        wait = found[0].data.get("wait")
        wait = wait if isinstance(wait, dict) else {}
        return found if all(wait.get(name) == value for name, value in wanted.items()) else None

    def _claim(self, record: RunRecord, generation: Any) -> RunRecord | None:
        return self._end_wait(record, generation, status="running", pid=os.getpid(), error=None)

    def _end_wait(self, record: RunRecord, generation: Any, **values: Any) -> RunRecord | None:
        """Save a waiting run without its wait, or None when another process changed its file since it was read."""
        record.data.update(values)
        record.data.pop("wait", None)
        try:
            record.save(if_generation=generation)
        except Conflict:
            return None
        return record

    def stop_waiting(self, run_id: str | None = None) -> builtins.list[str]:
        """Mark waiting run(s) as stopped ("paused") and clear their wait. Returns stopped run IDs."""
        from modulus.core.state import locks

        stopped: builtins.list[str] = []
        for waiting_id in self._ids():
            found = self._waiting(waiting_id) if run_id in (None, waiting_id) else None
            if found is None:
                continue
            wait = found[0].data.get("wait")
            lock_name = wait.get("lock") if isinstance(wait, dict) and wait.get("kind") == "lock" else None
            if self._end_wait(*found, status="paused", error="Stopped") is None:
                continue
            if isinstance(lock_name, str) and lock_name:
                locks.dequeue(self.store, lock_name, waiting_id)
            stopped.append(waiting_id)
        return stopped

    def lookup(self, wanted: str, records: builtins.list[RunRecord] | None = None) -> RunRecord | None:
        """Any run by id, the start of one, or its number in `records` (every run, newest first, by default)."""
        records = self.list() if records is None else records
        if len(wanted) < 4 and (record := numbered(wanted, records)) is not None:
            return record
        return next((r for r in records if r.id.startswith(wanted)), None)

    def find(self, wanted: str | None = None) -> RunRecord | None:
        """A resumable run by id (or the start of one, or its number in resumable()), or the newest."""
        runs = self.resumable()
        if not wanted:
            return runs[0] if runs else None
        found = self.lookup(wanted, runs)
        if found is None:
            newer = next((r for r in self.list() if r.format > FORMAT and r.id.startswith(wanted)), None)
            if newer is not None:
                raise ValueError(f"Run {newer.id} was saved by a newer Modulus (record format {newer.format}, "
                                 f"this version understands up to {FORMAT}): upgrade Modulus to resume it")
        return found
