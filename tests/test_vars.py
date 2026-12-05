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


def test_vertex_without_a_project_is_caught_before_anything_runs(tmp_path, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    agent = AGENT.replace('api_key = "x"\n', 'project = "@var:GCP_PROJECT"\n').replace("[embedding.e]", "[embedding.unused]")
    (tmp_path / "modulus.toml").write_text('[vars]\nPROVIDER = "vertex"\nMODEL_STRONG = "m"\nGCP_PROJECT = ""\n')
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "lead.toml").write_text(agent)
    monkeypatch.setenv("TEST_EMBED_MODEL", "e")
    problems = "\n".join(verify_project(load_project(tmp_path)))
    assert "needs a Google Cloud project: set project (GCP_PROJECT in modulus.toml)" in problems

    (tmp_path / "modulus.toml").write_text('[vars]\nPROVIDER = "vertex"\nMODEL_STRONG = "m"\nGCP_PROJECT = "p"\n')
    assert not any("Google Cloud project" in p for p in verify_project(load_project(tmp_path)))


def test_init_takes_the_google_cloud_project_from_the_credentials(tmp_path, monkeypatch):
    import json
    from modulus.cli.commands.init import init_home

    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    gcloud = tmp_path / "gcloud"
    gcloud.mkdir()
    (gcloud / "application_default_credentials.json").write_text(json.dumps({"quota_project_id": "my-proj"}))
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(gcloud))
    init_home(tmp_path / "home")
    assert 'GCP_PROJECT = "my-proj"' in (tmp_path / "home" / "modulus.toml").read_text()
