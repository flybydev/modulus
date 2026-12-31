# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A budget can only count what it has prices for. With a [budget] in modulus.toml, or a flow with
max_cost, every model the project's agents use needs a price (built in, in [prices], or on the llm
block); verify says which ones don't. And modulus.toml's [packs] and [pack_settings] are known
sections, not "unknown section" warnings.
"""
from pathlib import Path

import pytest

from modulus.core.project import load_project
from modulus.core.resources.llm.prices import price_for
from modulus.core.verify import verify_project

AGENT = """
[agent]
llm = "m"

[provider.hosted]
type = "openai"
api_key = "test-key"

[llm.m]
provider = "hosted"
model = "{model}"
"""


def _project(root: Path, modulus_toml: str, model: str = "mystery-model", flow_cost: str = "") -> Path:
    files = {
        "modulus.toml": modulus_toml,
        "agents/a.toml": AGENT.replace("{model}", model),
        "flows/f.toml": f'[flow]\nstart = "s"\n{flow_cost}\n[node.s]\nagent = "a"\n',
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.lstrip("\n"))
    return root


def test_a_budget_with_an_unpriced_model_is_reported(tmp_path):
    root = _project(tmp_path, "[vars]\n\n[budget]\nmonthly = 20.0\n")
    problems = verify_project(load_project(root))
    assert any("mystery-model" in p and "[prices]" in p for p in problems), problems


def test_a_flow_max_cost_with_an_unpriced_model_is_reported(tmp_path):
    root = _project(tmp_path, "[vars]\n", flow_cost="max_cost = 5.0\n")
    problems = verify_project(load_project(root))
    assert any("mystery-model" in p for p in problems), problems


def test_a_price_in_modulus_toml_satisfies_it(tmp_path):
    root = _project(tmp_path, '[vars]\n\n[budget]\nmonthly = 20.0\n\n[prices]\n'
                              '"mystery-model" = { input = 1.0, output = 2.0 }\n')
    assert verify_project(load_project(root)) == []


def test_a_built_in_price_satisfies_it(tmp_path):
    root = _project(tmp_path, "[vars]\n\n[budget]\nmonthly = 20.0\n", model="claude-sonnet-5-5")
    assert verify_project(load_project(root)) == []


def test_without_a_budget_or_max_cost_unpriced_models_are_fine(tmp_path):
    root = _project(tmp_path, "[vars]\n")
    assert verify_project(load_project(root)) == []


def test_pack_sections_are_known(tmp_path, capsys):
    root = _project(tmp_path, '[vars]\n\n[packs]\nhelper = "^0.1"\n\n[pack_settings]\nregistry = "/x"\n')
    load_project(root)
    assert "unknown section" not in capsys.readouterr().err


def test_a_local_model_needs_no_price(tmp_path):
    root = _project(tmp_path, "[budget]\nmonthly = 10\n")
    (root / "agents/a.toml").write_text(AGENT.replace("{model}", "qwen3:14b").replace('type = "openai"', 'type = "ollama"'))
    assert not any("has no price" in p for p in verify_project(load_project(root)))


@pytest.mark.parametrize("model, price", [
    ("gemini-4-hydrogen", {"input": 1.50, "output": 7.50}),
    ("gemini-4-neon", {"input": 3.00, "output": 15.00}),
    ("gemini-4-carbon", {"input": 4.00, "output": 20.00}),
])
def test_gemini_4_models_are_priced(model, price):
    found = price_for(model, {})
    assert found is not None
    assert found["input"] == price["input"] and found["output"] == price["output"]
