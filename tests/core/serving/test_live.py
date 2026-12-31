# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Reloading a running deployment from the files on disk (modulus.core.serving.live).
"""
import importlib
import sys

import pytest
from fastapi.testclient import TestClient

from modulus.core.models import DeploymentConfig, FlowConfig, StepConfig
from modulus.core.resources.agent import Agent
from modulus.core.resources.flow import Flow
from modulus.core.resources.memory import LocalMemory
from modulus.core.serving.deployment import Deployment
from modulus.core.serving.fastapi_runtime import build_app
from modulus.core.serving.live import TOKEN_HEADER, LiveDeployment, remove_run_file, running_deployments, write_run_file
from tests.support.fakes import FakeEmbedder, ScriptedLLM
from tests.support.projects import CHAT_APP, HELPER, chat_project


def test_reload_swaps_in_changes_and_keeps_conversations(tmp_path, monkeypatch):
    root = chat_project(tmp_path, monkeypatch)
    live = LiveDeployment("default", root)
    first = live.start()
    client = TestClient(build_app(live, token="secret"))
    session = first.memories["helper"]["session"]

    assert client.post("/_modulus/reload").status_code == 403
    def reload():
        return client.post("/_modulus/reload", headers={"X-Modulus-Token": "secret"})
    assert reload().json() == {"ok": True, "changed": [], "version": 1, "notes": []}

    # A prompt edit and a new chat page: both live after the reload, no restart
    (root / "prompts/helper.prompt").write_text("Be brief.")
    (root / "flows/default.toml").write_text(CHAT_APP.replace('[node.f]', '[node.second]\ntype = "web.chat"\nport = 8123\n'
                                                         'next = ["f"]\n\n[node.f]'))
    assert client.get("/second").status_code == 404
    result = reload().json()
    assert result["ok"] and result["version"] == 2
    assert result["changed"] == ["flows/default.toml", "prompts/helper.prompt"]
    assert live.deployment is not first
    assert live.deployment.flows["f"].agents["helper"].prompt == "Be brief."
    assert client.get("/second").status_code == 200
    assert client.get("/_modulus/version").json()["version"] == 2
    # The conversation memory's settings didn't change, so its sessions carry over
    assert live.deployment.memories["helper"]["session"] is session

    # Changing the memory's settings gives a fresh one
    (root / "agents/helper.toml").write_text(HELPER + "max_turns = 5\n")
    assert reload().json()["ok"]
    assert live.deployment.memories["helper"]["session"] is not session


def test_a_broken_change_keeps_the_running_version(tmp_path, monkeypatch):
    root = chat_project(tmp_path, monkeypatch)
    live = LiveDeployment("default", root)
    first = live.start()
    client = TestClient(build_app(live, token="secret"))

    (root / "flows/f.toml").write_text('[node.helper]\nagent = "ghost"\n')
    response = client.post("/_modulus/reload", headers={"X-Modulus-Token": "secret"})
    assert response.status_code == 422
    assert any("ghost" in p for p in response.json()["problems"])
    assert live.deployment is first and live.version == 1


def test_port_changes_wait_for_a_restart(tmp_path, monkeypatch):
    root = chat_project(tmp_path, monkeypatch)
    live = LiveDeployment("default", root)
    live.start()
    (root / "flows/default.toml").write_text(CHAT_APP.replace("8123", "9000"))
    result = live.reload()
    assert result["ok"] and "restarts" in result["notes"][0]
    assert live.ports() == {8123: ["chat"]}


def test_run_files_find_running_deployments(tmp_path):
    info = write_run_file(tmp_path, "default", 8123)
    assert [r["deployment"] for r in running_deployments(tmp_path)] == ["default"]
    assert (tmp_path / ".modulus/run/default.json").stat().st_mode & 0o077 == 0   # the token is private
    remove_run_file(tmp_path, "default")
    assert running_deployments(tmp_path) == []
    # A file left by a process that's gone is cleaned up
    write_run_file(tmp_path, "old", 1)
    path = tmp_path / ".modulus/run/old.json"
    path.write_text(path.read_text().replace(f'"pid": {info["pid"]}', '"pid": 999999'))
    assert running_deployments(tmp_path) == [] and not path.exists()


def free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_apply_starts_deployments_that_werent_running(tmp_path, monkeypatch):
    import json
    import urllib.request

    from modulus.cli.commands.run import Runner
    from modulus.core.serving.live import apply_running

    root = chat_project(tmp_path, monkeypatch)
    first, second = free_port(), free_port()
    (root / "flows/default.toml").write_text(CHAT_APP.replace("8123", str(first)))
    runner = Runner(pull=False)
    try:
        assert runner.start("default")["ok"]
        # Added while it runs, next to one that can't start
        (root / "flows/extra.toml").write_text(CHAT_APP.replace("8123", str(second)))
        (root / "flows/broken.toml").write_text('[node.chat]\ntype = "web.chat"\nport = 1\nnext = ["nope"]\n')

        results = {r["deployment"]: r for r in apply_running(root)}
        assert results["default"]["ok"] and not results["default"].get("started")
        assert results["extra"]["started"] and results["extra"]["ok"] and results["extra"]["port"] == second
        assert results["broken"]["started"] and not results["broken"]["ok"]
        assert any("nope" in p for p in results["broken"]["problems"])

        # The chat page on either port lists both
        with urllib.request.urlopen(f"http://127.0.0.1:{first}/_modulus/deployments") as response:
            assert {d["deployment"] for d in json.loads(response.read())} == {"default", "extra"}
        # Applying again doesn't start it twice
        again = {r["deployment"]: r for r in apply_running(root)}
        assert not again["extra"].get("started") and again["extra"]["ok"]
    finally:
        runner.stop()


SCHEDULED = """[node.at]
type = "schedule.cron"
cron = "0 0 1 1 *"
message = "Go"
next = ["f"]

[node.f]
flow = "f"
"""


def _count_checks(monkeypatch) -> list[int]:
    """Counts the full checks of the project from now on, whichever module asks for one."""
    import modulus.core.verify as core_verify

    checks, real = [], core_verify.verify_project

    def counted(checked):
        checks.append(1)
        return real(checked)
    monkeypatch.setattr(core_verify, "verify_project", counted)
    # The module, not the verify() function modulus.cli.commands exports under the same name
    monkeypatch.setattr(importlib.import_module("modulus.cli.commands.verify"), "verify_project", counted)
    return checks


def test_a_start_checks_the_project_once_and_every_reload_checks_it_again(tmp_path, monkeypatch):
    from modulus.cli.commands.run import Runner

    root = chat_project(tmp_path, monkeypatch)
    (root / "flows/default.toml").write_text(SCHEDULED)
    checks = _count_checks(monkeypatch)
    runner = Runner(pull=False)
    try:
        assert runner.start("default")["ok"]
        assert len(checks) == 1
        live = runner.lives["default"]
        (root / "prompts/helper.prompt").write_text("Be brief.")
        assert live.reload()["ok"] and len(checks) == 2
        assert live.apply_settings()["ok"] and len(checks) == 3
        assert live.set_profile(None)["ok"] and len(checks) == 4
        (root / "flows/f.toml").write_text('[node.helper]\nagent = "ghost"\n')
        assert not live.reload()["ok"] and len(checks) == 5
    finally:
        runner.stop()


@pytest.mark.parametrize("path, text, problem", [
    ("flows/f.toml", '[node.helper]\nagent = "ghost"\n', "ghost"),
    ("agents/helper.toml", HELPER.replace('llm = "m"', 'llm = "gone"'), "gone"),
    ("prompts/helper.prompt", None, "helper.prompt"),
    ("elsewhere/other.prompt", None, "other.prompt"),
], ids=["flow", "agent", "prompt removed", "prompt outside the project's folders removed"])
def test_a_file_changed_between_the_check_and_the_build_is_checked_too(tmp_path, monkeypatch, path, text, problem):
    from modulus.cli.commands.run import Runner

    root = chat_project(tmp_path, monkeypatch)
    (root / "flows/default.toml").write_text(SCHEDULED)
    if path.startswith("elsewhere/"):
        (root / "elsewhere").mkdir()
        (root / path).write_text("Be helpful.")
        (root / "agents/helper.toml").write_text(HELPER.replace("prompts/helper.prompt", path))
    checks = _count_checks(monkeypatch)

    def change(*_):    # pulling models comes between the two, and can take minutes
        (root / path).unlink() if text is None else (root / path).write_text(text)
        return True
    monkeypatch.setattr(importlib.import_module("modulus.cli.commands.apply"), "apply_ollama_models", change)
    result = Runner().start("default")
    assert not result["ok"] and any(problem in p for p in result["problems"])
    assert len(checks) == 2


def test_a_valid_change_between_the_check_and_the_build_is_what_runs(tmp_path, monkeypatch):
    from modulus.cli.commands.run import Runner

    root = chat_project(tmp_path, monkeypatch)
    (root / "flows/default.toml").write_text(SCHEDULED)
    changed = HELPER.replace("qwen3:8b", "qwen3:14b")
    monkeypatch.setattr(importlib.import_module("modulus.cli.commands.apply"), "apply_ollama_models",
                        lambda *_: (root / "agents/helper.toml").write_text(changed) > 0)
    checks = _count_checks(monkeypatch)
    runner = Runner()
    try:
        assert runner.start("default")["ok"] and len(checks) == 2
        live = runner.lives["default"]
        assert live.deployment is not None
        assert live.deployment.flows["f"].agents["helper"].llm.get_model() == "qwen3:14b"
        # Nothing is left to pick up
        assert live.reload()["changed"] == []
    finally:
        runner.stop()


def test_a_profile_and_the_sessions_settings_reach_a_start_checked_once(tmp_path, monkeypatch):
    from modulus.cli.commands.run import Runner
    from modulus.core import settings

    root = chat_project(tmp_path, monkeypatch)
    (root / "flows/default.toml").write_text(SCHEDULED)
    (root / "modulus.toml").write_text('[vars]\nMODEL = "small"\n\n[profile.big]\nMODEL = "large"\n')
    (root / "agents/helper.toml").write_text(HELPER.replace("qwen3:8b", "@var:MODEL"))
    settings.set_agent_param("compact_at", 1234)
    checks = _count_checks(monkeypatch)
    runner = Runner(pull=False, profile="big")
    try:
        assert runner.start("default")["ok"] and len(checks) == 1
        deployment = runner.lives["default"].deployment
        assert deployment is not None
        helper = deployment.flows["f"].agents["helper"]
        assert helper.llm.get_model() == "large" and helper.compact_at == 1234
        assert settings.profile() == "big"
    finally:
        runner.stop()
        settings.clear()


def test_a_model_without_a_price_is_said_once_and_stops_neither_a_start_nor_a_reload(tmp_path, monkeypatch, capsys):
    from modulus.cli.commands.run import Runner

    root = chat_project(tmp_path, monkeypatch)
    (root / "flows/default.toml").write_text(SCHEDULED)
    (root / "modulus.toml").write_text("[budget]\nmonthly = 50\n")
    (root / "agents/helper.toml").write_text(
        HELPER.replace('type = "ollama"', 'type = "claude_code"').replace("qwen3:8b", "claude-imaginary-9"))
    runner = Runner(pull=False)
    try:
        assert runner.start("default")["ok"]
        assert capsys.readouterr().out.count("has no price") == 1
        (root / "prompts/helper.prompt").write_text("Be brief.")
        assert runner.lives["default"].reload()["ok"]
    finally:
        runner.stop()


def test_the_editor_tests_an_agent_or_flow_in_the_running_deployment(tmp_path, monkeypatch):
    """Test pane: the editor passes the test to `modulus run` with its token, and streams the progress back."""
    import json as json_
    import socket
    import threading
    import urllib.request

    from modulus.core.resources.agent import Agent
    from modulus.core.serving.fastapi_runtime import FastAPIServer
    from modulus.editor.server import serve

    root = chat_project(tmp_path, monkeypatch)
    (root / "flows/shout.toml").write_text('[node.say]\ntype = "template"\ntemplate = "HEARD: {input}"\n')
    # The agent answers without a model: its tool loop is replaced
    monkeypatch.setattr(Agent, "_answer", lambda self, text, system, *a, **k: (f"{self.name} got: {text}", True))

    def free_port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    live = LiveDeployment("default", root)
    live.start()
    port = free_port()
    info = write_run_file(root, "default", port)
    server = FastAPIServer(live, port, host="127.0.0.1", token=info["token"])
    server.start()
    editor = serve(root, 0)
    threading.Thread(target=editor.serve_forever, daemon=True).start()

    def test(kind, name, message):
        request = urllib.request.Request(f"http://127.0.0.1:{editor.server_address[1]}/api/test", method="POST",
                                         data=json_.dumps({"kind": kind, "name": name, "message": message}).encode(),
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=30) as response:
            return [json_.loads(line) for line in response if line.strip()]

    try:
        lines = test("flow", "shout", "hello")
        assert lines[-1]["event"] == "done" and lines[-1]["output"] == "HEARD: hello"
        assert any(line["event"] == "step" and line["step"] == "say" for line in lines)
        # A prompt saved a moment ago is used without Apply or a restart
        (root / "prompts/helper.prompt").write_text("Be brief.")
        done = test("agent", "helper", "hi")[-1]
        assert done["event"] == "done" and done["output"] == "helper got: hi"
        assert done["trace"][0]["agent"] == "helper"
        missing = test("agent", "nobody", "hi")[-1]
        assert missing["event"] == "error" and "There's no agent nobody" in missing["error"]
        # Without the token, the deployment refuses
        refused = urllib.request.Request(f"http://127.0.0.1:{port}/_modulus/test", method="POST", data=b"{}")
        try:
            urllib.request.urlopen(refused, timeout=5)
            raise AssertionError("expected a 403")
        except urllib.error.HTTPError as e:
            assert e.code == 403
    finally:
        editor.shutdown()
        server.stop()
        remove_run_file(root, "default")


def test_verify_and_apply_dont_stop_at_files_no_flow_uses(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from modulus.cli import main as cli

    root = chat_project(tmp_path, monkeypatch)
    monkeypatch.setattr(sys.modules["modulus.cli.commands.apply"], "apply_ollama_models", lambda *_: True)

    def run(*args):
        return CliRunner().invoke(cli.app, ["--project", str(root), *args])
    # Another flow's problem is reported for the project, but not for the flow that doesn't use it
    (root / "flows/other.toml").write_text('[node.a]\nagent = "missing"\n')
    assert run("verify").exit_code == 1
    result = run("verify", "default")
    assert result.exit_code == 0 and "The flow default is valid" in result.output, result.output
    assert run("verify", "f").exit_code == 0
    assert run("verify", "other").exit_code == 1 and run("verify", "nope").exit_code == 1

    # One of its own files, however far down, is its problem
    (root / "agents/helper.toml").write_text(HELPER.replace('llm = "m"', 'llm = "gone"'))
    assert run("verify", "default").exit_code == 1


def test_every_task_in_a_chat_starts_with_the_files_as_they_are(tmp_path, monkeypatch):
    from tests.support.sessions import make_chat

    chat = make_chat()
    reloads = []
    chat.source.reload = lambda: reloads.append(1) or {"ok": True, "changed": ["agents/helper.toml"]}
    background = chat.tasks.new("second")
    assert background.id != chat.tasks.focused
    chat.run_request(background, "hi")
    assert reloads == [1]


def test_a_reload_brings_in_new_tools_and_deferred_tools_and_keeps_the_conversation(tmp_path, monkeypatch):
    """Editing an agent's tools or deferred_tools in a running chat applies at its next request, no restart."""
    root = chat_project(tmp_path, monkeypatch)
    (root / "functions").mkdir()
    (root / "functions/tools.py").write_text(
        "from modulus.core.resources.tool import function\n\n\n"
        "@function(description='Say hi')\ndef hi() -> str:\n    return 'hi'\n\n\n"
        "@function(description='Say bye')\ndef bye() -> str:\n    return 'bye'\n")
    tools = ('\n[tool.hi]\ntype = "function"\nfunction = "functions/tools.hi"\n'
             '\n[tool.bye]\ntype = "function"\nfunction = "functions/tools.bye"\n')
    agent_file = root / "agents/helper.toml"
    agent_file.write_text(HELPER.replace('memory = "session"', 'memory = "session"\ntools = ["hi"]') + tools)
    live = LiveDeployment("default", root)
    first = live.start()
    session = first.memories["helper"]["session"]
    helper = first.flows["f"].agents["helper"]
    assert set(helper.tools) == {"hi"} and helper.deferred == []

    agent_file.write_text(HELPER.replace('memory = "session"', 'memory = "session"\ntools = ["hi", "bye"]\n'
                                        'deferred_tools = ["bye"]') + tools)
    result = live.reload()
    assert result["ok"] and result["changed"] == ["agents/helper.toml"]
    helper = live.deployment.flows["f"].agents["helper"]
    assert {"hi", "bye", "load_tools"} <= set(helper.tools) and helper.deferred == ["bye"]
    # Tool lists aren't memory settings: the conversation carries on
    assert live.deployment.memories["helper"]["session"] is session


def test_stop_and_memory_routes_require_token_when_configured():
    mem = LocalMemory("notes", FakeEmbedder())
    mem.add("hello world")
    flow = Flow(FlowConfig(name="f", steps={"s": StepConfig(name="s", agent="a")}),
                {"a": Agent("a", ScriptedLLM("hi"))})
    dep = Deployment(
        DeploymentConfig(name="d", nodes={}),
        {"f": flow},
        memories={"a": {"notes": mem}},
    )
    app = build_app(dep, token="secret-token")
    client = TestClient(app)

    assert client.post("/_modulus/deployments/d/stop").status_code == 403
    assert client.post("/_modulus/deployments/d/stop/abc").status_code == 403
    assert client.get("/_modulus/memory").status_code == 403
    assert client.get("/_modulus/memory/a/notes").status_code == 403
    assert client.post("/_modulus/memory/a/notes", json={"text": "x"}).status_code == 403
    assert client.delete("/_modulus/memory/a/notes/nope").status_code == 403

    headers = {TOKEN_HEADER: "secret-token"}
    assert client.post("/_modulus/deployments/d/stop", headers=headers).status_code == 200
    assert client.get("/_modulus/memory", headers=headers).status_code == 200
    assert client.get("/_modulus/memory/a/notes", headers=headers).status_code == 200


def test_routes_answer_a_body_that_isnt_json_and_a_fixed_deployment_with_4xx():
    from modulus.core.serving.live import RELOAD_ROUTE, TEST_ROUTE

    flow = Flow(FlowConfig(name="f", steps={"s": StepConfig(name="s", agent="a")}), {"a": Agent("a", ScriptedLLM("hi"))})
    client = TestClient(build_app(Deployment(DeploymentConfig(name="d", nodes={}), {"f": flow}), token="t"))
    headers = {TOKEN_HEADER: "t"}
    assert client.post(RELOAD_ROUTE, headers=headers).status_code == 409
    assert client.post(TEST_ROUTE, headers=headers, content="not json").status_code == 400
