# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A provider's type and a model taken from [vars] or the environment, and the folder a command started in."""
import os

from typer.testing import CliRunner

from modulus.cli.commands.verify import verify_project
from modulus.cli.main import app
from modulus.core.project import load_project

AGENT = """[agent]
llm = "main"

[provider.p]
type = "@var:PROVIDER"
api_key = "x"

[llm.main]
provider = "p"
model = "@var:MODEL_STRONG"

[embedding.e]
provider = "p"
model = "@env:TEST_EMBED_MODEL"
"""


def project(tmp_path, vars_text):
    (tmp_path / "modulus.toml").write_text(f"[vars]\n{vars_text}")
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "lead.toml").write_text(AGENT)
    return load_project(tmp_path)


def test_type_and_models_come_from_vars_and_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_EMBED_MODEL", "gemini-embedding-001")
    p = project(tmp_path, 'PROVIDER = "gemini"\nMODEL_STRONG = "gemini-3.1-pro-preview"\n')
    blocks = p.agents["lead"]
    assert blocks["provider"]["p"].type == "gemini"
    assert blocks["llm"]["main"].model == "gemini-3.1-pro-preview"
    assert blocks["embedding"]["e"].model == "gemini-embedding-001"
    assert verify_project(p) == []


def test_missing_references_are_reported_by_name(tmp_path, monkeypatch):
    monkeypatch.delenv("TEST_EMBED_MODEL", raising=False)
    problems = "\n".join(verify_project(project(tmp_path, "")))
    assert "type = \"@var:PROVIDER\", but modulus.toml's [vars] has no PROVIDER" in problems
    assert "model = \"@var:MODEL_STRONG\", but modulus.toml's [vars] has no MODEL_STRONG" in problems
    assert "the environment variable TEST_EMBED_MODEL isn't set" in problems


def test_commands_remember_the_folder_they_started_in(tmp_path, monkeypatch):
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "modulus.toml").write_text("[vars]\n")
    (tmp_path / "repo").mkdir()
    monkeypatch.chdir(tmp_path / "repo")
    monkeypatch.delenv("MODULUS_CWD", raising=False)
    CliRunner().invoke(app, ["--project", str(tmp_path / "proj"), "verify"])
    assert os.environ["MODULUS_CWD"] == str(tmp_path / "repo")
    assert os.getcwd() == str(tmp_path / "proj")
