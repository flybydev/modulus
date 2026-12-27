# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What a worker session tells the session it reports to (`modulus --reports-to`), kept on disk until it's settled.

Each coordinator has a mailbox: a folder of reports under ``<MODULUS_HOME>/.modulus/reports/<coordinator's session id>``,
one file per report (owner-only). A worker puts reports there and takes them out; the coordinator's chat reads them and
wakes its agent. Nothing depends on a connection, or on the coordinator running when the worker writes: a report stays
until it's removed, so a coordinator that was closed or restarted finds it when it's back.

    post(Report(id, kind, coordinator, worker, text))    # the worker's side; the same id again replaces the report
    pending(coordinator)                                 # what isn't settled, oldest first
    close(coordinator, id)                               # settled: answered, withdrawn, or read
    leave(coordinator, id)                               # the coordinator leaves it to the person
    post_if_gone(Report(...), lock)                      # news only once the worker's process is gone
    job_open(coordinator, task)                          # whether workers are still at it, or have said something
    tell_if_died(entry)                                  # news of a worker that crashed, from its registry entry
    note_job(session, task, note)                        # that a job is open, for the session itself after a restart

A report has one of two lives. A *standing* one (a question) waits for something: it's delivered again to a coordinator
that restarts, until someone closes it, and it's over when the worker's process is. The others are news (a finished
request): they outlive the worker, and are closed once a turn of the coordinator that has them has ended.

docs/protocol.md is the spec of the files; the kinds of reports are in modulus/core/protocol.py.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import MISSING, asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from modulus.core import protocol
from modulus.core.process import is_held
from modulus.core.session_bus import _pid_alive, _socket_alive, live_dir
from modulus.core.state import Conflict, LocalStateStore

# How long a pane that was just opened may take until the worker in it is live
STARTING_SECONDS = 120.0


@dataclass(frozen=True)
class Report:
    # Names it among the coordinator's reports (a question's own id)
    id: str
    # What it is (protocol.REPORTS). A coordinator is given the text of one it doesn't know too
    kind: str
    # The session ids it goes to and comes from
    coordinator: str
    worker: str
    # What the coordinator's agent is told, whole
    text: str
    # The same in one line, for lists
    summary: str = ""
    # Waits until it's closed, rather than being over once it was read
    standing: bool = False
    # The coordinator left it to the person: still pending, but not delivered again
    left: bool = False
    # The worker's Rex pane, and the process that has to be there for a standing report to mean anything
    pane: str = field(default_factory=lambda: os.environ.get("REX_BLOCK", ""))
    pid: int = field(default_factory=os.getpid)
    created: float = field(default_factory=time.time)
    # Anything else a program may want, as JSON values
    data: dict[str, Any] = field(default_factory=dict)
    # What the worker speaks (see docs/protocol.md)
    protocol: int = protocol.VERSION
    capabilities: list[str] = field(default_factory=lambda: list(protocol.CAPABILITIES))


# The JSON types a report's fields have
_TYPES: dict[str, type | tuple[type, ...]] = {
    **dict.fromkeys(("id", "kind", "coordinator", "worker", "text", "summary", "pane"), str),
    "standing": bool, "left": bool, "pid": int, "created": (int, float), "data": dict, "protocol": int,
    "capabilities": list}


def folder(home: Path | None = None) -> Path:
    """Where the mailboxes are."""
    return live_dir(home).parent / "reports"


def _store(home: Path | None = None) -> LocalStateStore:
    root = folder(home)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return LocalStateStore(root)


def _key(coordinator: str, *names: str) -> str:
    parts = (coordinator, *names)
    for part in parts:
        if not re.fullmatch(r"[\w-][\w.-]*", part):
            raise ValueError(f"{part!r} can't name a report or a session")
    return "/".join(parts) + ".json"


def _read(raw: bytes) -> Report:
    """The report in a file. A newer version's extra fields are left out; ValueError says why it can't be read."""
    try:
        found = json.loads(raw)
    except ValueError:
        raise ValueError("it isn't JSON") from None
    if not isinstance(found, dict):
        raise ValueError("it isn't a JSON object")
    # One that names no version is from 0.59 or earlier, not from this one
    values = {"protocol": protocol.UNVERSIONED, "capabilities": [], **found}
    values = {f.name: values[f.name] for f in fields(Report) if f.name in values}
    missing = [f.name for f in fields(Report)
               if f.name not in values and f.default is MISSING and f.default_factory is MISSING]
    if missing:
        raise ValueError(f"it has no {', '.join(missing)}")
    wrong = [name for name, value in values.items() if not isinstance(value, _TYPES[name])]
    if wrong:
        raise ValueError(f"its {', '.join(wrong)} can't be read (it speaks protocol {values['protocol']!r}, "
                         f"this session {protocol.VERSION})")
    return Report(**values)


def _load(raw: bytes) -> Report | None:
    try:
        return _read(raw)
    except ValueError:
        return None


def post(report: Report, home: Path | None = None) -> None:
    """Put a report in its coordinator's mailbox, whether that session is running or not."""
    raw = json.dumps(asdict(report), default=str).encode("utf-8")
    _store(home).put(_key(report.coordinator, report.id), raw)


# Where a mailbox keeps what is news only if its worker dies (post_if_gone)
_IF_GONE = "if-gone"


def post_if_gone(report: Report, lock: Path | str, home: Path | None = None) -> None:
    """
    Leave a report that becomes news once `lock` (process.hold_file) isn't held any more: what the worker can't say
    itself when it crashes. The same id again replaces it, and `forget_if_gone` takes it back.
    """
    raw = json.dumps({**asdict(report), "lock": str(lock)}, default=str).encode("utf-8")
    _store(home).put(_key(report.coordinator, _IF_GONE, report.id), raw)


def forget_if_gone(coordinator: str, report_id: str, home: Path | None = None) -> None:
    """The worker told it itself, or it no longer matters."""
    _store(home).delete(_key(coordinator, _IF_GONE, report_id))


def _post_of_the_gone(store: LocalStateStore, coordinator: str, home: Path | None) -> None:
    """Make news of what workers left for when they're gone, for those that are."""
    for key in store.list(f"{coordinator}/{_IF_GONE}/"):
        entry = store.get(key)
        if entry is None or _load(entry.data) is None:
            continue
        lock = str(json.loads(entry.data).get("lock") or "")
        if is_held(lock):
            continue
        # Read again now that no one holds it: a worker that told the outcome itself took this back before it let go
        entry = store.get(key)
        report = _load(entry.data) if entry is not None else None
        if report is not None:
            post(report, home)
            store.delete(key)
            Path(lock).unlink(missing_ok=True)


def pending(coordinator: str, home: Path | None = None,
            skipped: Callable[[str, str], None] | None = None) -> list[Report]:
    """
    A session's reports that aren't settled, oldest first. Standing ones whose worker is gone are closed here. A file that
    can't be read is left out and left there; `skipped` is told its key and why.
    """
    if not (live_dir(home).parent / "reports" / coordinator).is_dir():
        return []
    store = _store(home)
    _post_of_the_gone(store, coordinator, home)
    found = []
    for key in store.list(f"{coordinator}/"):
        entry = store.get(key) if key.count("/") == 1 else None
        if entry is None:
            continue
        try:
            report = _read(entry.data)
        except ValueError as exc:
            if skipped is not None:
                skipped(key, str(exc))
            continue
        if report.standing and not _pid_alive(report.pid):
            close(coordinator, report.id, home)
            continue
        found.append(report)
    return sorted(found, key=lambda r: (r.created, r.id))


def close(coordinator: str, report_id: str, home: Path | None = None) -> None:
    """Take a report out of a mailbox, for good. Nothing when it isn't there (any more)."""
    _store(home).delete(_key(coordinator, report_id))


def leave(coordinator: str, report_id: str, home: Path | None = None) -> bool:
    """Leave a report to the person. False when it isn't pending any more."""
    store, key = _store(home), _key(coordinator, report_id)
    entry = store.get(key)
    report = _load(entry.data) if entry is not None else None
    if entry is None or report is None:
        return False
    try:
        store.put(key, json.dumps(asdict(replace(report, left=True))).encode("utf-8"), if_generation=entry.generation)
    except Conflict:      # closed meanwhile: writing it would bring it back
        return False
    return True


def _pane_key(coordinator: str, pane: str) -> str:
    # `rex` prints a pane's id with and without its "block:" prefix
    return _key(coordinator, "panes", pane.rsplit(":", 1)[-1])


def remember_pane(coordinator: str, pane: str, task: int, home: Path | None = None, worker: bool = False) -> None:
    """
    Note which task of a session opened a pane, so what the worker in it reports goes to that task. `worker`: its
    command starts one.
    """
    _store(home).put(_pane_key(coordinator, pane),
                     json.dumps({"task": task, "at": time.time(), "worker": worker}).encode("utf-8"))


def opened_by(report: Report, home: Path | None = None) -> int | None:
    """The task of the coordinator that opened the pane a report's worker runs in, or None when it isn't known."""
    return _task_of_pane(report.coordinator, report.pane, home)


def _task_of_pane(coordinator: str, pane: str, home: Path | None) -> int | None:
    with contextlib.suppress(ValueError, TypeError, KeyError):
        entry = _store(home).get(_pane_key(coordinator, pane)) if pane else None
        return int(json.loads(entry.data)["task"]) if entry is not None else None
    return None


def tell_if_died(entry: dict[str, Any], home: Path | None = None) -> bool:
    """
    Tell the coordinator that a session is gone, from the registry entry it left behind: its process ended without
    closing it, in the middle of a request or with its job open. Whoever finds the entry says so, before removing it. A
    session on 0.59 or earlier doesn't write what it's doing, so nothing is known to be lost with it.

    False when the report couldn't be written (a full disk, say): the entry is all that's known of the crash, so it has
    to stay for the next one who looks.
    """
    session, coordinator = str(entry.get("session_id") or ""), str(entry.get("reports_to") or "")
    if not coordinator or _pid_alive(entry.get("pid") or 0):
        return True
    tasks = [t for t in entry.get("tasks") or [] if isinstance(t, dict) and isinstance(t.get("id"), int)]
    busy = [t["id"] for t in tasks if t.get("state") in ("running", "blocked")]
    jobs = [t["id"] for t in tasks if t.get("job")]
    if not busy and not jobs:
        return True
    doing = [f"a request in task #{task}" for task in busy] + [f"the job of task #{task} open" for task in jobs]
    text = (f"--- Report from session {session} ---\nThe session is gone: its process ended without closing it (a crash, "
            f"or its terminal was killed), with {', '.join(doing)}. How far that got isn't known: look at its work "
            "before you hand it out again.")
    try:
        post(Report(f"died-{session}", protocol.OUTCOME, coordinator, session, text,
                    summary=f"session {session[:8]} is gone", pane=str(entry.get("rex_block") or ""),
                    data={"task": (busy or jobs)[0], "status": "died"}), home)
    except OSError:
        return False
    except ValueError:
        return True         # an id that can't name a file: it never can be told
    with contextlib.suppress(OSError, ValueError):
        for task in jobs:
            drop_job(session, task, home)
    return True


def _live_workers(coordinator: str, home: Path | None) -> list[dict[str, Any]]:
    """
    The registry entries of the live sessions that report to `coordinator`. Asked every few seconds, so unlike
    session_bus.workers_of it connects to no other session's socket. One that died is told here (tell_if_died), and
    counts as live until that worked, so no job is done before its coordinator heard of the crash.
    """
    found = []
    for path in live_dir(home).glob("*.json"):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(entry, dict) or entry.get("reports_to") != coordinator:
            continue
        if not _pid_alive(entry.get("pid") or 0):
            if tell_if_died(entry, home):
                path.unlink(missing_ok=True)
            else:
                found.append(entry)
        elif _socket_alive(Path(str(entry.get("socket") or ""))):
            found.append(entry)
    return found


def workers_by_task(coordinator: str, home: Path | None = None) -> dict[int, list[dict[str, Any]]]:
    """The registry entries of a session's live workers, by the task they belong to (see job_open)."""
    found: dict[int, list[dict[str, Any]]] = {}
    for worker in _live_workers(coordinator, home):
        pane = str(worker.get("rex_block") or "")
        found.setdefault(_task_of_pane(coordinator, pane, home) or 1, []).append(worker)
        if pane:
            _worker_came(coordinator, pane, home)
    return found


# A session's own notes on the jobs its tasks coordinate, in its mailbox: what outlives a restart of it. {"since": when
# the job began, "told": the state its coordinator last heard, "up": that coordinator, "restarting": since when, while
# the session restarts}
_JOBS = "jobs"


def job_note(session: str, task: int, home: Path | None = None) -> dict[str, Any] | None:
    """What a session noted of the job a task coordinates, or None when it has none open."""
    if not (folder(home) / session / _JOBS).is_dir():
        return None
    entry = _store(home).get(_key(session, _JOBS, str(task)))
    with contextlib.suppress(ValueError):
        note = json.loads(entry.data) if entry is not None else None
        return note if isinstance(note, dict) else None
    return None


def note_job(session: str, task: int, note: dict[str, Any], home: Path | None = None) -> None:
    _store(home).put(_key(session, _JOBS, str(task)), json.dumps(note).encode("utf-8"))


def drop_job(session: str, task: int, home: Path | None = None) -> None:
    _store(home).delete(_key(session, _JOBS, str(task)))


def restarting(coordinator: str, home: Path | None = None) -> set[str]:
    """The sessions that report to `coordinator` and are restarting now, with a job open: not live, but not gone."""
    found = set()
    for file in folder(home).glob(f"*/{_JOBS}/*.json"):
        with contextlib.suppress(OSError, ValueError, TypeError, AttributeError):
            note = json.loads(file.read_text(encoding="utf-8"))
            if (note.get("up") == coordinator
                    and 0 <= time.time() - float(note.get("restarting") or 0) < STARTING_SECONDS):
                found.add(file.parent.parent.name)
    return found


def job_open(coordinator: str, task: int = 1, starting: bool = False, home: Path | None = None) -> bool:
    """
    Whether a task of a session coordinates work that isn't over: a live worker reports to it, or a report waits in its
    mailbox. With `starting`, also while a pane it opened in the last STARTING_SECONDS may still be starting its worker.
    A worker whose pane isn't known belongs to the first task, which gets its reports.
    """
    if not coordinator:
        return False
    if workers_by_task(coordinator, home).get(task):
        return True
    if any((opened_by(report, home) or 1) == task for report in pending(coordinator, home)):
        return True
    return starting and pane_starting(coordinator, task, home=home)


def _worker_came(coordinator: str, pane: str, home: Path | None) -> None:
    """Note once that a pane's worker was live: when it's gone, the pane isn't starting one any more."""
    store, key = _store(home), _pane_key(coordinator, pane)
    with contextlib.suppress(ValueError, TypeError, Conflict):
        entry = store.get(key)
        noted = json.loads(entry.data) if entry is not None else None
        if entry is not None and isinstance(noted, dict) and not noted.get("came"):
            store.put(key, json.dumps({**noted, "came": True}).encode("utf-8"), if_generation=entry.generation)


def pane_starting(coordinator: str, task: int, worker: bool = False, home: Path | None = None) -> bool:
    """Whether a pane a task opened may still be starting a worker; with `worker`, only one opened to start one."""
    if not (live_dir(home).parent / "reports" / coordinator / "panes").is_dir():
        return False
    store = _store(home)
    for key in store.list(f"{coordinator}/panes/"):
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            entry = store.get(key)
            pane = json.loads(entry.data) if entry is not None else {}
            if (pane.get("task") == task and not pane.get("came") and (pane.get("worker") or not worker)
                    and 0 <= time.time() - float(pane.get("at") or 0) < STARTING_SECONDS):
                return True
    return False
