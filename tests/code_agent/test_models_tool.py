# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The `models` tool of the home project's agents: what each provider lists, with stand-ins for all of them."""
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from modulus.cli.commands.init import init_home
from modulus.core.build import build_flows, load_function
from modulus.core.packs.code_pack import HOME_TEMPLATE
from modulus.core.project import load_project
from modulus.core.resources import provider as providers
from modulus.core.resources.registry import BACKENDS
from modulus.core.setup_detect import check_provider, local_models

KEY = "a-key-of-no-known-shape-4711"
CLASSES = {"openai": "OpenAIProvider", "anthropic": "AnthropicProvider", "gemini": "GeminiProvider",
           "vertex": "VertexProvider", "vllm": "VLLMProvider"}


def models(only=""):
    return load_function(f"{HOME_TEMPLATE}/functions/code_tools/models.models")(only)


@pytest.fixture
def lists(tmp_path, monkeypatch):
    """Sets what each provider type lists: names, or a function that gives them (or raises, or hangs)."""
    for name in {n for b in BACKENDS.values() for n in b.key_env}:
        monkeypatch.delenv(name, raising=False)
    for backend in BACKENDS.values():
        assert backend.provider     # imports its SDK, which on a busy machine takes longer than a test's WAIT
    monkeypatch.chdir(tmp_path)
    answers: dict[str, Any] = {}

    def listed(kind, field):
        answer = answers[kind]
        return [SimpleNamespace(**{field: n}) for n in (answer() if callable(answer) else answer)]

    def connect(kind):
        def make(self):
            client = SimpleNamespace(models=SimpleNamespace(
                list=lambda: listed(kind, "name" if kind in ("gemini", "vertex") else "id")))
            client.with_options = lambda **options: client
            self._client = client
            if kind in ("gemini", "vertex"):
                # Sent to Google as the request's deadline, in milliseconds here: under 10 seconds can be refused
                assert self.http_options().timeout >= 10_000
        return make
    for kind, name in CLASSES.items():
        monkeypatch.setattr(getattr(providers, name), "connect", connect(kind))
    monkeypatch.setattr(providers.OllamaProvider, "get_client", lambda self, timeout=None: SimpleNamespace(
        list=lambda: SimpleNamespace(models=listed("ollama", "model"))))
    return answers


def write(folder, project="", **agents):
    """A project with an agent for each provider block given."""
    (folder / "agents").mkdir()
    (folder / "modulus.toml").write_text(project or "[vars]\n")
    for name, block in agents.items():
        (folder / "agents" / f"{name}.toml").write_text(
            f'[agent]\nprompt = "x"\nllm = "m"\n[provider.p]\n{block}\n[llm.m]\nprovider = "p"\nmodel = "used-{name}"\n')


def test_every_backend_says_what_it_lists_or_why_it_cannot(tmp_path, lists):
    lists.update(openai=["gpt-new", "priced-here"], anthropic=["claude-opus-5-5"], gemini=["models/gemini-4-carbon"],
                 vertex=["publishers/google/models/gemini-9"], ollama=["qwen3:14b"], vllm=["Qwen/Qwen3"])
    write(tmp_path, '[vars]\n[prices]\n"priced-here" = { input = 0.5, output = 3 }\n',
          **{f"a{n}": f'type = "{kind}"' for n, kind in enumerate(BACKENDS)})
    known = "- claude-opus-5-5: $4 in, $20 out"
    expected = {
        "openai": ["openai: lists 2 models", "- priced-here: $0.5 in, $3 out", "- no price known: gpt-new"],
        "anthropic": ["anthropic: lists 1 model", known],
        "gemini": ["gemini: lists 1 model", "- gemini-4-carbon: $4 in, $20 out"],
        "vertex": ["vertex: lists 1 model", "- no price known: gemini-9"],
        "ollama": ["ollama: lists 1 model", "- no price known: qwen3:14b"],
        "vllm": ["vllm: lists 1 model", "- no price known: Qwen/Qwen3"],
        "anthropic-vertex": ["couldn't be asked (Vertex AI has no list", known, "used-a"],
        "claude_code": ["couldn't be asked (Claude Code has no command", known, "used-a"],
    }
    assert set(expected) == set(BACKENDS), "a new backend needs a row here"
    everything = models()
    sections = {s.split(":")[0]: s for s in everything.split("\n\n")[1:]}
    wrong = [(kind, part, sections.get(kind)) for kind, parts in expected.items() for part in parts
             if part not in sections.get(kind, "")]
    assert not wrong
    assert "isn't listed here may still exist" in everything
    # Only one provider, and only part of a name
    assert models("OpenAI").count("lists") == 1 and "gpt-new" in models("openai")
    assert "gemini-9" in models("Gemini-9") and "gpt-new" not in models("gemini-9")
    # Setup asks the same way
    assert local_models("vllm", "http://x/v1") == ["Qwen/Qwen3"] and local_models("ollama", "http://x") == ["qwen3:14b"]
    assert [check_provider(k, KEY) for k in ("openai", "anthropic", "gemini", "vertex")] == [None] * 4


def test_a_provider_that_fails_or_hangs_leaves_the_others_and_all_are_asked_at_once(tmp_path, lists, monkeypatch):
    together, never = threading.Barrier(2, timeout=5), threading.Event()

    def refused():
        raise ConnectionError("connection refused")
    lists.update(openai=lambda: together.wait() * 0 or ["gpt-new"], vllm=lambda: together.wait() * 0 or ["local-one"],
                 ollama=refused, gemini=lambda: never.wait(30) and [])
    tool = load_function(f"{HOME_TEMPLATE}/functions/code_tools/models.models")
    monkeypatch.setitem(tool.__globals__, "WAIT", 1.0)
    # From a profile, and from a key alone: set up, though no agent uses them now
    write(tmp_path, f'[vars]\nKIND = "ollama"\nGEMINI_API_KEY = "{KEY}"\n[profile.other]\nKIND = "vllm"\n',
          hosted='type = "openai"', switched='type = "@var:KIND"')
    try:
        said = tool()
    finally:
        never.set()
    assert "gpt-new" in said and "local-one" in said
    assert "ollama: couldn't be asked (ConnectionError: connection refused)" in said and "used-switched" in said
    assert "gemini: couldn't be asked (no answer within" in said and "gemini-4-carbon" in said
    assert models("anthropic") == "anthropic isn't set up in this project. Set up: gemini, ollama, openai, vllm"


def test_no_key_or_password_is_in_the_result(tmp_path, lists):
    password, shaped = "p%40ss-word", "sk-" + "x" * 40

    def refused():
        # A key at the place where the message is cut, in an address and as the library decoded it
        raise ValueError(f"{KEY} at http://me:{password}@box, p@ss-word {'.' * 181} {shaped}")
    lists.update(openai=refused, vllm=["fine"])
    address = f'base_url = "http://me:{password}@box:1/v1?token={KEY}"'
    write(tmp_path, hosted=f'type = "openai"\napi_key = "{KEY}"\n{address}', local=f'type = "vllm"\n{address}',
          query='type = "vllm"\nbase_url = "http://box:2/v1?token=an@at-sign"')
    said = models()
    assert "openai at box:1/v1: couldn't be asked (ValueError: [key] at" in said and "vllm at box:1/v1: lists" in said
    assert not [s for s in (KEY, password, "p@ss-word", "sk-x", "at-sign") if s in said], said


def test_the_agents_that_write_or_answer_about_models_have_it(tmp_path, monkeypatch):
    init_home(tmp_path / "home")
    monkeypatch.chdir(tmp_path / "home")
    _, agents, _ = build_flows(load_project("."), ["modulus", "building"])
    assert [name for name in ("modulus", "code", "flow") if "models" not in agents[name].tools] == []
