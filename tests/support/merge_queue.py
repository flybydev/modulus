# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Merges that wait for each other in the queue."""
import json
import os
import threading

import pytest

from modulus.core.git import merge_queue
from modulus.core.git.merge_queue import QueuedMerge
from modulus.core.runs import RunStore
from modulus.core.sessions import reports
from modulus.core.sessions.bus import live_dir, with_session_context
from tests.support.coding_flow import request_change
from tests.support.sessions import BOSS, WORKER
from tests.support.waiting import wait_until


class Ahead:
    """Another merge into the repository, first in the queue until it's let go."""

    def __init__(self, repo):
        self.go = threading.Event()
        self.merge = QueuedMerge(str(repo), "modulus/other", "/nowhere", self._land, lambda _outcome: None)
        ready = threading.Event()
        ready.set()
        self.merge.start(ready)

    def _land(self, stopped):
        while not self.go.wait(0.02) and not stopped():
            pass
        return {"merged": True}, ""


def told(count=1):
    """The texts of the coordinator's reports, once `count` are there."""
    def there():
        found = reports.pending(BOSS)
        return found if len(found) >= count else None
    return [report.text for report in wait_until(there)]


def session_entry(session_id, **more):
    folder = live_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session_id}.json").write_text(json.dumps({"session_id": session_id, "pid": os.getpid(), **more}))


@pytest.fixture
def merging_worker(healthy, tmp_path):
    """Requests of a session that reports to BOSS, one run record each: `worker(flow, "r1", text)`."""
    session_entry(WORKER, reports_to=BOSS)
    store = RunStore(tmp_path, "code")

    def run(flow, run_id, text, **options):
        with with_session_context(WORKER, 1, str(healthy)):
            return request_change(flow, store, run_id, text, session=WORKER, **options)
    run.store = store
    return run


@pytest.fixture
def quick_merge_queue(monkeypatch):
    monkeypatch.setattr(merge_queue, "POLL", 0.02)
    yield
    merge_queue.close()
