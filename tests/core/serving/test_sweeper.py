# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What a deployment looks after by itself every few seconds: the runs that wait for a lock or for the month's budget (here),
schedules (test_schedule.py) and polled triggers (test_polling.py).
"""
import threading

import pytest

from modulus.core import budget
from modulus.core.runs import RunStore
from modulus.core.state import leases, locks
from tests.support.deployments import deployment_with
from tests.support.projects import agents
from tests.support.waiting import wait_until


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    """A deployment that notes which runs it would carry on with, in `resumed`, rather than running them."""
    made = deployment_with(agents(a=[]), tmp_path, '[node.a]\nagent = "a"')
    made.resumed = []
    monkeypatch.setattr(made, "push", lambda *args, event, **more: made.resumed.append(event.id))
    return made


def waiting_run(deployment, run_id, **wait):
    record = deployment.run_store.create(run_id, "chat", "go", None)
    record.set(status="waiting", wait=wait)
    if "lock" in wait:
        locks.enqueue(deployment.state, "door", run_id)
    return record


@pytest.mark.parametrize("ahead, next_one_runs", [
    ("removed", True), ("stopped", True), ("waits for another lock", True), ("claimed elsewhere", True),
    ("running", False)])
def test_a_lock_goes_to_the_first_run_in_the_queue_that_still_waits_for_it(deployment, monkeypatch, ahead, next_one_runs):
    first = waiting_run(deployment, "first", kind="lock", lock="door")
    waiting_run(deployment, "second", kind="lock", lock="door")
    if ahead == "removed":
        first.remove()
    elif ahead == "stopped":
        first.set(status="paused", wait=None)
    elif ahead == "waits for another lock":
        first.set(wait={"kind": "lock", "lock": "window"})
    elif ahead == "running":
        first.set(status="running", wait=None)
    else:
        claim = RunStore.claim_lock_wait
        monkeypatch.setattr(RunStore, "claim_lock_wait",
                            lambda store, run, lock: None if run == "first" else claim(store, run, lock))
    assert deployment.sweeper.sweep() == (["second"] if next_one_runs else [])
    wait_until(lambda: deployment.resumed == (["second"] if next_one_runs else []))
    assert locks.peek_queue(deployment.state, "door") == ([] if next_one_runs else ["first", "second"])
    assert leases.holder(deployment.state, "lock-door") == ("second" if next_one_runs else None)


def test_runs_wait_for_the_budget_until_the_month_has_room(deployment, tmp_path):
    waiting_run(deployment, "r1", kind="budget")
    budget.record_charge(deployment.state, "earlier", 3.0)
    settings = tmp_path / "modulus.toml"
    settings.write_text("[budget]\nmonthly = 2.0\n")
    assert deployment.sweeper.sweep() == [] and deployment.run_store.get("r1").status == "waiting"
    settings.write_text("[budget]\nmonthly = 5.0\n")
    assert deployment.sweeper.sweep() == ["r1"]
    wait_until(lambda: deployment.resumed == ["r1"])


def test_schedules_shorten_a_long_interval(deployment, monkeypatch):
    deployment.sweeper.every = 300.0
    assert deployment.sweeper.interval == 300.0
    monkeypatch.setattr(deployment, "scheduled_nodes", lambda: ["tick"])
    assert deployment.sweeper.interval == 30.0


def test_the_sweeper_looks_at_once_and_goes_on_after_a_look_that_fails(deployment, monkeypatch, capsys):
    looks, enough = [], threading.Event()

    def look():
        looks.append(threading.current_thread().name)
        if len(looks) == 4:
            enough.set()
        raise RuntimeError(f"look {len(looks)} failed")
    sweeper = deployment.sweeper
    monkeypatch.setattr(sweeper, "sweep", look)
    sweeper.every = 0.05
    try:
        sweeper.start()
        assert looks[0] == threading.current_thread().name      # before whoever started it goes on
        sweeper.start()
        assert [t.name for t in threading.enumerate()].count("modulus-sweep-d") == 1 and sweeper.running
        assert enough.wait(10)
    finally:
        sweeper.stop()
    assert not sweeper.running
    said = capsys.readouterr().err
    assert "initial sweep failed: look 1 failed" in said and "warning: sweep failed: look 3 failed" in said
