# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus run` and `modulus -p`: the conversation and flow they use, what they print, and a flow that isn't there."""
import os

from typer.testing import CliRunner

from modulus.cli.commands.init import init_home
from modulus.cli.main import app


def test_any_flow_carries_on_this_folders_last_conversation_and_runs_one_request(tmp_path, monkeypatch):
    run_module = __import__("importlib").import_module("modulus.cli.commands.run")

    project = tmp_path / "project"
    for path, text in {"modulus.toml": "", "flows/echo.toml": '[node.chat]\ntype = "terminal.chat"\nnext = ["say"]\n[node.say]\ntype = "template"\n'
                                           'template = "heard {input}"\nnext = ["answer"]\n[node.answer]\ntype = "terminal.reply"\n'}.items():
        (project / path).parent.mkdir(parents=True, exist_ok=True)
        (project / path).write_text(text)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(project)
    session = run_module.session_for("echo", str(repo), False)
    assert run_module.session_for("echo", str(repo), True) == session
    assert run_module.session_for("echo", str(repo), False) != session
    assert run_module.session_for("other", str(repo), True) != session

    asked = []
    monkeypatch.setattr(run_module, "headless_flow", lambda name, prompt, s, fmt, cost, profile=None, images=(): asked.append((name, prompt, s, fmt, cost)) or True)
    os.chdir(repo)
    result = CliRunner().invoke(app, ["--project", str(project), "run", "echo", "-p", "review this", "--output-format", "json",
                                      "--max-cost", "0.5", "--continue"], input="diff --git a/x b/x\n")
    assert result.exit_code == 0, result.output
    name, prompt, used, fmt, cost = asked[0]
    assert name == "echo" and prompt.startswith("review this") and "diff --git a/x b/x" in prompt
    # Named as what the request is about, so "this" in it reads as the piped text
    assert "## Input piped to this request (what it refers to)" in prompt
    assert (fmt, cost) == ("json", 0.5) and used == run_module.session_for("echo", str(repo), True)


def test_print_mode_answers_through_any_flow(tmp_path, monkeypatch, capsys):
    import json as jsonlib
    run_module = __import__("importlib").import_module("modulus.cli.commands.run")

    for path, text in {"modulus.toml": "", "flows/echo.toml": '[node.chat]\ntype = "terminal.chat"\nnext = ["say"]\n[node.say]\ntype = "template"\n'
                                           'template = "heard {input}"\nnext = ["answer"]\n[node.answer]\ntype = "terminal.reply"\n'}.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run_module, "piped_input", lambda: "")
    assert run_module.run("echo", prompt="hi", output_format="json")
    result = jsonlib.loads(capsys.readouterr().out)
    assert result["response"] == "heard hi" and result["error"] is None and result["run_id"]


def test_print_mode_runs_the_code_once_and_prints_its_answer(tmp_path, monkeypatch, capsys):
    import json as jsonlib

    from modulus.core.resources.llm.gemini_llm import GeminiLLM
    from modulus.core.resources.llm.messages import LLMResponse

    run_module = __import__("importlib").import_module("modulus.cli.commands.run")
    init_home(tmp_path)
    (tmp_path / "modulus.toml").write_text((tmp_path / "modulus.toml").read_text().replace('CODE_SETUP = ""', 'CODE_SETUP = "done"'))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CODE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(GeminiLLM, "chat", lambda self, *a, **k: LLMResponse(text="It's in pkg/calc.py:1"))
    capsys.readouterr()                                   # what setting up the home printed
    assert run_module.headless_flow("code", "@ask where is add?", "s1", "text", None)
    assert capsys.readouterr().out.strip() == "It's in pkg/calc.py:1"
    assert run_module.headless_flow("code", "@ask where is add?", "s1", "json", 0.5)
    result = jsonlib.loads(capsys.readouterr().out)
    assert result["response"] == "It's in pkg/calc.py:1" and result["session_id"] == "s1" and result["error"] is None


def test_print_mode_doesnt_wait_on_standard_input_that_never_ends(monkeypatch):
    import importlib
    import os
    import time
    code_module = importlib.import_module("modulus.cli.commands.run")
    read, write = os.pipe()                          # held open, nothing written: like cron or a parent process
    monkeypatch.setattr("sys.stdin", os.fdopen(read))
    started = time.monotonic()
    assert code_module.piped_input(wait=0.2) == ""
    assert time.monotonic() - started < 1
    os.write(write, b"diff --git a/x b/x\n")
    os.close(write)
    assert code_module.piped_input(wait=0.2).startswith("diff --git")


def test_verify_and_run_name_a_flow_that_isnt_there_instead_of_crashing(tmp_path, monkeypatch):
    (tmp_path / "modulus.toml").write_text("")
    (tmp_path / "flows").mkdir()
    (tmp_path / "flows/broken.toml").write_text("[node.a\n")
    monkeypatch.chdir(tmp_path)
    missing = CliRunner().invoke(app, ["verify", "nope"])
    assert missing.exit_code == 1 and "There is no flow called nope" in missing.output
    broken = CliRunner().invoke(app, ["verify", "broken"])
    assert broken.exit_code == 1 and "There is no flow" not in broken.output and broken.output.strip()
    every = CliRunner().invoke(app, ["run", "--all", "-p", "hi"])
    assert every.exit_code == 1 and "Name the flow" in every.output and not isinstance(every.exception, TypeError)
