# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus` and the setup questions it asks the first time: providers, keys and models."""
import os
import stat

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
    assert 'GCP_PROJECT = "my-project"' in text and 'CODE_SETUP = "done"' in text
    assert values["EFFORT_STRONG"] == "" and values["EFFORT_MID"] == "low" and values["EFFORT_CHEAP"] == "low"
    assert "# Three tiers of model" in text     # comments survive
    assert not setup.needs_setup(tmp_path)

    # The agents pick it up: the lead runs on Claude with the saved key, the triage agent on Vertex
    project = load_project(tmp_path)
    assert project.agents["code_review"]["provider"]["main"].type == "anthropic"
    assert project.agents["code_triage"]["provider"]["main"].type == "vertex"
    providers = build_providers(project.agent_resources("code_review"))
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


def test_modulus_code_sets_up_the_home_project_and_runs_the_code(tmp_path, monkeypatch):
    import importlib
    code_module = importlib.import_module("modulus.cli.commands.code")
    home = tmp_path / "home"
    monkeypatch.setenv(HOME_ENV, str(home))
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    started = []
    monkeypatch.setattr(code_module, "run", lambda name, **kw: started.append((name, os.getcwd(), kw)) or True)
    result = CliRunner().invoke(app, ["-c"])
    assert result.exit_code == 0, result.output
    # It's `modulus run modulus` in the home project, with the same options
    assert started[0][:2] == ("modulus", str(home)) and os.environ["MODULUS_CWD"] == str(repo)
    assert started[0][2]["carry_on"] and not started[0][2]["setup"]
    assert (home / "flows/code.toml").is_file()

    # A conversation started in the coding chat, such as one from before `modulus` had its own, is carried on there
    from modulus.core.sessions.store import record_session
    monkeypatch.chdir(home)
    record_session("code", str(repo), "c0de12345678")

    def flow_for(*args):
        monkeypatch.chdir(repo)
        result = CliRunner().invoke(app, list(args))
        assert result.exit_code == 0, result.output
        return started[-1][0]
    assert flow_for("-c") == "code" and flow_for("--resume", "c0de") == "code"
    assert flow_for() == "modulus" and flow_for("--resume", "0ther") == "modulus"
    # Once the `modulus` chat has a conversation here, --continue means that one: the coding chat's may be a worker's
    monkeypatch.chdir(home)
    record_session("modulus", str(repo), "abcd12345678")
    assert flow_for("-c") == "modulus" and flow_for("--resume", "abcd") == "modulus"
    assert flow_for("--resume", "c0de") == "code"
    # What `modulus start` runs is a worker's chat
    assert flow_for("--headless") == "code"
    # A home that couldn't be updated yet still starts: the person's own functions/code.py was kept ...
    monkeypatch.setattr(importlib.import_module("modulus.cli.commands.init"), "_live_sessions_on", lambda root: 1)
    functions = home / "functions/code.py"
    shipped = functions.read_text()
    functions.write_text("# mine\n")
    assert flow_for() == "code"
    functions.write_text(shipped)
    assert flow_for() == "modulus"
    # One that has the chat's functions runs it, also when an earlier version kept them in another module
    functions.write_text("from code_tools.job import edit_own_file, job_environment, job_now\n")
    assert flow_for() == "modulus"
    functions.write_text(shipped)
    # ... or another session uses it, so the new files aren't there
    (home / "flows/modulus.toml").unlink()
    assert flow_for() == "code"


def test_a_project_with_setup_questions_asks_them_when_it_first_runs(tmp_path, monkeypatch, capsys):
    run_module = __import__("importlib").import_module("modulus.cli.commands.run")

    (tmp_path / "modulus.toml").write_text('[vars]\n\n[setup]\ntitle = "the helper"\ndone = "HELPER_SETUP"\n'
                                           'tiers = [{ name = "MAIN", like = "MID", job = "everything" }]\n')
    monkeypatch.chdir(tmp_path)
    assert setup.needs_setup(tmp_path)
    assert setup.setup_config(tmp_path)["tiers"] == [("MAIN", "main", "everything")]
    # Without a terminal it can't ask, and says so
    assert run_module.setup_if_needed(False, interactive=True)
    assert "isn't set up yet" in capsys.readouterr().err
    monkeypatch.setattr(setup, "check_provider", lambda *a: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    ask, shown = scripted("1", "1", "")    # Anthropic, its key from the environment, the suggested model
    values = setup.run_setup(tmp_path, ask)
    assert values["PROVIDER_MAIN"] == "anthropic" and values["HELPER_SETUP"] == "done"
    assert any("Setting up the helper" in line for line in shown)
    assert not setup.needs_setup(tmp_path)
    # A project without [setup] has nothing to ask
    (tmp_path / "modulus.toml").write_text("[vars]\n")
    assert not setup.needs_setup(tmp_path) and not run_module.setup_if_needed(True, interactive=True)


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


def test_anthropic_cli_login_is_detected_and_selectable(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(setup, "anthropic_signed_in", lambda: True)
    monkeypatch.setattr(setup, "google_signed_in", lambda: False)
    assert "anthropic" in setup.detected_providers()
    checked = []
    monkeypatch.setattr(setup, "check_provider", lambda p, key, *a: checked.append((p, key)) or None)
    ask, shown = scripted("")   # Enter picks default (option 5: ant auth login)
    assert setup.ask_key(ask, tmp_path, "anthropic") == ""
    assert checked == [("anthropic", None)]
    assert any("ant auth login" in line for line in shown)


def _claude_program(folder, monkeypatch, logged_in):
    """A `claude` on PATH, alone, that answers `claude auth status`."""
    folder.mkdir()
    program = folder / "claude"
    program.write_text('#!/bin/sh\n[ "$1 $2" = "auth status" ] && echo \'{"loggedIn": %s, "authMethod": "claude.ai"}\'\n'
                       % ("true" if logged_in else "false"))
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))


def _only_this_machine(monkeypatch):
    """No keys and no cloud sign-ins, and setup looks for what the machine has."""
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(setup, "google_signed_in", lambda: False)
    monkeypatch.setattr(setup, "anthropic_signed_in", lambda: False)
    monkeypatch.setenv("MODULUS_SETUP_PROBE", "on")
    monkeypatch.setattr("modulus.core.setup_detect.local_models", lambda *a: [])


def test_setup_finds_claude_code_and_uses_its_login_without_asking_for_a_key(tmp_path, monkeypatch):
    home = tmp_path / "home"
    init_home(home)
    _only_this_machine(monkeypatch)
    _claude_program(tmp_path / "bin", monkeypatch, logged_in=True)
    # Enter all the way: the only provider found, the suggested models, balanced speed
    ask, shown = scripted("", "", "", "", "")
    values = setup.run_setup(home, ask)
    said = "\n".join(shown)
    assert "no key)  (found)" in said and "It works." in said and "didn't work" not in said
    assert {values[f"PROVIDER_{t}"] for t in ("STRONG", "MID", "CHEAP")} == {"claude_code"}
    assert values["MODEL_STRONG"] == "claude-opus-5-5" and values["MODEL_CHEAP"] == "claude-haiku-5-5"
    assert not any(name.endswith("_API_KEY") for name in values)
    project = load_project(home)
    assert project.agents["code_review"]["provider"]["main"].type == "claude_code"
    assert build_providers(project.agent_resources("code_review"))["main"].title() == "Claude Code"


def test_setup_says_what_claude_code_still_needs(tmp_path, monkeypatch):
    _only_this_machine(monkeypatch)
    _claude_program(tmp_path / "bin", monkeypatch, logged_in=False)
    ask, shown = scripted()
    setup.check_claude_code(ask)
    assert "signed out: run `claude /login`" in shown[-1]
    # A key in the environment stands in for the login, and is what pays
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    setup.check_claude_code(ask)
    assert shown[-2] == "  It works." and "bills it" in shown[-1] and KEY not in "\n".join(shown)
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("PATH", str(tmp_path))
    setup.check_claude_code(ask)
    assert "isn't on PATH" in shown[-1] and "claude_code" not in setup.detected_providers()


def test_setup_offers_a_local_model_and_lists_its_models(tmp_path, monkeypatch):
    init_home(tmp_path)
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(setup, "google_signed_in", lambda: False)
    monkeypatch.setattr(setup, "anthropic_signed_in", lambda: False)
    asked_at = []
    monkeypatch.setattr(setup, "local_models",
                        lambda provider, url: asked_at.append((provider, url)) or ["qwen3:14b", "llama4:8b"])
    monkeypatch.setattr(setup, "detected_providers", lambda: ["ollama"])
    names = list(setup.PROVIDERS)
    ask, shown = scripted(
        str(names.index("ollama") + 1),   # Ollama: found, so it's the default
        "",                               # its usual address
        "", "", "2",                      # strong and mid: the first model; cheap: the second
        "")                               # balanced speed
    values = setup.run_setup(tmp_path, ask)
    assert asked_at and asked_at[0] == ("ollama", "http://localhost:11434")
    assert values["PROVIDER_STRONG"] == "ollama" and values["MODEL_STRONG"] == "qwen3:14b"
    assert values["MODEL_CHEAP"] == "llama4:8b"
    assert values["PROVIDER_BASE_URL_STRONG"] == "http://localhost:11434"
    assert not any("key" in line.lower() and "ollama" in line.lower() for line in shown)
    project = load_project(tmp_path)
    provider = project.agents["code_review"]["provider"]["main"]
    assert provider.type == "ollama"
