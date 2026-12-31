# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus run` and `modulus -p`: the conversation and flow they use, what they print, and a flow that isn't there."""
import importlib
import json
import os
from types import SimpleNamespace

from typer.testing import CliRunner

from modulus.cli.commands.init import init_home
from modulus.cli.headless import headless_flow, piped_input
from modulus.cli.main import app
from modulus.core.resources.attachments import take_images
from modulus.core.serving.deployment import Deployment
from modulus.core.sessions.store import record_session
from tests.support.projects import ECHO_CHAT, write_files

# `modulus.cli.commands.run` is the command itself, not its module
run_module = importlib.import_module("modulus.cli.commands.run")

PLAIN = '[node.say]\ntype = "template"\ntemplate = "plain {input}"\n'      # no triggers


def _recorded_starts(monkeypatch):
    """What `run` would have started, each as its arguments: nothing starts."""
    started = []
    for name in ("_start", "headless_flow"):
        monkeypatch.setattr(run_module, name, lambda *args, **_: bool(started.append(args)))
    monkeypatch.setattr(run_module, "piped_input", lambda: "")
    return started


def test_run_says_why_it_starts_nothing(tmp_path, monkeypatch, capsys):
    write_files(tmp_path / "app", {"modulus.toml": "", "flows/echo.toml": ECHO_CHAT, "flows/other.toml": ECHO_CHAT,
                                   "flows/plain.toml": PLAIN})
    (tmp_path / "empty").mkdir()
    started, wrong = _recorded_starts(monkeypatch), []
    # With -p, stdout is for the answer alone
    for folder, given, stream, said in (
            ("empty", {"deployment_name": "echo"}, "out", "No modulus.toml in this directory"),
            ("app", {"prompt": "hi"}, "err", "Name the flow to send the request to"),
            ("app", {"prompt": "hi", "deployment_name": "nope"}, "err", "There's no flow nope (flows/nope.toml)"),
            ("app", {"deployment_name": "plain"}, "out", "Flow plain has no triggers, so there's nothing to serve"),
            ("app", {"deployment_name": "echo", "chat_name": "a b"}, "out", "--name: a name has letters"),
            ("app", {"deployment_name": "echo", "reports_to": "nobody"}, "out", "--reports-to: ")):
        monkeypatch.chdir(tmp_path / folder)
        worked, printed = run_module.run(open_browser=False, pull=False, **given), capsys.readouterr()
        if worked or started or said not in getattr(printed, stream):
            wrong.append((given, printed, started[:]))
        started.clear()
    assert not wrong, wrong

    monkeypatch.setattr(run_module, "_coordinator", lambda *_: "boss")
    monkeypatch.setattr("modulus.core.sessions.reports.circle", lambda session, to: f"{session} is above {to}")
    assert not run_module.run("echo", open_browser=False, session_id="s1", reports_to="boss") and not started
    assert "--reports-to: s1 is above boss" in capsys.readouterr().out


def test_run_all_names_the_flows_it_leaves_out(tmp_path, monkeypatch, capsys):
    write_files(tmp_path, {"modulus.toml": "", "flows/echo.toml": ECHO_CHAT, "flows/plain.toml": PLAIN,
                           "flows/broken.toml": "[node.a\n"})
    monkeypatch.chdir(tmp_path)
    started = _recorded_starts(monkeypatch)
    run_module.run(everything=True, open_browser=False)
    assert started[0][2] == ["echo"] and "Skipping flows/broken.toml: " in capsys.readouterr().out


def test_a_conversation_is_resumed_by_the_start_of_its_id(tmp_path, monkeypatch):
    write_files(tmp_path, {"modulus.toml": "", "flows/echo.toml": ECHO_CHAT})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    for session in ("abcd1234", "ffff5678"):
        record_session("echo", str(tmp_path), session)
    _recorded_starts(monkeypatch)
    run_module.run("echo", open_browser=False, resume_session="abcd")
    assert run_module.session_for("echo", str(tmp_path), True) == "abcd1234"


def test_setup_is_asked_for_in_a_terminal(tmp_path, monkeypatch):
    (tmp_path / "modulus.toml").write_text('[setup]\ntitle = "App"\n')
    monkeypatch.chdir(tmp_path)
    asked = []
    monkeypatch.setattr("modulus.cli.setup.run_setup", asked.append)
    for terminal, setup, goes_on in ((True, False, True), (False, True, False), (False, False, True)):
        monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda there=terminal: there))
        assert run_module.setup_if_needed(setup, interactive=True) is goes_on, (terminal, setup)
        assert asked == ([tmp_path] if terminal else []), (terminal, setup)
        asked.clear()


def test_the_sdks_wait_only_for_the_flows_run_starts_with(monkeypatch):
    runner, waited = SimpleNamespace(), []
    monkeypatch.setattr(run_module, "start_flows", lambda runner, names, keep: waited.append(runner.defer_sdks) or names)
    assert run_module._start(runner, None, ["a", "b"], {})
    assert waited == [True] and runner.defer_sdks is False


def test_the_chat_page_is_named_and_opened_unless_told_not_to(monkeypatch, capsys):
    served = SimpleNamespace(ports=lambda: {9100: ["page"]}, nodes_of=lambda _: [SimpleNamespace(name="page")])
    runner = SimpleNamespace(lives={"web": SimpleNamespace(deployment=served)}, servers=[], scheduled=list)
    opened = []
    monkeypatch.setattr(run_module.webbrowser, "open", opened.append)
    for wanted, expected in ((False, []), (True, ["http://localhost:9100/"])):
        run_module._announce(runner, wanted)
        assert opened == expected and "http://localhost:9100/" in capsys.readouterr().out


def test_print_mode_passes_on_images_and_the_limit_and_fails_with_the_run(tmp_path, monkeypatch, capsys):
    write_files(tmp_path, {"modulus.toml": "", "flows/echo.toml": ECHO_CHAT})
    (tmp_path / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\npixels")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    asked = []

    def fails(self, origin, prompt, session, on_event, event):
        asked.append((prompt, event.max_cost, len(take_images())))
        event.error = {"message": "it broke"}
    monkeypatch.setattr(Deployment, "push", fails)
    assert headless_flow("echo", "hi", "s1", "text", 0.5, images=["shot.png"]) is False
    printed = capsys.readouterr()
    assert asked == [("hi", 0.5, 1)] and printed.out == "" and "it broke" in printed.err


def test_print_mode_says_what_a_flow_without_triggers_spent(tmp_path, monkeypatch, capsys):
    write_files(tmp_path, {"modulus.toml": "", "flows/plain.toml": PLAIN})
    monkeypatch.chdir(tmp_path)
    flow = SimpleNamespace(run=lambda prompt, session_id, max_cost: SimpleNamespace(output=f"{prompt} up to {max_cost}", trace=[]),
                           last_budget=SimpleNamespace(spent=0.25))
    monkeypatch.setattr("modulus.core.build.build_flows", lambda *_: ({"plain": flow},))
    assert headless_flow("plain", "hi", "s1", "json", 0.5)
    result = json.loads(capsys.readouterr().out)
    assert (result["response"], result["cost"]) == ("hi up to 0.5", 0.25)


def test_any_flow_carries_on_this_folders_last_conversation_and_runs_one_request(tmp_path, monkeypatch):
    project = tmp_path / "project"
    write_files(project, {"modulus.toml": "", "flows/echo.toml": ECHO_CHAT})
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
    write_files(tmp_path, {"modulus.toml": "", "flows/echo.toml": ECHO_CHAT})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run_module, "piped_input", lambda: "")
    assert run_module.run("echo", prompt="hi", output_format="json")
    result = json.loads(capsys.readouterr().out)
    assert result["response"] == "heard hi" and result["error"] is None and result["run_id"]


def test_print_mode_runs_the_code_once_and_prints_its_answer(tmp_path, monkeypatch, capsys):
    from modulus.core.resources.llm.gemini_llm import GeminiLLM
    from modulus.core.resources.llm.messages import LLMResponse

    init_home(tmp_path)
    (tmp_path / "modulus.toml").write_text((tmp_path / "modulus.toml").read_text().replace('CODE_SETUP = ""', 'CODE_SETUP = "done"'))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CODE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(GeminiLLM, "chat", lambda self, *a, **k: LLMResponse(text="It's in pkg/calc.py:1"))
    capsys.readouterr()                                   # what setting up the home printed
    assert headless_flow("code", "@ask where is add?", "s1", "text", None)
    assert capsys.readouterr().out.strip() == "It's in pkg/calc.py:1"
    assert headless_flow("code", "@ask where is add?", "s1", "json", 0.5)
    result = json.loads(capsys.readouterr().out)
    assert result["response"] == "It's in pkg/calc.py:1" and result["session_id"] == "s1" and result["error"] is None


def test_print_mode_doesnt_wait_on_standard_input_that_never_ends(monkeypatch):
    import time
    read, write = os.pipe()                          # held open, nothing written: like cron or a parent process
    monkeypatch.setattr("sys.stdin", os.fdopen(read))
    started = time.monotonic()
    assert piped_input(wait=0.2) == ""
    assert time.monotonic() - started < 1
    os.write(write, b"diff --git a/x b/x\n")
    os.close(write)
    assert piped_input(wait=0.2).startswith("diff --git")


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
