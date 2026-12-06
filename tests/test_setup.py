# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus code` and the setup questions it asks the first time: providers, keys and models."""
import os
import stat

import pytest
from typer.testing import CliRunner

from modulus.cli import setup
from modulus.cli.commands.init import init_home
from modulus.cli.main import app
from modulus.core.build import build_providers, read_secret_file, resolve_value
from modulus.core.project import HOME_ENV, load_project

KEY = "sk-ant-test-0123456789abcdefghijklmnop"


def scripted(*answers, secret=KEY):
    """An Ask that answers from a list and records what was shown."""
    queue, shown = list(answers), []
    ask = setup.Ask(read=lambda prompt: queue.pop(0), secret=lambda prompt: secret, say=shown.append)
    return ask, shown


def test_setup_records_where_keys_are_never_the_keys(tmp_path, monkeypatch):
    init_home(tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(setup, "google_signed_in", lambda: True)
    checked = []
    monkeypatch.setattr(setup, "check_provider", lambda p, key, *a: checked.append((p, key)) or None)
    ask, shown = scripted(
        "1,2",              # Anthropic and Vertex
        "4",                # type the Anthropic key now
        "my-project", "",   # Vertex project, default location
        "1", "",            # strong tier: Anthropic, suggested model
        "2", "",            # mid tier: Vertex, suggested model
        "2", "gemini-4-neon",
        "")                 # balanced speed
    values = setup.run_setup(tmp_path, ask)

    text = (tmp_path / "modulus.toml").read_text()
    assert KEY not in text and KEY not in "\n".join(shown)
    key_file = tmp_path / ".secrets" / "anthropic.key"
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600 and stat.S_IMODE(key_file.parent.stat().st_mode) == 0o700
    assert (key_file.parent / ".gitignore").read_text().strip().endswith("*")
    assert values["ANTHROPIC_API_KEY"] == f"@file:{key_file}"
    assert ("anthropic", KEY) in checked
    assert values["PROVIDER_STRONG"] == "anthropic" and values["MODEL_STRONG"] == "claude-opus-5-5"
    assert values["PROVIDER_MID"] == "vertex" and values["MODEL_CHEAP"] == "gemini-4-neon"
    assert 'GCP_PROJECT = "my-project"' in text and 'CODER_SETUP = "done"' in text
    assert values["EFFORT_STRONG"] == "" and values["EFFORT_MID"] == "low" and values["EFFORT_CHEAP"] == "low"
    assert "# Three tiers of model" in text     # comments survive
    assert not setup.needs_setup(tmp_path)

    # The agents pick it up: the lead runs on Claude with the saved key, the triage agent on Vertex
    project = load_project(tmp_path)
    assert project.agents["coder_review"]["provider"]["main"].type == "anthropic"
    assert project.agents["coder_triage"]["provider"]["main"].type == "vertex"
    providers = build_providers(project.agent_resources("coder_review"))
    assert providers["main"].api_key == KEY


def test_a_key_in_an_existing_env_file(tmp_path, monkeypatch):
    env = tmp_path / "keys.env"
    env.write_text('export OTHER=1\nANTHROPIC_API_KEY="from-the-file"\n')
    monkeypatch.setattr(setup, "check_provider", lambda *a: None)
    ask, _ = scripted("3", str(env), "ANTHROPIC_API_KEY")
    assert setup.ask_key(ask, tmp_path, "anthropic") == f"@file:{env}#ANTHROPIC_API_KEY"
    assert read_secret_file(f"{env}#ANTHROPIC_API_KEY") == "from-the-file"
    assert read_secret_file(f"{env}#MISSING") is None


def test_a_key_that_fails_its_check_is_asked_again(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "bad-key")
    results = iter(["AuthenticationError: invalid x-api-key", None])
    monkeypatch.setattr(setup, "check_provider", lambda *a: next(results))
    ask, shown = scripted("1", "1", "2", "TEAM_KEY")
    monkeypatch.setenv("TEAM_KEY", "good-key")
    assert setup.ask_key(ask, tmp_path, "anthropic") == "@env:TEAM_KEY"
    assert any("That didn't work: AuthenticationError" in line for line in shown)


def test_errors_never_show_the_key():
    assert "[key]" in setup._safe_error(ValueError(f"bad key {KEY}"), KEY) and KEY not in setup._safe_error(ValueError(KEY), KEY)


def test_vars_can_point_at_vars_and_files(tmp_path):
    (tmp_path / "k").write_text("\nfile-key\n")
    from modulus.core.models.vars import VarsConfig
    config = {"vars": {"vars": VarsConfig({"A": "@var:B", "B": f"@file:{tmp_path / 'k'}"})}}
    assert resolve_value("@var:A", config) == "file-key"


def test_modulus_code_sets_up_the_home_project_and_runs_the_coder(tmp_path, monkeypatch):
    import importlib
    code_module = importlib.import_module("modulus.cli.commands.code")
    home = tmp_path / "home"
    monkeypatch.setenv(HOME_ENV, str(home))
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    started = []
    monkeypatch.setattr(code_module, "run", lambda name, **kw: started.append((name, os.getcwd())) or True)
    result = CliRunner().invoke(app, ["code"])
    assert result.exit_code == 0, result.output
    assert started == [("coder", str(home))] and os.environ["MODULUS_CWD"] == str(repo)
    assert (home / "deployments/coder.toml").is_file()
    # Not a terminal, so no questions: it says how to answer them
    assert "isn't set up yet" in result.output


def test_continue_carries_on_this_folders_last_session_and_print_runs_one_request(tmp_path, monkeypatch):
    import importlib
    code_module = importlib.import_module("modulus.cli.commands.code")
    home = tmp_path / "home"
    monkeypatch.setenv(HOME_ENV, str(home))
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    sessions, asked = [], []
    monkeypatch.setattr(code_module, "run", lambda name, **kw: sessions.append(kw["session_id"]) or True)
    monkeypatch.setattr(code_module, "headless", lambda prompt, session, fmt, cost: asked.append((prompt, session, fmt, cost)) or True)
    runner = CliRunner()

    def in_repo(*args, **kwargs):
        # Each `modulus code` is its own process, started in the repository
        os.chdir(repo)
        return runner.invoke(app, list(args), **kwargs)
    assert in_repo("code").exit_code == 0
    assert in_repo("code", "--continue").exit_code == 0
    assert in_repo("code").exit_code == 0
    assert sessions[0] == sessions[1] != sessions[2]

    result = in_repo("code", "-p", "review this", "--output-format", "json", "--max-cost", "0.5",
                     input="diff --git a/x b/x\n")
    assert result.exit_code == 0
    prompt, session, fmt, cost = asked[0]
    assert prompt.startswith("review this") and "diff --git a/x b/x" in prompt and (fmt, cost) == ("json", 0.5)


def test_print_mode_runs_the_coder_once_and_prints_its_answer(tmp_path, monkeypatch, capsys):
    import importlib
    import json as jsonlib
    from modulus.core.resources.llm.gemini_llm import GeminiLLM
    from modulus.core.resources.llm.messages import LLMResponse

    code_module = importlib.import_module("modulus.cli.commands.code")
    init_home(tmp_path)
    (tmp_path / "modulus.toml").write_text((tmp_path / "modulus.toml").read_text().replace('CODER_SETUP = ""', 'CODER_SETUP = "done"'))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CODER_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(GeminiLLM, "chat", lambda self, *a, **k: LLMResponse(text="It's in pkg/calc.py:1"))
    capsys.readouterr()                                   # what setting up the home printed
    assert code_module.headless("@ask where is add?", "s1", "text", None)
    assert capsys.readouterr().out.strip() == "It's in pkg/calc.py:1"
    assert code_module.headless("@ask where is add?", "s1", "json", 0.5)
    result = jsonlib.loads(capsys.readouterr().out)
    assert result["response"] == "It's in pkg/calc.py:1" and result["session_id"] == "s1" and result["error"] is None


def test_print_mode_doesnt_wait_on_standard_input_that_never_ends(monkeypatch):
    import importlib
    import os
    import time
    code_module = importlib.import_module("modulus.cli.commands.code")
    read, write = os.pipe()                          # held open, nothing written: like cron or a parent process
    monkeypatch.setattr("sys.stdin", os.fdopen(read))
    started = time.monotonic()
    assert code_module.piped_input(wait=0.2) == ""
    assert time.monotonic() - started < 1
    os.write(write, b"diff --git a/x b/x\n")
    os.close(write)
    assert code_module.piped_input(wait=0.2).startswith("diff --git")
