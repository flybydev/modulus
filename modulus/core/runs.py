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
answer. The step that was running when it stopped runs again from its start. A run that finishes
removes its file.
"""
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

RUNS_DIR = Path(".modulus") / "runs"
# Statuses: "running" (in this or another process), "paused" (stopped), "failed" (a step failed)
RESUMABLE = ("paused", "failed", "interrupted")
# Unfinished runs kept per deployment, and for how long
KEEP_RUNS = 50
KEEP_DAYS = 14


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class RunRecord:
    """One run's file."""

    def __init__(self, path: Path, data: Dict[str, Any]):
        self.path = path
        self.data = data

    @property
    def id(self) -> str:
        return self.data["id"]

    @property
    def status(self) -> str:
        """The saved status, or "interrupted" for a run whose process is gone without saying so."""
        status = self.data.get("status", "running")
        if status == "running" and not _alive(int(self.data.get("pid", 0) or 0)):
            return "interrupted"
        return status

    def save(self) -> None:
        self.data["updated"] = time.time()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.data, ensure_ascii=False, default=str), encoding="utf-8")
        temporary.replace(self.path)

    def set(self, **values) -> None:
        self.data.update(values)
        self.save()

    def remove(self) -> None:
        self.path.unlink(missing_ok=True)

    def checkpoint(self, key: str) -> "Checkpoint":
        return Checkpoint(self, key)

    def describe(self) -> Dict[str, Any]:
        return {"id": self.id, "status": self.status, "node": self.data.get("node"), "text": self.data.get("text", ""),
                "started": self.data.get("started"), "updated": self.data.get("updated"),
                "step": self.data.get("step"), "error": self.data.get("error")}


class Checkpoint:
    """Where one flow of a run saves its progress, and finds it again."""

    def __init__(self, record: RunRecord, key: str):
        self.record = record
        self.key = key

    def load(self) -> Optional[Dict[str, Any]]:
        return self.record.data.setdefault("flows", {}).get(self.key)

    def save(self, state: Dict[str, Any]) -> None:
        # A snapshot: the flow goes on changing its lists after this
        state = json.loads(json.dumps(state, ensure_ascii=False, default=str))
        self.record.data.setdefault("flows", {})[self.key] = state
        self.record.save()

    def child(self, step: str) -> "Checkpoint":
        """The checkpoint of the flow a flow step runs."""
        return Checkpoint(self.record, f"{self.key}/{step}")


class RunStore:
    """A deployment's runs."""

    def __init__(self, root: Path, deployment: str):
        self.folder = Path(root) / RUNS_DIR / deployment

    def create(self, run_id: str, node: str, text: str, session_id: Optional[str]) -> RunRecord:
        now = time.time()
        self._prune(now)
        record = RunRecord(self.folder / f"{run_id}.json", {
            "id": run_id, "node": node, "text": text, "session_id": session_id, "status": "running",
            "pid": os.getpid(), "started": now, "updated": now, "flows": {}})
        record.save()
        return record

    def _prune(self, now: float) -> None:
        """Forget old unfinished runs: past KEEP_DAYS, or beyond the newest KEEP_RUNS."""
        old = [r for i, r in enumerate(self.list())
               if r.status != "running" and (i >= KEEP_RUNS or now - r.data.get("updated", now) > KEEP_DAYS * 86400)]
        for record in old:
            record.remove()

    def get(self, run_id: str) -> Optional[RunRecord]:
        path = self.folder / f"{run_id}.json"
        try:
            return RunRecord(path, json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return None

    def list(self) -> List[RunRecord]:
        """Every run with a file, newest first."""
        records = []
        for path in self.folder.glob("*.json") if self.folder.is_dir() else []:
            record = self.get(path.stem)
            if record is not None:
                records.append(record)
        return sorted(records, key=lambda r: r.data.get("started", 0), reverse=True)

    def resumable(self) -> List[RunRecord]:
        return [r for r in self.list() if r.status in RESUMABLE]

    def find(self, wanted: Optional[str] = None) -> Optional[RunRecord]:
        """A resumable run by id (or the start of one, or its number in resumable()), or the newest."""
        runs = self.resumable()
        if not wanted:
            return runs[0] if runs else None
        if wanted.isdigit() and 1 <= int(wanted) <= len(runs) and len(wanted) < 4:
            return runs[int(wanted) - 1]
        return next((r for r in runs if r.id.startswith(wanted)), None)
