# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Named locks on flow steps: `lock = "<name>"` makes a step run in one run at a time, across every run
of the deployment, in the order the runs reached it. A run that finds the lock taken waits without a
thread (status "waiting") and is resumed when the lock is released, or by a sweep when a holder that
died lets its lease expire. Acceptance tests with function steps (no models).
"""
import json
import time
from pathlib import Path

import pytest

from modulus.core.runs import RunStore
from modulus.core.serving.live import LiveDeployment
from modulus.core.state import leases
from modulus.core.state.store import LocalStateStore
from tests.support.channel import CHANNEL, outbox
from tests.support.projects import write_files
from tests.support.waiting import wait_until

STEPS_PY = """
import json
import time


def _log(ctx, entry):
    with open(ctx.path("steps.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")


def prep(text, ctx):
    _log(ctx, {"run": text, "what": "prep", "t": time.time()})
    return text


def release(text, ctx):
    _log(ctx, {"run": text, "what": "start", "t": time.time()})
    time.sleep(0.3)
    if text.startswith("fail"):
        _log(ctx, {"run": text, "what": "end", "t": time.time()})
        raise RuntimeError("release failed")
    _log(ctx, {"run": text, "what": "end", "t": time.time()})
    return text + " released"
"""

FLOW_TOML = """
[flow]
start = "prep"

[node.prep]
type = "function"
function = "functions/steps.prep"
next = ["release"]

[node.release]
type = "function"
function = "functions/steps.release"
lock = "release"
"""

MAIN_FLOW_TOML = """
[flow]
sweep_every = {sweep}

[node.inbox]
type = "inbox"
port = 8767
next = ["ship"]

[node.ship]
flow = "ship"
next = ["outbox"]

[node.outbox]
type = "outbox"
"""


def _project(root: Path, sweep: float = 3600) -> Path:
    write_files(root, {
        "modulus.toml": "[vars]\n",
        **CHANNEL,
        "functions/steps.py": STEPS_PY,
        "flows/ship.toml": FLOW_TOML,
        "flows/main.toml": MAIN_FLOW_TOML.replace("{sweep}", str(sweep)),
    })
    return root


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return _project(tmp_path)


def _serve(root: Path):
    from fastapi.testclient import TestClient

    from modulus.core.serving.fastapi_runtime import build_app
    live = LiveDeployment("main", root=root)
    deployment = live.start()
    return deployment, TestClient(build_app(live))


def _steps(root: Path) -> list[dict]:
    return [json.loads(line) for line in (root / "steps.jsonl").read_text().splitlines()]


def _start(client, text: str) -> str:
    return client.post("/hooks/inbox/messages", json={"text": text}).json()["accepted"]


def _intervals(root: Path) -> list[tuple[str, float, float]]:
    steps = _steps(root)
    starts = {e["run"]: e["t"] for e in steps if e["what"] == "start"}
    ends = {e["run"]: e["t"] for e in steps if e["what"] == "end"}
    return sorted((run, starts[run], ends[run]) for run in starts if run in ends)


def test_locked_steps_run_one_at_a_time_in_arrival_order(project):
    _, client = _serve(project)
    names = [f"r{i}" for i in range(4)]
    for name in names:
        _start(client, name)
        time.sleep(0.05)
    wait_until(lambda: len(outbox(project, "send")) == 4)
    spans = sorted(_intervals(project), key=lambda s: s[1])
    for (_, _, end), (_, start, _) in zip(spans, spans[1:]):
        assert start >= end, f"locked steps overlapped: {spans}"
    prepared = [e["run"] for e in _steps(project) if e["what"] == "prep"]
    assert [s[0] for s in spans] == prepared


def test_a_run_waiting_for_a_lock_has_no_thread(project):
    deployment, client = _serve(project)
    for name in ("a", "b", "c"):
        _start(client, name)
    def waiting_ids():
        return {r["id"] for r in client.get("/hooks/inbox/runs").json()["runs"] if r["status"] == "waiting"}

    # Runs move between waiting and running while this looks, so judge only runs seen waiting both
    # before and after the active runs are read; a waiting run that kept a thread never passes.
    def waiting_without_threads():
        before = waiting_ids()
        active = {e.id for e in deployment.active_runs()}
        steady = before & waiting_ids()
        return steady if steady and not steady & active else None

    wait_until(waiting_without_threads)
    wait_until(lambda: len(outbox(project, "send")) == 3)


def test_a_failed_locked_step_releases_the_lock(project):
    _, client = _serve(project)
    _start(client, "fail-1")
    time.sleep(0.05)
    _start(client, "ok-2")
    def both():
        done = outbox(project, "send") + outbox(project, "failed")
        return done if len(done) >= 2 else None
    kinds = {e["reply_to"]["chat"]: e["kind"] for e in wait_until(both)}
    assert kinds == {"fail-1": "failed", "ok-2": "send"}


def test_a_lock_released_as_the_run_starts_to_wait_isnt_missed(project, monkeypatch):
    # Whoever held it looked for waiting runs before this one was saved as waiting, so it looks by itself
    acquire, tries = leases.acquire, []

    def just_missed(store, name, *args, **more):
        if name == "lock-release":
            tries.append(name)
            if len(tries) <= 2:            # a step tries before it joins the queue, and once more after
                return None
        return acquire(store, name, *args, **more)
    monkeypatch.setattr(leases, "acquire", just_missed)
    _, client = _serve(project)
    _start(client, "late")
    [sent] = wait_until(lambda: outbox(project, "send"), "the run to go on", timeout=10)
    assert sent["message"] == "late released"


def test_a_lock_a_resumed_run_no_longer_needs_is_free_again(project):
    deployment, _ = _serve(project)
    lease = leases.acquire(deployment.state, "lock-door", "run1", ttl=60)
    assert lease is not None
    deployment.push("inbox", "hello", _preacquired_leases={"door": lease})
    assert leases.holder(deployment.state, "lock-door") is None


def test_the_deployment_sweeps_by_itself_every_sweep_every_seconds(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = _project(tmp_path, sweep=0.2)
    store = LocalStateStore(root / ".modulus")
    assert leases.acquire(store, "lock-release", "ghost", ttl=1) is not None
    from fastapi.testclient import TestClient

    from modulus.core.serving.fastapi_runtime import build_app
    live = LiveDeployment("main", root=root)
    live.start()
    # Entering the client runs the app's start-up, which starts the deployment's sweeper
    with TestClient(build_app(live)) as client:
        _start(client, "late")
        sent = wait_until(lambda: outbox(root, "send"), timeout=10)
    assert sent[0]["message"] == "late released"


def test_a_run_waiting_for_a_dead_holders_lock_takes_it_after_a_restart_once_it_expired(project):
    first, client = _serve(project)
    store = LocalStateStore(project / ".modulus")
    assert leases.acquire(store, "lock-release", "ghost", ttl=1) is not None
    run_id = _start(client, "late")
    wait_until(lambda: RunStore(project, "main").get(run_id).status == "waiting")
    time.sleep(1.2)
    second, _ = _serve(project)
    # A sweep (what `modulus run` does on start and every sweep_every seconds) finds the expired lock
    second.sweep()
    sent = wait_until(lambda: outbox(project, "send"))
    assert sent[0]["message"] == "late released"


def test_a_lock_name_is_checked(project):
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    text = (project / "flows/ship.toml").read_text().replace('lock = "release"', 'lock = "../x"')
    (project / "flows/ship.toml").write_text(text)
    problems = verify_project(load_project(project))
    assert any("lock" in p and "../x" in p for p in problems), problems
