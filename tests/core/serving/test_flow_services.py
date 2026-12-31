# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A flow with triggers runs as a service: `modulus run <flow>` serves its triggers, each HTTP trigger
on its own port (triggers with the same port share a server). A trigger starts runs and owns the
conversation with whoever started one (questions, progress, failures); reply nodes are ordinary
nodes in the flow, reached by edges and routes, and send the result where they publish.
"""
import time
from pathlib import Path

import pytest

from modulus.core.runs import RunStore
from modulus.core.serving.live import LiveDeployment
from tests.support.projects import edit_file, outbox, write_files
from tests.support.waiting import wait_until

TRIGGER_TOML = """
[node]
name = "inbox"
kind = "trigger"
version = "0.1.0"
description = "Takes messages over HTTP"
entry = "node.py:routes"

[[field]]
key = "token"
kind = "string"

[[field]]
key = "port"
kind = "number"
"""

TRIGGER_PY = """
import json

from modulus.core.nodes import HttpResponse


def _write(ctx, entry):
    with open(ctx.path("outbox.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")


def routes(config, ctx):
    def post(request):
        if request.headers.get("x-token") != config["token"]:
            return HttpResponse(401, "bad token")
        body = request.json()
        return {"accepted": ctx.start_run(body["text"], reply_to={"chat": body["chat"]})}

    def answer(request):
        body = request.json()
        return {"resumed": ctx.resume_waiting(body["wait_key"], body["answer"])}

    def runs(request):
        return {"runs": ctx.runs()}

    return [("POST", "/messages", post), ("POST", "/answer", answer), ("GET", "/runs", runs)]


def progress(reply_to, event, config, ctx):
    if event.get("event") == "step":
        _write(ctx, {"kind": "progress", "by": "trigger", "reply_to": reply_to, "step": event.get("step")})


def failed(reply_to, error, config, ctx):
    _write(ctx, {"kind": "failed", "reply_to": reply_to, "error": error})


def ask(reply_to, question, choices, wait_key, config, ctx):
    _write(ctx, {"kind": "ask", "reply_to": reply_to, "question": question, "choices": choices,
                 "wait_key": wait_key})
"""

REPLY_TOML = """
[node]
name = "outbox"
kind = "reply"
version = "0.1.0"
description = "Writes what it gets to outbox.jsonl"
entry = "node.py:send"

[[field]]
key = "label"
kind = "string"
default = ""
"""

REPLY_PY = """
import json


def _write(ctx, entry):
    with open(ctx.path("outbox.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")


def send(reply_to, message, config, ctx):
    _write(ctx, {"kind": "send", "label": config["label"], "reply_to": reply_to, "message": message})

"""

STEPS_PY = """
import time

from modulus.core.reply import current_reply_to
from modulus.core.resources.human import ask_user


def shout(text, ctx):
    if text.startswith("slow"):
        time.sleep(0.8)
    flag = ctx.path("fail-once")
    if text == "fail" and flag.exists():
        flag.unlink()
        raise RuntimeError("asked to fail")
    if text.startswith("who"):
        # Steps (and agent tools) can see where the run's answer goes
        return text + " for " + (current_reply_to() or {}).get("chat", "nobody")
    if text.startswith("boom"):
        raise RuntimeError("it broke")
    if text.startswith("ask"):
        colour = ask_user("Which colour?", ["red", "blue"])
        return f"{colour.upper()}!"
    return text.upper()


def whisper(text):
    return text.lower()
"""

FLOW_TOML = """
[flow]
description = "Shout what comes in, and send it out loud or quiet"

[node.inbox]
type = "inbox"
token = "@var:INBOX_TOKEN"
port = 8801
next = ["shout"]

[node.shout]
type = "function"
function = "functions/steps.shout"
next = [
    { to = "loud", if = { contains = "!" } },
    { to = "quiet", else = true },
]

[node.loud]
type = "outbox"
label = "loud"

[node.quiet]
type = "outbox"
label = "quiet"
"""

PLAIN_TOML = """
[node.shout]
type = "function"
function = "functions/steps.shout"
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    write_files(tmp_path, {
        "modulus.toml": '[vars]\nINBOX_TOKEN = "abc"\n',
        "nodes/inbox/node.toml": TRIGGER_TOML, "nodes/inbox/node.py": TRIGGER_PY,
        "nodes/outbox/node.toml": REPLY_TOML, "nodes/outbox/node.py": REPLY_PY,
        "functions/steps.py": STEPS_PY,
        "flows/shout.toml": FLOW_TOML,
        "flows/plain.toml": PLAIN_TOML,
    })
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _client(live, port=8801):
    from fastapi.testclient import TestClient

    from modulus.core.serving.fastapi_runtime import build_app
    return TestClient(build_app(live, port=port))


@pytest.fixture
def served(project):
    live = LiveDeployment("shout", root=project)
    live.start()
    return live, _client(live)


def _of(root: Path, kind: str) -> list[dict]:
    return [e for e in outbox(root) if e["kind"] == kind]


def _post(client, text, chat="c1", token="abc"):
    return client.post("/hooks/inbox/messages", json={"text": text, "chat": chat}, headers={"x-token": token})


# ----------------------------
# Triggers and replies
# ----------------------------

def test_a_trigger_starts_a_run_and_the_chosen_reply_sends_the_answer(served, project):
    _, client = served
    response = _post(client, "hi!")
    assert response.status_code == 200 and response.json()["accepted"]
    sent = wait_until(lambda: _of(project, "send"))
    assert sent == [{"kind": "send", "label": "loud", "reply_to": {"chat": "c1"}, "message": "HI!"}]


def test_another_answer_takes_the_other_route(served, project):
    _, client = served
    _post(client, "hi")
    sent = wait_until(lambda: _of(project, "send"))
    assert [(e["label"], e["message"]) for e in sent] == [("quiet", "HI")]


def test_every_reply_reached_sends(project):
    edit_file(project, "flows/shout.toml", """next = [
    { to = "loud", if = { contains = "!" } },
    { to = "quiet", else = true },
]""", 'next = ["loud", "quiet"]')
    live = LiveDeployment("shout", root=project)
    live.start()
    _post(_client(live), "hi")
    sent = wait_until(lambda: (lambda s: s if len(s) == 2 else None)(_of(project, "send")))
    assert sorted(e["label"] for e in sent) == ["loud", "quiet"]


def test_the_trigger_checks_its_own_settings(served):
    _, client = served
    assert _post(client, "hi", token="wrong").status_code == 401


def test_progress_goes_to_the_trigger_not_the_replies(served, project):
    _, client = served
    _post(client, "hi!")
    wait_until(lambda: _of(project, "send"))
    progress = _of(project, "progress")
    assert progress and all(e["by"] == "trigger" for e in progress)
    assert "shout" in [e["step"] for e in progress]
    assert all(e["reply_to"] == {"chat": "c1"} for e in progress)


def test_what_a_background_helper_does_isnt_progress_for_the_trigger(served, project, monkeypatch):
    from modulus.core.resources.flow import Flow

    run = Flow.run

    def with_a_helper(self, *args, on_event=None, **kwargs):
        on_event({"event": "step", "step": "inner", "helper": "h1", "in_background": True})
        return run(self, *args, on_event=on_event, **kwargs)

    monkeypatch.setattr(Flow, "run", with_a_helper)
    _, client = served
    _post(client, "hi!")
    wait_until(lambda: _of(project, "send"))
    steps = [e["step"] for e in _of(project, "progress")]
    assert "shout" in steps and "inner" not in steps


def test_a_failed_run_is_told_to_the_trigger_and_nothing_is_sent(served, project):
    _, client = served
    _post(client, "boom")
    failed = wait_until(lambda: _of(project, "failed"))
    assert "it broke" in failed[0]["error"] and failed[0]["reply_to"] == {"chat": "c1"}
    assert _of(project, "send") == []


def test_a_run_stopped_before_its_turn_is_told_to_the_trigger(project):
    edit_file(project, "flows/shout.toml", "[flow]\n", "[flow]\none_at_a_time = true\n")
    live = LiveDeployment("shout", root=project)
    live.start()
    with live.deployment.locks.get(None):          # another request's turn
        run_id = _post(_client(live), "hi").json()["accepted"]
        wait_until(lambda: [e.id for e in live.deployment.active_runs()] == [run_id])
        assert live.deployment.stop(run_id) == [run_id]
        [told] = wait_until(lambda: _of(project, "failed"), "the trigger to be told", timeout=10)
    assert told["error"] == "Stopped before it started" and told["reply_to"] == {"chat": "c1"}
    assert _of(project, "send") == []


def test_the_trigger_asks_the_question_and_the_answer_resumes_the_run(served, project):
    _, client = served
    run_id = _post(client, "ask me").json()["accepted"]
    asked = wait_until(lambda: _of(project, "ask"))[0]
    assert asked["question"] == "Which colour?" and asked["choices"] == ["red", "blue"]
    assert asked["reply_to"] == {"chat": "c1"}
    wait_until(lambda: RunStore(project, "shout").get(run_id).status == "waiting")
    assert client.post("/hooks/inbox/answer", json={"wait_key": asked["wait_key"], "answer": "red"}).status_code == 200
    sent = wait_until(lambda: _of(project, "send"))
    assert [(e["label"], e["message"]) for e in sent] == [("loud", "RED!")]


def test_runs_are_recorded_under_the_flow_with_their_trigger(served, project):
    _, client = served
    run_id = _post(client, "hi").json()["accepted"]
    wait_until(lambda: _of(project, "send"))
    wait_until(lambda: RunStore(project, "shout").get(run_id).status == "done")
    runs = client.get("/hooks/inbox/runs").json()["runs"]
    assert [(r["id"], r["node"], r["reply_to"]) for r in runs] == [(run_id, "inbox", {"chat": "c1"})]


# ----------------------------
# Ports
# ----------------------------

def _second_trigger(project, port):
    edit_file(project, "flows/shout.toml", "[node.shout]",
          f'[node.other]\ntype = "inbox"\ntoken = "xyz"\nport = {port}\nnext = ["shout"]\n\n[node.shout]')


def test_triggers_on_different_ports_are_served_apart(project):
    _second_trigger(project, 8802)
    live = LiveDeployment("shout", root=project)
    live.start()
    assert live.ports() == {8801: ["inbox"], 8802: ["other"]}
    first, second = _client(live, 8801), _client(live, 8802)
    assert second.post("/hooks/inbox/messages", json={"text": "x", "chat": "c"}, headers={"x-token": "abc"}).status_code == 404
    assert second.post("/hooks/other/messages", json={"text": "hi", "chat": "c2"}, headers={"x-token": "xyz"}).status_code == 200
    sent = wait_until(lambda: _of(project, "send"))
    assert sent[0]["reply_to"] == {"chat": "c2"} and sent[0]["message"] == "HI"
    assert first.post("/hooks/other/messages", json={"text": "x", "chat": "c"}, headers={"x-token": "xyz"}).status_code == 404


def test_triggers_on_the_same_port_share_a_server(project):
    _second_trigger(project, 8801)
    live = LiveDeployment("shout", root=project)
    live.start()
    assert live.ports() == {8801: ["inbox", "other"]}
    client = _client(live, 8801)
    assert client.post("/hooks/other/messages", json={"text": "hi", "chat": "c2"}, headers={"x-token": "xyz"}).status_code == 200
    assert _post(client, "yo").status_code == 200
    wait_until(lambda: (lambda s: s if len(s) == 2 else None)(_of(project, "send")))


def test_an_http_trigger_needs_a_port(project):
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    edit_file(project, "flows/shout.toml", "port = 8801\n", "")
    problems = verify_project(load_project(project))
    assert any("flows/shout.toml" in p and "Node 'inbox'" in p and "port" in p for p in problems), problems


# ----------------------------
# Live reload
# ----------------------------

def test_reload_picks_up_a_changed_flow(served, project):
    live, client = served
    edit_file(project, "flows/shout.toml", "functions/steps.shout", "functions/steps.whisper")
    result = live.reload()
    assert result["ok"] and "flows/shout.toml" in result["changed"], result
    _post(client, "Hi There")
    sent = wait_until(lambda: _of(project, "send"))
    assert [(e["label"], e["message"]) for e in sent] == [("quiet", "hi there")]


def test_reload_picks_up_a_reinstalled_pack_node(project):
    write_files(project, {"packs/kit/pack.toml": '[pack]\nname = "kit"\nversion = "0.1.0"\n',
                     "packs/kit/nodes/outbox/node.toml": REPLY_TOML, "packs/kit/nodes/outbox/node.py": REPLY_PY})
    edit_file(project, "flows/shout.toml", '[node.quiet]\ntype = "outbox"', '[node.quiet]\ntype = "kit.outbox"')
    live = LiveDeployment("shout", root=project)
    live.start()
    edit_file(project, "packs/kit/nodes/outbox/node.py", '"kind": "send"', '"kind": "send", "version": 2')
    result = live.reload()
    assert result["ok"] and "packs/kit/nodes/outbox/node.py" in result["changed"], result
    _post(_client(live), "hi")
    assert wait_until(lambda: _of(project, "send"))[0].get("version") == 2


# ----------------------------
# modulus run
# ----------------------------

def test_one_request_with_p_skips_triggers_and_replies(project, capsys):
    from modulus.cli.commands.run import run
    assert run("shout", prompt="hi!", pull=False) is True
    assert capsys.readouterr().out.strip() == "HI!"
    assert outbox(project) == []


def test_a_flow_without_triggers_answers_one_request(project, capsys):
    from modulus.cli.commands.run import run
    assert run("plain", prompt="hello", pull=False) is True
    assert capsys.readouterr().out.strip() == "HELLO"


def test_a_flow_without_triggers_cant_be_served(project, capsys):
    from modulus.cli.commands.run import run
    assert run("plain", open_browser=False, pull=False) is False
    out = capsys.readouterr()
    text = out.out + out.err
    assert "plain" in text and "trigger" in text and "-p" in text


def test_a_trigger_answers_at_once_and_the_run_goes_on_in_the_background(served, project):
    _, client = served
    started = time.monotonic()
    assert _post(client, "slow").status_code == 200
    # The flow takes at least 0.8s: the route didn't wait for it
    assert time.monotonic() - started < 0.6
    assert wait_until(lambda: _of(project, "send"))[0]["message"] == "SLOW"


def test_nodes_see_where_the_runs_answer_goes(project):
    edit_file(project, "flows/shout.toml", '{ to = "quiet", else = true }', '{ to = "where", else = true }')
    write_files(project, {"flows/shout.toml": (project / "flows/shout.toml").read_text()
                     + '\n[node.where]\ntype = "template"\ntemplate = "{input} ({reply_to.chat})"\nnext = ["quiet"]\n'})
    live = LiveDeployment("shout", root=project)
    live.start()
    _post(_client(live), "who", chat="c7")
    assert wait_until(lambda: _of(project, "send"))[0]["message"] == "who for c7 (c7)"


def test_resuming_a_failed_run_keeps_its_reply_to(served, project):
    live, client = served
    (project / "fail-once").write_text("")
    run_id = _post(client, "fail", chat="c9").json()["accepted"]
    assert "asked to fail" in wait_until(lambda: _of(project, "failed"))[0]["error"]
    wait_until(lambda: RunStore(project, "shout").get(run_id).status == "failed")
    assert RunStore(project, "shout").get(run_id).data["reply_to"] == {"chat": "c9"}
    live.deployment.resume(run_id)
    sent = wait_until(lambda: _of(project, "send"))
    assert sent[0]["reply_to"] == {"chat": "c9"} and sent[0]["message"] == "FAIL"
