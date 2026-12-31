# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Polled triggers (a trigger node type with poll()): each event starts one run, whatever crashes or runs beside it, and
a question in such a run is refused. A project's own trigger reads its events from events.json; the clock is the `now`
given to Poller.tick().
"""
import json
import threading
import time

import pytest

from modulus.core.build import build_flows
from modulus.core.project import load_project
from modulus.core.serving.deployment import Deployment
from modulus.core.state.store import LocalStateStore
from modulus.core.verify import verify_project
from tests.support.fakes import ScriptedLLM, tool_call

MINUTE, DAY = 60.0, 86400.0
SECRET = "ghp_" + "a1B2" * 9

FEED = """
import json
from modulus.core.nodes import PollEvent

def poll(config, ctx):
    found = json.loads(ctx.path("events.json").read_text())
    if "wait" in found:
        ctx.next_poll(found["wait"])
    if "error" in found:
        raise RuntimeError(found["error"])
    return [PollEvent(**event) for event in found["events"]]
"""

SEND = """
def send(reply_to, message, config, ctx):
    pass
"""

ASK = """
def ask(reply_to, question, choices, wait_key, config, ctx):
    ctx.path("asked.txt").write_text(question)
"""

# A trigger that isn't polled, and holds the conversation with whoever started its runs
PUSHED = "def routes(config, ctx):\n    return []\n" + ASK

WORK = """
import time
from modulus.core.resources.human import ask_user

def run(input, config, ctx):
    if input.startswith("ask "):
        return ask_user(input[4:], ["yes", "no"])
    while input == "hang" and not ctx.stopped():
        time.sleep(0.01)
    return input
"""

TOOLS = """
from modulus.core.resources.human import NoOneToAsk, ask_user

def ask(question: str) -> str:
    \"\"\"Ask the person.\"\"\"
    return ask_user(question, ["yes", "no"])

def permit(question: str) -> str:
    \"\"\"Do something that needs approval.\"\"\"
    try:
        return ask_user(question, ["yes", "no"])
    except NoOneToAsk:
        return "not done"
"""

AGENT = """
[agent]
llm = "m"
tools = ["ask", "permit"]

[provider.local]
type = "ollama"

[llm.m]
provider = "local"
model = "scripted"

[tool.ask]
type = "function"
function = "functions/tools.ask"

[tool.permit]
type = "function"
function = "functions/tools.permit"
"""


@pytest.fixture
def root(tmp_path, monkeypatch):
    """A project whose flow goes from the polled trigger through a node to a reply."""
    files = {"modulus.toml": "", "functions/tools.py": TOOLS, "agents/helper.toml": AGENT}
    for name, kind, code in (("feed", "trigger", FEED), ("pushed", "trigger", PUSHED), ("work", "step", WORK),
                             ("outbox", "reply", SEND)):
        files[f"nodes/{name}/node.toml"] = f'[node]\nname = "{name}"\nkind = "{kind}"\n'
        files[f"nodes/{name}/node.py"] = code
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    monkeypatch.chdir(tmp_path)
    write_flow(tmp_path)
    found(tmp_path)
    return tmp_path


def write_flow(root, trigger='type = "feed"', work='type = "work"', more=""):
    (root / "flows").mkdir(exist_ok=True)
    (root / "flows/main.toml").write_text(
        f'{more}\n[node.pulls]\n{trigger}\nnext = ["work"]\n\n[node.work]\n{work}\nnext = ["outbox"]\n\n'
        f'[node.outbox]\ntype = "outbox"\n')


def found(root, *keys, message="hello", **more):
    """What the trigger finds from now on."""
    (root / "events.json").write_text(json.dumps({"events": [{"key": k, "message": message} for k in keys], **more}))


def serve(root, *responses) -> Deployment:
    """A deployment of the project, as one more process would have it."""
    project = load_project(root)
    config = project.flow_service("main")
    assert config is not None
    flows, agents, memories = build_flows(project, project.deployment_flows(config))
    if "helper" in agents:
        agents["helper"].llm = ScriptedLLM(*responses)
    return Deployment(config, flows, memories, root=root, vars=project.vars.values)


def look(deployment, now):
    deployment.poller.tick(now)
    deployment.poller.join(15)


def until(check, what):
    deadline = time.monotonic() + 15
    while not (value := check()):
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)
    return value


def runs(deployment):
    """Its runs' records, once none is running."""
    until(lambda: all(r.data["status"] != "running" for r in deployment.run_store.list()), "the runs to end")
    until(lambda: not deployment.active_runs(), "the runs to be over")
    return [r.data for r in deployment.run_store.list()]


def claims(root):
    return json.loads((root / ".modulus/polls/main/pulls.json").read_text())["events"]


def feed(deployment):
    nt = deployment.node_types.get("feed")
    assert nt is not None
    return nt.module()


def test_an_event_starts_one_run_and_its_key_never_another(root):
    found(root, "old")
    first = serve(root)
    look(first, 0 + DAY)
    assert runs(first) == []                       # the first look only remembers what is there
    found(root, "old", "new", message="text from outside")
    look(first, DAY + MINUTE)
    assert runs(first) == []                       # not asked again before `every`
    look(first, DAY + 2 * MINUTE)
    [run] = runs(first)
    assert (run["status"], run["text"], run["reply_to"]) == ("done", "text from outside", {"key": "new"})
    # Once the run is saved, the claim keeps nothing that came from outside but the key
    assert claims(root)["new"] == {"run": run["id"], "claimed": DAY + 2 * MINUTE, "seen": DAY + 2 * MINUTE}
    look(first, DAY + 4 * MINUTE)
    look(serve(root), DAY + 30 * MINUTE)           # a restart
    assert [r["id"] for r in runs(first)] == [run["id"]]
    # One to skip is saved with the reason alone, and doesn't start later either, when nothing says to skip it
    skipped = {"key": "capped", "message": "text from outside", "reply_to": {"pr": 7}, "skip": "3 runs today"}
    (root / "events.json").write_text(json.dumps({"events": [skipped]}))
    look(first, DAY + 60 * MINUTE)
    assert claims(root)["capped"] == {"skipped": "3 runs today", "seen": DAY + 60 * MINUTE}
    found(root, "capped")
    look(first, 2 * DAY)
    assert claims(root)["capped"] == {"skipped": "3 runs today", "seen": 2 * DAY}
    assert [r["id"] for r in runs(first)] == [run["id"]]


def test_two_processes_on_one_store_take_turns_and_start_an_event_once(root, monkeypatch):
    first, second = serve(root), serve(root)
    look(first, DAY)
    found(root, "a")
    go, asked = threading.Event(), []
    real = feed(first).poll

    def slow(config, ctx):
        asked.append("first")
        go.wait(15)
        return real(config, ctx)

    monkeypatch.setattr(feed(first), "poll", slow)
    monkeypatch.setattr(feed(second), "poll", lambda config, ctx: asked.append("second") or real(config, ctx))
    first.poller.tick(DAY + 2 * MINUTE)
    until(lambda: asked, "the first look")
    lease = root / ".modulus/leases/poll@main@pulls.json"
    expires = json.loads(lease.read_text())["expires"]
    first.poller.tick(DAY + 5 * MINUTE)            # one look at a time: this process keeps its lease up
    assert json.loads(lease.read_text())["expires"] > expires
    look(second, DAY + 5 * MINUTE)                 # and another finds it taken
    assert asked == ["first"]
    go.set()
    first.poller.join(15)
    look(second, DAY + 10 * MINUTE)
    assert asked == ["first", "second"] and len(runs(first)) == 1


def test_a_crash_between_claim_and_run_starts_it_later_under_the_same_id(root, monkeypatch):
    first = serve(root)
    look(first, DAY)
    found(root, "a")
    monkeypatch.setattr(first.poller, "_start", lambda *args: None)     # dies right after the claim
    look(first, DAY + 2 * MINUTE)
    claimed = claims(root)["a"]["run"]
    found(root)                                                         # and poll() doesn't return it any more
    second = serve(root)
    look(second, DAY + 11 * MINUTE)
    assert runs(second) == []
    monkeypatch.setattr(second.poller, "_update", _dies_when_confirming(second.poller))
    look(second, DAY + 13 * MINUTE)
    [run] = runs(second)
    assert run["id"] == claimed and run["text"] == "hello" and "event" in claims(root)["a"]
    # That one died after saving the run, before it could say so: the run isn't started a second time
    third = serve(root)
    look(third, DAY + 30 * MINUTE)
    assert [r["started"] for r in runs(third)] == [run["started"]] and "event" not in claims(root)["a"]


def _dies_when_confirming(poller):
    real = poller._update

    def update(node, change):
        if change.__name__ == "confirm":
            raise RuntimeError("died")
        return real(node, change)
    return update


def test_a_run_whose_record_was_pruned_does_not_start_again(root):
    deployment = serve(root)
    look(deployment, DAY)
    found(root, "a")
    look(deployment, DAY + 2 * MINUTE)
    [run] = runs(deployment)
    record = deployment.run_store.get(run["id"])
    assert record is not None
    record.remove()
    look(deployment, DAY + 60 * MINUTE)
    look(serve(root), DAY + 90 * MINUTE)
    assert runs(deployment) == []


def test_a_lost_compare_and_swap_keeps_both_writers_claims(root, monkeypatch):
    deployment = serve(root)
    look(deployment, DAY)
    found(root, "a", "b")
    real, others = LocalStateStore.put, []

    def put(self, key, data, **options):
        if key.startswith("polls/") and not others:
            # Another process, whose lease had run out, claims "a" between this one's read and its write
            others.append(key)
            state = json.loads(self.get(key).data)
            state["events"]["a"] = {"run": "theirs", "claimed": DAY, "seen": DAY}
            real(self, key, json.dumps(state).encode())
        return real(self, key, data, **options)

    monkeypatch.setattr(LocalStateStore, "put", put)
    look(deployment, DAY + 2 * MINUTE)
    assert others and [r["reply_to"] for r in runs(deployment)] == [{"key": "b"}]
    assert claims(root)["a"]["run"] == "theirs" and set(claims(root)) == {"a", "b"}


def test_a_key_is_forgotten_a_month_after_poll_last_returned_it(root):
    deployment = serve(root)
    look(deployment, DAY)
    found(root, "kept", "gone")
    look(deployment, 2 * DAY)
    assert len(runs(deployment)) == 2
    found(root, "kept")
    look(deployment, 31 * DAY)
    assert set(claims(root)) == {"kept", "gone"}
    # A look that fails forgets nothing, however late it is
    found(root, "kept", error="down")
    look(deployment, 90 * DAY)
    assert set(claims(root)) == {"kept", "gone"}
    found(root, "kept")
    look(deployment, 91 * DAY)
    assert set(claims(root)) == {"kept"} and len(runs(deployment)) == 2


def test_a_slow_poll_does_not_hold_up_a_schedule(root, monkeypatch):
    write_flow(root, more='[flow]\nsweep_every = 0.05\n\n[node.tick]\ntype = "schedule.cron"\nevery = "1h"\n'
                          'message = "on time"\nnext = ["work"]\n')
    assert verify_project(load_project(root)) == []
    deployment = serve(root)
    polling, go = threading.Event(), threading.Event()
    monkeypatch.setattr(feed(deployment), "poll", lambda config, ctx: polling.set() or go.wait(30) and [])
    deployment.start_sweeper()
    try:
        assert polling.wait(15)
        # The schedule comes due while the poll hangs
        deployment.state.put("schedules/main/tick.json", json.dumps({"last": 0}).encode())
        until(lambda: [r for r in deployment.run_store.list() if r.data["text"] == "on time"], "the schedule")
        assert not go.is_set()
    finally:
        go.set()
        deployment.stop_sweeper()
        deployment.poller.join(15)
    runs(deployment)


def test_a_failing_poll_is_said_once_without_secrets_and_waits_as_long_as_it_asks(root, capfd):
    deployment = serve(root)
    look(deployment, DAY)
    found(root, "a", error=f"rate limited for {SECRET}", wait=30 * MINUTE)
    look(deployment, DAY + 2 * MINUTE)
    said = capfd.readouterr().err
    assert "trigger 'pulls'" in said and "rate limited" in said and SECRET not in said
    found(root, "a", error="still down")
    look(deployment, DAY + 31 * MINUTE)            # too early: this look doesn't happen
    found(root, "b", error="still down")
    look(deployment, DAY + 32 * MINUTE)
    assert capfd.readouterr().err == ""
    found(root, "a")
    look(deployment, DAY + 33 * MINUTE)            # a failed look keeps its distance too
    assert runs(deployment) == []
    look(deployment, DAY + 34 * MINUTE)
    assert len(runs(deployment)) == 1
    found(root, error="down again")
    look(deployment, DAY + 36 * MINUTE)
    assert "down again" in capfd.readouterr().err


@pytest.mark.parametrize("asks", ["node", "ask", "permit", "reporter fails"])
def test_a_question_in_a_polled_run_is_refused_and_recorded_and_the_run_ends(root, monkeypatch, asks):
    question = f"Use {SECRET}? " + "x" * 5000
    (root / "nodes/outbox/node.py").write_text(SEND + ASK)      # a node further down that could ask
    if asks != "node":
        write_flow(root, work='agent = "helper"')
    tool = "ask" if asks == "reporter fails" else asks
    deployment = serve(root, tool_call(tool, question=question), "Went on without")
    if asks == "reporter fails":
        monkeypatch.setattr(deployment, "_record_refused", lambda event, question: 1 / 0)
    look(deployment, DAY)
    found(root, "a", message=f"ask {question}" if asks == "node" else "go")
    look(deployment, DAY + 2 * MINUTE)
    [run] = runs(deployment)
    # A node fails on it; an agent hears it from the tool and goes on. Neither waits, and the reply isn't asked
    assert run["status"] == ("failed" if asks == "node" else "done") and not run.get("wait")
    assert not (root / "asked.txt").exists()
    if asks == "node":
        assert "no one can answer" in run["error"]
    else:
        assert run["trace"][0]["output"] == "Went on without"
        heard = json.dumps(run["trace"])
        assert ("not done" if asks == "permit" else "no one can answer") in heard and "ZeroDivision" not in heard
    if asks != "reporter fails":
        [refused] = run["refused"]
        assert refused["step"] == "work" and refused["question"].startswith("Use <redacted")
        assert SECRET not in refused["question"] and len(refused["question"]) == 1000


def test_a_trigger_that_is_not_polled_asks_and_refuses_as_before(root):
    write_flow(root, trigger='type = "pushed"\nport = 8766')
    deployment = serve(root)
    assert deployment.serves_http and deployment.scheduled_nodes() == []
    ctx = deployment._source_context(deployment.config.nodes["pulls"])
    ctx.start_run("ask Paint it?", reply_to={"chat": 1})
    [run] = runs(deployment)
    assert run["status"] == "waiting" and run["wait"]["question"] == "Paint it?" and "refused" not in run
    assert (root / "asked.txt").read_text() == "Paint it?"
    # A run without a reply_to (a schedule's) can't ask: it's refused, as before, without the record of a polled one
    ctx.start_run("ask Again?")
    failed = until(lambda: [r for r in runs(deployment) if r["status"] == "failed"], "the second run")
    assert "no one can answer" in failed[0]["error"] and "refused" not in failed[0]


def test_a_run_over_max_minutes_is_stopped_and_says_why(root):
    write_flow(root, trigger='type = "feed"\nmax_minutes = 10')
    deployment = serve(root)
    now = time.time()
    look(deployment, now)
    found(root, "a", message="hang")
    look(deployment, now + 2 * MINUTE)
    [event] = until(lambda: [e for e in deployment.active_runs() if e.began], "the run to begin")
    began = event.began or 0.0
    deployment.poller.tick(began + 9 * MINUTE)
    assert not event.cancel.is_set()
    deployment.poller.tick(began + 10 * MINUTE + 1)
    deployment.poller.join(15)
    [run] = runs(deployment)
    assert run["status"] == "paused" and run["error"] == "Stopped: it ran longer than max_minutes = 10"


def test_verify_checks_a_polled_triggers_settings(root):
    write_flow(root, trigger='type = "feed"\nevery = "5m"\nat_start = true\nmax_minutes = 10')
    assert verify_project(load_project(root)) == []            # needs no port, and its type lists none of these
    deployment = serve(root)
    assert not deployment.serves_http and [n.name for n in deployment.scheduled_nodes()] == ["pulls"]
    for setting, problem in (('every = "10s"', "the shortest interval is one minute"), ("every = 5", "invalid 'every'"),
                             ("max_minutes = 0", "invalid 'max_minutes'"), ('at_start = "yes"', "invalid 'at_start'"),
                             ('evry = "5m"', "'evry' isn't a setting")):
        write_flow(root, trigger=f'type = "feed"\n{setting}')
        problems = verify_project(load_project(root))
        assert len(problems) == 1 and "'pulls'" in problems[0] and problem in problems[0], (setting, problems)
    write_flow(root)
    (root / "nodes/feed/node.py").write_text(FEED + "\n\ndef due(config, last, now):\n    return False\n")
    assert any("defines poll() and due()" in p for p in verify_project(load_project(root)))
    # Code that can't be loaded, or isn't there, is a problem in the list and not an exception
    write_flow(root, trigger='type = "feed"\nevery = "5m"')
    (root / "nodes/feed/node.py").unlink()
    assert any("no node.py" in p for p in verify_project(load_project(root)))
    (root / "nodes/feed/node.toml").write_text('[node]\nname = "feed"\nkind = "trigger"\nentry = "main.py:run"\n')
    (root / "nodes/feed/main.py").write_text("import nothing_like_this\n")
    problems = verify_project(load_project(root))
    assert len(problems) == 1 and "nothing_like_this" in problems[0]
