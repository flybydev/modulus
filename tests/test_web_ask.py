# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The chat page answering ask_user, and taking files dropped on it (fastapi_runtime)."""
import json
import threading

import pytest
from fastapi.testclient import TestClient

from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.flow import Flow
from modulus.core.resources.human import NoOneToAsk, ask_kind, ask_user, asking
from modulus.core.resources.runtime import build_app
from modulus.core.resources.tool import Function, function
from tests.fakes import ScriptedLLM, tool_call


@function("Pick a pickup time")
def pickup() -> str:
    return "picked " + ask_user("When?", ["skip"], kind="datetime")


@function("Delete everything")
def dangerous() -> str:
    return "deleted" if ask_user("Delete everything?", ["approve", "reject"]) == "approve" else "kept it"


def serve(tmp_path, web_params="", llm=None):
    agent = Agent("a", llm or ScriptedLLM(tool_call("dangerous"), "All done"), tools={"dangerous": Function("dangerous", dangerous)})
    parser = TomlParser()
    flows = {"f": Flow(parser.parse_flow_text("f", '[step.a]\nagent = "a"'), {"a": agent})}
    config = parser.parse_deployment_text("d", f'[web.chat]\ninput = "f"\n{web_params}\n[flow.f]\ninput = "chat"')
    deployment = Deployment(config, flows, root=tmp_path)
    return agent, deployment, TestClient(build_app(deployment))


def stream(client, message="clean up"):
    """Open a streamed request and return an iterator of its events."""
    response = client.stream("POST", "/chat", json={"message": message, "stream": True, "interactive": True})
    lines = response.__enter__().iter_lines()
    return response, (json.loads(line) for line in lines if line)


def test_a_question_reaches_the_page_and_the_answer_goes_back(tmp_path):
    agent, _, client = serve(tmp_path)
    response, events = stream(client)
    try:
        seen = []
        for event in events:
            seen.append(event["event"])
            if event["event"] == "ask":
                assert event["question"] == "Delete everything?" and event["choices"] == ["approve", "reject"]
                reply = client.post(f"/_modulus/deployments/d/answer/{event['id']}", json={"answer": "approve"})
                assert reply.json() == {"ok": True}
            if event["event"] == "done":
                assert event["output"] == "All done"
        assert "ask" in seen and "ask_done" in seen and seen[-1] == "done"
    finally:
        response.__exit__(None, None, None)
    assert agent.last_tool_calls[0].result == "deleted"


def test_a_rejected_question_is_passed_on_as_typed(tmp_path):
    agent, _, client = serve(tmp_path)
    response, events = stream(client)
    try:
        for event in events:
            if event["event"] == "ask":
                client.post(f"/_modulus/deployments/d/answer/{event['id']}", json={"answer": "reject"})
    finally:
        response.__exit__(None, None, None)
    assert agent.last_tool_calls[0].result == "kept it"


def test_an_answer_to_nothing_is_refused(tmp_path):
    _, _, client = serve(tmp_path)
    assert client.post("/_modulus/deployments/d/answer/nope", json={"answer": "approve"}).status_code == 404


def test_stopping_a_request_ends_the_wait_for_an_answer(tmp_path):
    agent, deployment, client = serve(tmp_path)
    response, events = stream(client)
    try:
        for event in events:
            if event["event"] == "run":
                run_id = event["id"]
            if event["event"] == "ask":
                threading.Timer(0.1, lambda: client.post(f"/_modulus/deployments/d/stop/{run_id}")).start()
            if event["event"] in ("done", "stopped", "error"):
                break
    finally:
        response.__exit__(None, None, None)
    # The tool saw "no one to ask", so it never deleted anything
    assert not any(c.result == "deleted" for c in agent.last_tool_calls)
    assert deployment.runs == {}


def test_without_a_page_to_answer_the_request_gets_no_one_to_ask(tmp_path):
    agent, _, client = serve(tmp_path)
    reply = client.post("/chat", json={"message": "clean up"})
    assert reply.status_code == 200
    assert "no one can answer" in agent.last_tool_calls[0].result


def test_uploads_are_kept_only_where_the_chat_page_asks_for_them(tmp_path):
    _, _, off = serve(tmp_path)
    assert off.post("/_modulus/deployments/d/upload?filename=po.pdf", content=b"%PDF").status_code == 403

    _, _, client = serve(tmp_path, web_params="uploads = true")
    reply = client.post("/_modulus/deployments/d/upload?filename=../../etc/po 1.pdf", content=b"%PDF-1.4")
    assert reply.status_code == 200
    body = reply.json()
    assert body["name"] == "po 1.pdf" and body["size"] == 8
    assert body["path"].startswith(".modulus/uploads/") and ".." not in body["path"]
    assert (tmp_path / body["path"]).read_bytes() == b"%PDF-1.4"
    # The same name twice doesn't replace the first
    again = client.post("/_modulus/deployments/d/upload?filename=po 1.pdf", content=b"other").json()
    assert again["path"] != body["path"] and (tmp_path / body["path"]).read_bytes() == b"%PDF-1.4"


def test_uploads_have_a_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr("modulus.core.resources.runtime.fastapi_runtime.MAX_UPLOAD_BYTES", 10)
    _, _, client = serve(tmp_path, web_params="uploads = true")
    assert client.post("/_modulus/deployments/d/upload?filename=big.pdf", content=b"x" * 11).status_code == 413


def test_hidden_elements_stay_hidden():
    """A class that sets `display` beats the hidden attribute, so each one needs a `.name[hidden]` rule.

    The drop overlay once stayed on screen at all times because it lacked one, and the pages have no
    browser tests to notice.
    """
    import re
    from pathlib import Path

    static = Path(build_app.__globals__["STATIC_DIR"])
    html = (static / "chat.html").read_text()
    css = (static / "chat.css").read_text()
    classes = {c for tag in re.findall(r"<[^>]*\shidden[\s>/][^>]*>", html)
               for m in re.findall(r'class="([^"]*)"', tag) for c in m.split()}
    assert classes
    missing = []
    for name in sorted(classes):
        sets_display = re.search(r"(^|[}\s,])\." + re.escape(name) + r"\s*\{[^}]*\bdisplay\s*:\s*(?!none)", css)
        hides = re.search(r"\." + re.escape(name) + r"\[hidden\]", css)
        if sets_display and not hides:
            missing.append(name)
    assert not missing, f"add `.name[hidden] {{ display: none; }}` to chat.css for: {', '.join(missing)}"


def test_a_question_can_ask_for_a_day_and_time_and_the_page_hears_the_kind(tmp_path):
    parser = TomlParser()
    agent = Agent("a", ScriptedLLM(tool_call("pickup"), "Booked"), tools={"pickup": Function("pickup", pickup)})
    flows = {"f": Flow(parser.parse_flow_text("f", '[step.a]\nagent = "a"'), {"a": agent})}
    config = parser.parse_deployment_text("d", '[web.chat]\ninput = "f"\n[flow.f]\ninput = "chat"')
    client = TestClient(build_app(Deployment(config, flows, root=tmp_path)))
    response, events = stream(client)
    try:
        for event in events:
            if event["event"] == "ask":
                assert event["kind"] == "datetime" and event["choices"] == ["skip"]
                client.post(f"/_modulus/deployments/d/answer/{event['id']}", json={"answer": "2026-12-21T14:30"})
    finally:
        response.__exit__(None, None, None)
    assert agent.last_tool_calls[0].result == "picked 2026-12-21T14:30"


def test_the_kind_is_only_known_while_the_question_is_asked():
    seen = []

    def asker(question, choices):
        seen.append(ask_kind())
        return "x"

    with asking(asker):
        ask_user("plain?")
        ask_user("when?", kind="datetime")
    assert seen == [None, "datetime"] and ask_kind() is None
    with asking(asker), pytest.raises(ValueError, match="unknown kind"):
        ask_user("?", kind="colour")
    with pytest.raises(NoOneToAsk):
        ask_user("when?", kind="datetime")


def test_a_streaming_script_that_cannot_answer_is_never_asked(tmp_path):
    # Only the chat page says it is interactive: a script that streams must get "no one to ask", not a wait
    agent, _, client = serve(tmp_path)
    lines = client.post("/chat", json={"message": "clean up", "stream": True}).text.splitlines()
    events = [json.loads(line) for line in lines if line]
    assert not any(e["event"] == "ask" for e in events) and events[-1]["event"] == "done"
    assert "no one can answer" in agent.last_tool_calls[0].result
