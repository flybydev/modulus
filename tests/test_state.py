# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Durable state behind one interface (modulus.core.state), the run store on top of it, and leases
(modulus.core.leases). The contract tests run against every backend, so a new backend (GCS, later)
proves itself by passing them.
"""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from modulus.core import leases
from modulus.core.runs import RunStore
from modulus.core.state import Conflict, LocalStateStore, MemoryStateStore, SQLiteStateStore, open_state


@pytest.fixture(params=["local", "memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "sqlite":
        return SQLiteStateStore(tmp_path / ".modulus" / "state.db")
    return LocalStateStore(tmp_path / ".modulus") if request.param == "local" else MemoryStateStore()


# ----------------------------
# The store's contract
# ----------------------------

def test_what_is_put_is_got_back_and_missing_keys_are_none(store):
    assert store.get("runs/d/a.json") is None
    generation = store.put("runs/d/a.json", b'{"x": 1}')
    entry = store.get("runs/d/a.json")
    assert entry.data == b'{"x": 1}' and entry.generation == generation


def test_create_only_refuses_a_key_that_exists(store):
    store.put("k", b"1", if_generation=None)
    with pytest.raises(Conflict):
        store.put("k", b"2", if_generation=None)
    assert store.get("k").data == b"1"


def test_a_write_from_a_stale_generation_is_refused(store):
    first = store.put("k", b"1")
    second = store.put("k", b"2", if_generation=first)
    assert second != first
    with pytest.raises(Conflict):
        store.put("k", b"3", if_generation=first)
    assert store.get("k").data == b"2"


def test_deleting_checks_the_generation_too(store):
    generation = store.put("k", b"1")
    store.put("k", b"2")
    with pytest.raises(Conflict):
        store.delete("k", if_generation=generation)
    store.delete("k")
    assert store.get("k") is None
    store.delete("k")  # deleting what isn't there (without a generation) is fine


def test_listing_by_prefix(store):
    for key in ("runs/a/1.json", "runs/a/2.json", "runs/b/1.json", "leases/x.json"):
        store.put(key, b"{}")
    assert store.list("runs/a/") == ["runs/a/1.json", "runs/a/2.json"]
    assert store.list("runs/") == ["runs/a/1.json", "runs/a/2.json", "runs/b/1.json"]
    assert store.list("nothing/") == []


@pytest.mark.parametrize("key", ["../escape", "/absolute", "a/../../b", ""])
def test_keys_stay_inside_the_store(store, key):
    with pytest.raises(ValueError):
        store.put(key, b"x")


def _increment(store, key):
    while True:
        entry = store.get(key)
        value = int(entry.data) if entry else 0
        try:
            store.put(key, str(value + 1).encode(), if_generation=entry.generation if entry else None)
            return
        except Conflict:
            continue


def test_concurrent_compare_and_swap_loses_no_update(store):
    threads = [threading.Thread(target=lambda: [_increment(store, "counter") for _ in range(25)]) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert int(store.get("counter").data) == 200


# ----------------------------
# The local backend
# ----------------------------

def test_local_state_survives_a_new_store_on_the_same_folder(tmp_path):
    LocalStateStore(tmp_path / ".modulus").put("notes/a.json", b"[1]")
    assert LocalStateStore(tmp_path / ".modulus").get("notes/a.json").data == b"[1]"
    assert (tmp_path / ".modulus" / "notes" / "a.json").read_bytes() == b"[1]"


def test_local_readers_never_see_a_half_written_value(tmp_path):
    store = LocalStateStore(tmp_path / ".modulus")
    store.put("big.json", json.dumps({"n": 0, "pad": "x" * 200_000}).encode())
    stop = threading.Event()
    bad = []

    def write():
        n = 0
        while not stop.is_set():
            n += 1
            store.put("big.json", json.dumps({"n": n, "pad": "x" * 200_000}).encode())

    writer = threading.Thread(target=write)
    writer.start()
    try:
        for _ in range(300):
            try:
                json.loads(store.get("big.json").data)
            except ValueError as e:
                bad.append(e)
    finally:
        stop.set()
        writer.join()
    assert bad == []


@pytest.mark.parametrize("kind", ["LocalStateStore", "SQLiteStateStore"])
def test_compare_and_swap_holds_across_processes(tmp_path, kind):
    folder = tmp_path / ".modulus" / ("state.db" if kind == "SQLiteStateStore" else "")
    code = (
        "import sys\n"
        f"from modulus.core.state import {kind} as Store, Conflict\n"
        "store = Store(sys.argv[1])\n"
        "for _ in range(40):\n"
        "    while True:\n"
        "        e = store.get('counter')\n"
        "        v = int(e.data) if e else 0\n"
        "        try:\n"
        "            store.put('counter', str(v + 1).encode(), if_generation=e.generation if e else None)\n"
        "            break\n"
        "        except Conflict:\n"
        "            pass\n"
    )
    # The code under test, not whichever Modulus the current folder or an editable install would give
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    procs = [subprocess.Popen([sys.executable, "-c", code, str(folder)], env=env) for _ in range(3)]
    assert all(p.wait(timeout=120) == 0 for p in procs)
    store = SQLiteStateStore(folder) if kind == "SQLiteStateStore" else LocalStateStore(folder)
    assert int(store.get("counter").data) == 120


def test_a_new_sqlite_store_waits_out_another_process_holding_the_lock(tmp_path, monkeypatch):
    # Switching a new database to WAL can fail at once with "database is locked" while another process opens it
    import sqlite3

    real = sqlite3.connect
    calls = {"n": 0}

    def connect(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    store = SQLiteStateStore(tmp_path / "state.db")
    store.put("x", b"1")
    assert store.get("x").data == b"1" and calls["n"] >= 2


# ----------------------------
# Choosing the backend
# ----------------------------

def test_the_default_backend_is_the_projects_modulus_folder(tmp_path):
    store = open_state(tmp_path, {})
    assert isinstance(store, LocalStateStore)
    store.put("x", b"1")
    assert (tmp_path / ".modulus" / "x").read_bytes() == b"1"


def test_the_sqlite_backend_keeps_everything_in_one_file_that_outlives_the_store(tmp_path):
    store = open_state(tmp_path, {"state": {"backend": "sqlite"}})
    assert isinstance(store, SQLiteStateStore)
    store.put("runs/flow/a.json", b"{}")
    assert (tmp_path / ".modulus" / "state.db").is_file() and not (tmp_path / ".modulus" / "runs").exists()
    again = open_state(tmp_path, {"state": {"backend": "sqlite", "path": ".modulus/state.db"}})
    assert again.get("runs/flow/a.json").data == b"{}"


def test_the_memory_backend_can_be_chosen(tmp_path):
    assert isinstance(open_state(tmp_path, {"state": {"backend": "memory"}}), MemoryStateStore)


def test_an_unknown_backend_is_reported_by_verify(tmp_path):
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    (tmp_path / "modulus.toml").write_text('[state]\nbackend = "floppy"\n')
    problems = verify_project(load_project(tmp_path))
    assert any("floppy" in p and "[state]" in p for p in problems), problems


# ----------------------------
# Runs on the store
# ----------------------------

def test_a_run_saved_by_one_store_is_resumed_from_another(tmp_path):
    shared = MemoryStateStore()
    first = RunStore(tmp_path, "dep", store=shared)
    record = first.create("run1", "api", "hello", "s1")
    record.checkpoint("flow").save({"pending": ["b"], "done": False})
    record.set(status="paused")

    other = RunStore(tmp_path / "elsewhere", "dep", store=shared)
    found = other.get("run1")
    assert found is not None and found.status == "paused"
    assert found.checkpoint("flow").load() == {"pending": ["b"], "done": False}
    assert [r.id for r in other.resumable()] == ["run1"]
    # Nothing was written to the local folder: everything went to the shared store
    assert not (tmp_path / ".modulus").exists()


def test_runs_written_before_the_store_existed_are_still_read(tmp_path):
    folder = tmp_path / ".modulus" / "runs" / "dep"
    folder.mkdir(parents=True)
    old = {"id": "old1", "status": "paused", "node": "api", "text": "hi", "session_id": None, "pid": 1,
           "started": 1.0, "updated": 1.0, "flows": {}}
    (folder / "old1.json").write_text(json.dumps(old))
    found = RunStore(tmp_path, "dep").get("old1")
    assert found is not None and found.status == "paused"


def test_the_default_run_store_keeps_todays_file_layout(tmp_path):
    RunStore(tmp_path, "dep").create("r1", "api", "hello", None)
    assert (tmp_path / ".modulus" / "runs" / "dep" / "r1.json").is_file()


def test_run_records_carry_a_format_version(tmp_path):
    record = RunStore(tmp_path, "dep").create("r1", "api", "hello", None)
    saved = json.loads((tmp_path / ".modulus" / "runs" / "dep" / "r1.json").read_text())
    assert isinstance(saved.get("format"), int) and record.data.get("format") == saved["format"]


def test_a_run_from_a_newer_format_is_not_resumed(tmp_path):
    folder = tmp_path / ".modulus" / "runs" / "dep"
    folder.mkdir(parents=True)
    future = {"id": "f1", "status": "paused", "node": "api", "text": "hi", "session_id": None, "pid": 1,
              "started": 1.0, "updated": 1.0, "flows": {}, "format": 10_000}
    (folder / "f1.json").write_text(json.dumps(future))
    assert [r.id for r in RunStore(tmp_path, "dep").resumable()] == []


# ----------------------------
# Leases
# ----------------------------

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_one_holder_at_a_time_until_the_lease_expires(store):
    clock = Clock()
    mine = leases.acquire(store, "run1", "a", ttl=30, now=clock)
    assert mine is not None
    assert leases.acquire(store, "run1", "b", ttl=30, now=clock) is None
    clock.t += 31
    theirs = leases.acquire(store, "run1", "b", ttl=30, now=clock)
    assert theirs is not None and theirs.owner == "b"
    # The first holder finds out it lost the lease when it tries to renew
    assert mine.renew() is False


def test_renewing_keeps_the_lease(store):
    clock = Clock()
    mine = leases.acquire(store, "run1", "a", ttl=30, now=clock)
    clock.t += 20
    assert mine.renew() is True
    clock.t += 20
    assert leases.acquire(store, "run1", "b", ttl=30, now=clock) is None


def test_releasing_frees_the_lease_but_never_someone_elses(store):
    clock = Clock()
    mine = leases.acquire(store, "run1", "a", ttl=30, now=clock)
    mine.release()
    theirs = leases.acquire(store, "run1", "b", ttl=30, now=clock)
    assert theirs is not None
    # A stale holder releasing late leaves the new holder's lease alone
    mine.release()
    assert leases.acquire(store, "run1", "c", ttl=30, now=clock) is None
    assert leases.holder(store, "run1", now=clock) == "b"


def test_racing_for_a_lease_has_exactly_one_winner(store):
    winners = []
    barrier = threading.Barrier(10)

    def race(owner):
        barrier.wait()
        if leases.acquire(store, "run1", owner, ttl=30) is not None:
            winners.append(owner)

    threads = [threading.Thread(target=race, args=(f"o{i}",)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(winners) == 1


def test_lease_files_live_under_their_own_prefix(store):
    leases.acquire(store, "run1", "a", ttl=30)
    assert store.list("leases/") == ["leases/run1.json"]


def test_lease_names_from_untrusted_ids_cant_escape(store):
    with pytest.raises(ValueError):
        leases.acquire(store, "../runs/x", "a", ttl=30)

