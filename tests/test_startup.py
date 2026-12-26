# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What starting Modulus imports: provider SDKs, the web stack and the chat's screen load when they're used."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from modulus.core.live import LiveDeployment, ReloadError
from modulus.core.project import load_project
from modulus.core.resources import provider as providers
from modulus.core.resources.registry import BACKENDS, get_backend
from tests.test_live import project

ROOT = Path(__file__).resolve().parent.parent
SDKS = {"anthropic", "openai", "google.genai", "ollama"}
HEAVY = SDKS | {"fastapi", "uvicorn", "textual", "numpy", "httpx", "pydantic"}


def _loaded_after(code: str) -> set[str]:
    """Which of the heavy packages a new Python has imported after running `code`."""
    script = f"{code}\nimport json, sys\nprint(json.dumps([m for m in {sorted(HEAVY)!r} if m in sys.modules]))"
    done = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return set(json.loads(done.stdout.splitlines()[-1]))


def test_importing_the_cli_loads_no_sdk_or_web_stack():
    loaded = _loaded_after("import modulus.cli.main")
    assert not loaded, f"importing modulus.cli.main loads {sorted(loaded)}: import them where they're used"


def test_building_a_provider_loads_only_its_own_sdk():
    loaded = _loaded_after(
        "from modulus.core.build import build_llms, build_providers\n"
        "from modulus.core.models import LLMConfig, ProviderConfig\n"
        "config = {'provider': {'p': ProviderConfig(name='p', type='openai', api_key='k', params={})},\n"
        "          'llm': {'m': LLMConfig(name='m', provider='p', model='gpt-x', temperature=None, max_tokens=None,\n"
        "                                 params={})}}\n"
        "build_llms(config, build_providers(config))\n")
    assert loaded & SDKS == {"openai"}


@pytest.mark.parametrize("name", sorted(BACKENDS))
def test_every_backend_names_classes_that_exist(name):
    backend = get_backend(name)
    assert backend.provider.__name__ == backend.provider_name
    assert (backend.llm.__name__ if backend.llm else None) == backend.llm_name
    assert (backend.embedding.__name__ if backend.embedding else None) == backend.embedding_name


def test_a_missing_sdk_is_a_problem_that_names_the_package(tmp_path, monkeypatch):
    # None in sys.modules makes `import ollama` fail as it does when the package isn't installed
    monkeypatch.setitem(sys.modules, "ollama", None)
    monkeypatch.delitem(sys.modules, "modulus.core.resources.provider.ollama_provider", raising=False)
    monkeypatch.delattr(providers, "OllamaProvider", raising=False)
    with pytest.raises(ReloadError) as failed:
        LiveDeployment("default", project(tmp_path, monkeypatch)).start()
    assert "pip install 'ollama'" in failed.value.problems[0]


def test_a_repeated_key_is_a_problem_with_its_file(tmp_path, monkeypatch):
    root = project(tmp_path, monkeypatch)
    flow = root / "flows" / "f.toml"
    flow.write_text(flow.read_text() + 'agent = "other"\n')
    assert "line 3" in load_project(root).errors["flows/f.toml"]
