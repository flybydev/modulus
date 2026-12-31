# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What starting Modulus imports: provider SDKs, the web stack and the chat's screen load when they're used."""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from modulus.core.lazy import BrokenSDK, LazySDK
from modulus.core.models import ProviderConfig
from modulus.core.project import load_project
from modulus.core.resources import provider as providers
from modulus.core.resources.registry import BACKENDS, get_backend
from modulus.core.serving.live import LiveDeployment, ReloadError
from modulus.core.verify.resources import verify_provider
from tests.core.serving.test_live import project
from tests.support.paths import ROOT

SDKS = {"anthropic", "openai", "google.genai", "ollama"}
HEAVY = SDKS | {"fastapi", "uvicorn", "textual", "numpy", "httpx", "pydantic"}
# A Python that changes folder still imports this checkout's modulus, not one that's installed from another
ENV = {**os.environ, "PYTHONPATH": str(ROOT)}


def _loaded_after(code: str) -> set[str]:
    """Which of the heavy packages a new Python has imported after running `code`."""
    script = f"{code}\nimport json, sys\nprint(json.dumps([m for m in {sorted(HEAVY)!r} if m in sys.modules]))"
    done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=ENV, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return set(json.loads(done.stdout.splitlines()[-1]))


def test_importing_the_cli_loads_no_sdk_or_web_stack():
    loaded = _loaded_after("import modulus.cli.main")
    assert not loaded, f"importing modulus.cli.main loads {sorted(loaded)}: import them where they're used"


def test_the_dashboard_can_be_imported_before_the_terminal_chat():
    _loaded_after("import modulus.terminal.dashboard")


def test_starting_puts_the_real_git_in_place_of_apples_stub_and_of_nothing_else(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from modulus.cli.main import app
    from modulus.core import process

    def program(folder, name):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
        (tmp_path / folder / name).write_text("#!/bin/sh\n")
        (tmp_path / folder / name).chmod(0o755)
        return str(tmp_path / folder)

    stub, tools = program("usr/bin", "git"), program("tools/usr/libexec/git-core", "git")
    xcode = program("Xcode.app/Contents/Developer/usr/libexec/git-core", "git")
    program("tools/usr/libexec/git-core", "git-credential-x")
    own, before, after = program("own", "git"), program("before", "git-credential-x"), program("after", "clang")
    same_name = program("same", "git-credential-x")
    monkeypatch.setattr(process, "_STUB_FOLDER", stub)
    monkeypatch.delenv("DEVELOPER_DIR", raising=False)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    def no_process(*args, **options):
        raise AssertionError("the stub would offer to install the developer tools")
    monkeypatch.setattr(subprocess, "Popen", no_process)

    def path_after(*folders, platform="darwin", chosen="tools"):
        monkeypatch.setattr(process.sys, "platform", platform)
        monkeypatch.setattr(process, "_DEVELOPER_TOOLS", str(tmp_path / chosen))
        monkeypatch.setenv("PATH", ":".join(folders))
        process.skip_apples_git_stub()
        return process.os.environ["PATH"].split(":")

    assert path_after(before, stub, after) == [before, tools, stub, after]
    assert path_after(stub, chosen="Xcode.app") == [xcode, stub]
    for folders, how in (((own, stub), {}), ((stub, after, same_name), {}), ((after,), {}),
                         ((stub, after), {"chosen": "no developer tools"}), ((stub, after), {"platform": "linux"})):
        assert path_after(*folders, **how) == list(folders), (folders, how)
    # As the command line starts
    monkeypatch.setattr(process, "_DEVELOPER_TOOLS", str(tmp_path / "tools"))
    monkeypatch.setattr(process.sys, "platform", "darwin")
    monkeypatch.setenv("PATH", stub)
    monkeypatch.chdir(tmp_path)
    CliRunner().invoke(app, ["budget"])
    assert process.os.environ["PATH"].split(":") == [tools, stub]


def test_building_a_provider_loads_only_its_own_sdk():
    loaded = _loaded_after(
        "from modulus.core.build import build_llms, build_providers\n"
        "from modulus.core.models import LLMConfig, ProviderConfig\n"
        "config = {'provider': {'p': ProviderConfig(name='p', type='openai', api_key='k', params={})},\n"
        "          'llm': {'m': LLMConfig(name='m', provider='p', model='gpt-x', temperature=None, max_tokens=None,\n"
        "                                 params={})}}\n"
        "build_llms(config, build_providers(config))\n")
    assert loaded & SDKS == {"openai"}


def test_every_backend_names_classes_that_exist():
    wrong = []
    for name in sorted(BACKENDS):
        backend = get_backend(name)
        try:
            found = [cls and cls.__name__ for cls in (backend.provider, backend.llm, backend.embedding)]
        except Exception as e:
            found = [repr(e)]
        if found != [backend.provider_name, backend.llm_name, backend.embedding_name]:
            wrong.append((name, found))
    assert not wrong


def test_a_missing_sdk_is_a_problem_that_names_the_package_also_when_its_import_is_left_for_later(tmp_path, monkeypatch):
    root = project(tmp_path, monkeypatch)
    # None in sys.modules makes `import ollama` fail as it does when the package isn't installed
    monkeypatch.setitem(sys.modules, "ollama", None)
    monkeypatch.delitem(sys.modules, "modulus.core.resources.provider.ollama_provider", raising=False)
    monkeypatch.delattr(providers, "OllamaProvider", raising=False)
    for later in (False, True):
        with pytest.raises(ReloadError) as failed:
            LiveDeployment("default", root, defer_sdks=later).start()
        problem = failed.value.problems[0]
        assert "pip install 'ollama'" in problem and "isn't installed" in problem, later


def _chat_project(root: Path, *providers: str, settings: str = "") -> Path:
    """A project with a terminal chat and an agent on each of `providers` ([provider.p]'s settings), one after the other."""
    names = [f"helper{n}" for n in range(len(providers))]
    texts = {
        "modulus.toml": settings,
        **{f"agents/{name}.toml": f'[agent]\nprompt = "Help."\nllm = "m"\n[provider.p]\n{provider}\n'
                                  '[llm.m]\nprovider = "p"\nmodel = "some-model"\n'
           for name, provider in zip(names, providers, strict=True)},
        "flows/f.toml": f'[node.chat]\ntype = "terminal.chat"\nnext = ["{names[0]}"]\n'
                        + "".join(f'[node.{name}]\nagent = "{name}"\nnext = ["{after}"]\n'
                                  for name, after in zip(names, [*names[1:], "reply"], strict=True))
                        + '[node.reply]\ntype = "terminal.reply"\n',
    }
    for path, text in texts.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    return root


WAIT = """
import json, os, sys, time
def wait_for(module):
    end = time.monotonic() + 60
    while module not in sys.modules and time.monotonic() < end:
        time.sleep(0.01)
    return module in sys.modules
"""


@pytest.mark.parametrize("sdks", [
    {"anthropic": "anthropic", "openai": "openai", "gemini": "google.genai", "ollama": "ollama"},
    {"vllm": "openai"},     # apart: another provider here would import the same SDK for it
], ids=["one each", "vllm"])
def test_modulus_run_opens_the_chat_before_it_imports_the_sdks(tmp_path, sdks):
    root = _chat_project(tmp_path, *(f'type = "{kind}"\napi_key = "fake"' for kind in sdks))
    script = WAIT + f"""
os.chdir({str(root)!r})
from modulus.terminal import TerminalChat
def opened(chat):
    before = [m for m in {sorted(SDKS)!r} if m in sys.modules]
    time.sleep(0.1)
    still = [m for m in {sorted(SDKS)!r} if m in sys.modules]
    chat._piped = True         # the prompt is up
    print(json.dumps([before, still, [m for m in {list(sdks.values())!r} if not wait_for(m)]]))
TerminalChat.run = opened
from modulus.cli.commands.run import run
assert run("f", pull=False)
"""
    done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=ENV, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.splitlines()[-1]) == [[], [], []]     # before the prompt, still, and never imported


def test_switching_the_profile_imports_the_new_backends_sdk_in_the_background(tmp_path):
    root = _chat_project(tmp_path, 'type = "@var:KIND"\napi_key = "fake"',
                         settings='[vars]\nKIND = "claude_code"\n[profile.other]\nKIND = "openai"\n')
    loaded = _loaded_after(WAIT + f"""
os.chdir({str(root)!r})
from modulus.core.serving.live import LiveDeployment
live = LiveDeployment("f", defer_sdks=True)
live.start()
assert live.set_profile("other")["ok"]
assert wait_for("openai")
""")
    assert loaded & SDKS == {"openai"}


def test_a_message_during_the_import_waits_for_it_and_imports_once(tmp_path, monkeypatch):
    (tmp_path / "slow_sdk.py").write_text("import builtins, time\nbuiltins.slow_sdk_imports.append(1)\n"
                                          "builtins.slow_sdk_started.set()\ntime.sleep(0.3)\nVALUE = 'whole'\n")
    monkeypatch.syspath_prepend(tmp_path)
    imports, started = [], threading.Event()
    monkeypatch.setattr("builtins.slow_sdk_imports", imports, raising=False)
    monkeypatch.setattr("builtins.slow_sdk_started", started, raising=False)
    live = LiveDeployment("f", defer_sdks=True)
    live._sdks = {"slow_sdk"}
    live.load_sdks()
    assert started.wait(10)
    assert LazySDK("slow_sdk", "slow-sdk").VALUE == "whole" and len(imports) == 1
    sys.modules.pop("slow_sdk")


def test_a_broken_sdk_fails_the_request_with_its_cause_and_the_chat_goes_on(tmp_path, monkeypatch):
    root = project(tmp_path, monkeypatch)
    broken = tmp_path / "site" / "ollama"
    broken.mkdir(parents=True)
    (broken / "__init__.py").write_text("raise RuntimeError('built for another Python')\n")
    for name in [m for m in sys.modules if m.split(".")[0] == "ollama"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.syspath_prepend(broken.parent)
    live = LiveDeployment("default", root, defer_sdks=True)
    deployment = live.start()
    live.load_sdks()
    for _ in range(2):
        error = deployment.push("chat", "hello").error
        assert error and "built for another Python" in error["message"]
        assert "pip install --force-reinstall 'ollama'" in error["message"]
    with pytest.raises(BrokenSDK):
        LazySDK("ollama", "ollama").Client()


NO_KEY = ("Provider 'p' of type 'anthropic' requires an 'api_key', ANTHROPIC_API_KEY in modulus.toml's [vars] or the "
          "environment, or `ant auth login`")


@pytest.mark.parametrize("key, env, params, signed_in, problems, asked", [
    ("fake", None, {}, False, [], False),
    (None, "ANTHROPIC_API_KEY", {}, False, [], False),
    (None, "ANTHROPIC_AUTH_TOKEN", {}, False, [], False),
    (None, "ANTHROPIC_PROFILE", {}, False, [], False),
    (None, None, {"profile": "work"}, False, [], False),
    (None, None, {}, True, [], True),
    (None, None, {}, False, [NO_KEY], True),
])
def test_the_anthropic_check_asks_the_sdk_only_without_a_key(monkeypatch, key, env, params, signed_in, problems, asked):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    if env:
        monkeypatch.setenv(env, "fake")
    calls = []
    # verify_provider takes modulus.cli.setup's name for it when that is loaded
    monkeypatch.setattr("modulus.cli.setup.anthropic_signed_in", lambda: calls.append(1) or signed_in)
    provider = ProviderConfig(name="p", type="anthropic", api_key=key, params=params)
    assert list(verify_provider({"p": provider}, {})) == problems
    assert bool(calls) == asked


def test_a_repeated_key_is_a_problem_with_its_file(tmp_path, monkeypatch):
    root = project(tmp_path, monkeypatch)
    flow = root / "flows" / "f.toml"
    flow.write_text(flow.read_text() + 'agent = "other"\n')
    assert "line 3" in load_project(root).errors["flows/f.toml"]
