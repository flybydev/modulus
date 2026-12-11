# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""/rewind and the code snapshots behind it."""

import io
import time
from types import SimpleNamespace

from rich.console import Console

from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.flow import Flow
from modulus.core.resources.human import asking
from modulus.core.resources.runtime.terminal.chat import TerminalChat
from tests.fakes import ScriptedLLM
from tests.test_code import code


def _chat(tmp_path, monkeypatch, hook="functions/undo.put_back"):
    from modulus.core.resources.memory import LocalConversationMemory

    (tmp_path / "functions").mkdir()
    (tmp_path / "functions/undo.py").write_text("calls = []\n\ndef put_back(since):\n    calls.append(since)\n    return 'put back'\n")
    monkeypatch.chdir(tmp_path)
    memory = LocalConversationMemory("chat")
    team = {"explainer": Agent("explainer", ScriptedLLM("a", "b", "c", "d"), memories=[memory])}
    parser = TomlParser()
    flows = {"ask": Flow(parser.parse_flow_text("ask", '[step.explainer]\nagent = "explainer"'), team)}
    config = parser.parse_deployment_text("demo", f'[terminal.main]\ninput = "ask"\nundo = "{hook}"\n[flow.ask]\ninput = "main"')

    class Source:
        deployment = Deployment(config, flows, memories={"explainer": {"chat": memory}})

    out = io.StringIO()
    chat = TerminalChat(Source(), "main", console=Console(file=out, width=100, color_system=None))
    return chat, memory, out


def _users(chat, memory):
    return [t.user for t in memory.history(chat.session_id, "explainer")]


def test_rewind_both_goes_several_requests_back(tmp_path, monkeypatch):
    chat, memory, out = _chat(tmp_path, monkeypatch)
    for text in ("one", "two", "three"):
        chat.send(text)
    task = chat._active_task(None)
    assert [r["text"] for r in task.requests] == ["one", "two", "three"]
    chat.rewind(task, 1, "both")
    assert _users(chat, memory) == ["one"]
    assert [r["text"] for r in task.requests] == ["one"]
    assert "put back" in out.getvalue() and "Forgot 2 requests" in out.getvalue()


def test_rewind_conversation_only_leaves_the_files(tmp_path, monkeypatch):
    chat, memory, out = _chat(tmp_path, monkeypatch)
    for text in ("one", "two"):
        chat.send(text)
    task = chat._active_task(None)
    chat.rewind(task, 0, "conversation")
    assert _users(chat, memory) == []
    assert "put back" not in out.getvalue()


def test_rewind_code_only_leaves_the_conversation(tmp_path, monkeypatch):
    chat, memory, out = _chat(tmp_path, monkeypatch)
    for text in ("one", "two"):
        chat.send(text)
    task = chat._active_task(None)
    chat.rewind(task, 1, "code")
    assert _users(chat, memory) == ["one", "two"]
    assert "put back" in out.getvalue()


def _request(repo, text="fix it"):
    started = time.time()
    code("baseline")(text, SimpleNamespace(outputs={"route": '{"route": "task"}'}))
    return started


def test_each_request_is_restored_separately(repo):
    first = _request(repo)
    code("read_file")("pkg/calc.py")
    code("edit_file")("pkg/calc.py", "a - b", "a + b")
    second = _request(repo)
    code("write_file")("pkg/new.py", "x = 1\n")
    # Rewinding only the second request leaves the first one's edit
    assert "Deleted 1 new file" in code("undo")(second)
    assert "a + b" in (repo / "pkg/calc.py").read_text()
    assert "Put back 1 file" in code("undo")(first)
    assert "a - b" in (repo / "pkg/calc.py").read_text()


def test_a_file_changed_outside_modulus_asks_before_it_is_overwritten(repo):
    started = _request(repo)
    code("read_file")("pkg/calc.py")
    code("edit_file")("pkg/calc.py", "a - b", "a + b")
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return 42\n")
    asked = []

    def person(question, choices):
        asked.append(question)
        return "skip"
    with asking(person):
        said = code("undo")(started)
    assert asked and "pkg/calc.py" in asked[0]
    assert "Left 1 file(s) alone" in said and "return 42" in (repo / "pkg/calc.py").read_text()

    started = _request(repo)
    code("read_file")("pkg/calc.py")
    code("edit_file")("pkg/calc.py", "return 42", "return 43")
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return 44\n")
    with asking(lambda question, choices: "overwrite"):
        assert "Put back 1 file" in code("undo")(started)
    assert "return 42" in (repo / "pkg/calc.py").read_text()


def test_only_the_last_requests_are_kept(repo):
    import sys
    code("baseline")  # loads the code_tools modules
    module = sys.modules["code_tools.rewind"]
    base = time.time()
    for i in range(module.KEEP_REQUESTS + 5):
        module.begin_request(base + i)
    kept = module._folders()
    assert len(kept) == module.KEEP_REQUESTS
    assert module._manifest(kept[0])["at"] == base + 5


def test_sessions_do_not_rewind_each_other(repo):
    import sys
    code("baseline")
    module = sys.modules["code_tools.rewind"]
    module.begin_request(time.time(), "alpha")
    code("write_file")("pkg/a.py", "a = 1\n")
    module.begin_request(time.time(), "beta")
    code("write_file")("pkg/b.py", "b = 1\n")
    said = code("undo")(0.0, "alpha")
    assert "Deleted 1 new file" in said, said
    assert not (repo / "pkg/a.py").exists(), said
    assert (repo / "pkg/b.py").exists(), said


def test_a_dirty_file_with_a_space_keeps_its_uncommitted_edit(repo):
    (repo / "a b.txt").write_text("committed\n")
    import subprocess
    subprocess.run(["git", "add", "a b.txt"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=P", "-c", "user.email=p@x.org", "commit", "-qm", "spaced"], cwd=repo, check=True)
    (repo / "a b.txt").write_text("my uncommitted edit\n")
    started = _request(repo)
    code("run_command")("echo changed > 'a b.txt'")
    assert (repo / "a b.txt").read_text() == "changed\n"
    code("undo")(started)
    assert (repo / "a b.txt").read_text() == "my uncommitted edit\n"


def test_picker_chooses_by_position_and_mode(tmp_path, monkeypatch):
    chat, memory, out = _chat(tmp_path, monkeypatch)
    for text in ("same", "same", "same"):
        chat.send(text)
    task = chat._active_task(None)
    answers = iter([1, "conversation only"])

    def choose(choices, read_key=None, write=None, allow_other=True):
        answer = next(answers)
        return choices[answer] if isinstance(answer, int) else answer
    chat._choose = choose
    chat.rewind_picker(task)
    # Newest first: index 1 is the middle request, so one earlier request stays
    assert len(task.requests) == 1 and len(_users(chat, memory)) == 1
    assert "put back" not in out.getvalue()


def test_code_only_rewind_is_remembered_in_the_list(tmp_path, monkeypatch):
    chat, memory, out = _chat(tmp_path, monkeypatch)
    chat.send("one")
    task = chat._active_task(None)
    chat.rewind(task, 0, "code")
    assert task.requests[0]["code_rewound"] is True
    chat.rewind(task, 0, "both")
    assert "already put back" in out.getvalue()
