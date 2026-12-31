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

SOURCE_TOML = """
[node]
name = "inbox"
kind = "trigger"
version = "0.1.0"
description = "Starts runs over HTTP"
"""

SOURCE_PY = """
def routes(config, ctx):
    def post(request):
        body = request.json()
        return {"accepted": ctx.start_run(body["text"], reply_to={"chat": body["text"]})}

    def runs(request):
        return {"runs": ctx.runs()}

    return [("POST", "/messages", post), ("GET", "/runs", runs)]


import json
def _write(ctx, entry):
    with open(ctx.path("outbox.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")

def failed(reply_to, error, config, ctx):
    _write(ctx, {"kind": "failed", "reply_to": reply_to, "error": error})
"""

SINK_TOML = """
[node]
name = "outbox"
kind = "reply"
version = "0.1.0"
description = "Writes what it gets to outbox.jsonl"
"""

SINK_PY = """
import json


def _write(ctx, entry):
    with open(ctx.path("outbox.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")


def send(reply_to, message, config, ctx):
    _write(ctx, {"kind": "send", "reply_to": reply_to, "message": message})

"""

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


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.lstrip("\n"))


def _project(root: Path, sweep: float = 3600) -> Path:
    _write(root, {
        "modulus.toml": "[vars]\n",
        "nodes/inbox/node.toml": SOURCE_TOML, "nodes/inbox/node.py": SOURCE_PY,
        "nodes/outbox/node.toml": SINK_TOML, "nodes/outbox/node.py": SINK_PY,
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


def _lines(root: Path, name: str) -> list[dict]:
    path = root / name
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _wait_for(check, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


def _start(client, text: str) -> str:
    return client.post("/hooks/inbox/messages", json={"text": text}).json()["accepted"]


def _intervals(root: Path) -> list[tuple[str, float, float]]:
    steps = _lines(root, "steps.jsonl")
    starts = {e["run"]: e["t"] for e in steps if e["what"] == "start"}
    ends = {e["run"]: e["t"] for e in steps if e["what"] == "end"}
    return sorted((run, starts[run], ends[run]) for run in starts if run in ends)


def test_locked_steps_run_one_at_a_time_in_arrival_order(project):
    _, client = _serve(project)
    names = [f"r{i}" for i in range(4)]
    for name in names:
        _start(client, name)
        time.sleep(0.05)
    _wait_for(lambda: len([e for e in _lines(project, "outbox.jsonl") if e["kind"] == "send"]) == 4)
    spans = sorted(_intervals(project), key=lambda s: s[1])
    for (_, _, end), (_, start, _) in zip(spans, spans[1:]):
        assert start >= end, f"locked steps overlapped: {spans}"
    prepared = [e["run"] for e in _lines(project, "steps.jsonl") if e["what"] == "prep"]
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

    _wait_for(waiting_without_threads)
    _wait_for(lambda: len([e for e in _lines(project, "outbox.jsonl") if e["kind"] == "send"]) == 3)


def test_a_failed_locked_step_releases_the_lock(project):
    _, client = _serve(project)
    _start(client, "fail-1")
    time.sleep(0.05)
    _start(client, "ok-2")
    def both():
        done = [e for e in _lines(project, "outbox.jsonl") if e["kind"] in ("send", "failed")]
        return done if len(done) >= 2 else None
    outbox = _wait_for(both)
    kinds = {e["reply_to"]["chat"]: e["kind"] for e in outbox}
    assert kinds == {"fail-1": "failed", "ok-2": "send"}


def test_a_lock_left_by_a_dead_holder_is_taken_after_it_expires(project):
    deployment, client = _serve(project)
    store = LocalStateStore(project / ".modulus")
    assert leases.acquire(store, "lock-release", "ghost", ttl=1) is not None
    run_id = _start(client, "late")
    _wait_for(lambda: RunStore(project, "main").get(run_id).status == "waiting")
    time.sleep(1.2)
    # A sweep (what `modulus run` does on start and every sweep_every seconds) finds the expired lock
    deployment.sweep()
    sent = _wait_for(lambda: [e for e in _lines(project, "outbox.jsonl") if e["kind"] == "send"])
    assert sent[0]["message"] == "late released"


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
        sent = _wait_for(lambda: [e for e in _lines(root, "outbox.jsonl") if e["kind"] == "send"], timeout=10)
    assert sent[0]["message"] == "late released"


def test_a_run_waiting_for_a_lock_survives_a_restart(project):
    first, client = _serve(project)
    store = LocalStateStore(project / ".modulus")
    leases.acquire(store, "lock-release", "ghost", ttl=1)
    run_id = _start(client, "late")
    _wait_for(lambda: RunStore(project, "main").get(run_id).status == "waiting")
    time.sleep(1.2)
    second, _ = _serve(project)
    second.sweep()
    sent = _wait_for(lambda: [e for e in _lines(project, "outbox.jsonl") if e["kind"] == "send"])
    assert sent[0]["message"] == "late released"


def test_a_lock_name_is_checked(project):
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    text = (project / "flows/ship.toml").read_text().replace('lock = "release"', 'lock = "../x"')
    (project / "flows/ship.toml").write_text(text)
    problems = verify_project(load_project(project))
    assert any("lock" in p and "../x" in p for p in problems), problems
