# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The project's secret store, and `@secret:NAME` wherever `@env:NAME` works."""
import stat

import pytest

from modulus.cli.commands.verify import verify_project
from modulus.core.build import provider_key, resolve_value
from modulus.core.crash import scrub_secrets
from modulus.core.models import FlowConfig
from modulus.core.project import load_project
from modulus.core.secrets import (
    SECRETS_DIR,
    delete_secret,
    get_secret,
    list_secrets,
    resolve,
    secret_values,
    set_secret,
)
from tests.test_nodes import node
from tests.test_nodes import project as node_project


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_a_secret_is_kept_in_a_file_only_its_owner_can_read():
    set_secret("OPENAI_API_KEY", "sk-abc123456789")
    path = SECRETS_DIR / "OPENAI_API_KEY"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert get_secret("OPENAI_API_KEY") == "sk-abc123456789"
    set_secret("OPENAI_API_KEY", "sk-replaced1234567")
    assert get_secret("OPENAI_API_KEY") == "sk-replaced1234567" and stat.S_IMODE(path.stat().st_mode) == 0o600
    # No half-written temporary file is left behind, and names are all that a listing gives back
    assert list_secrets() == ["OPENAI_API_KEY"] and sorted(p.name for p in path.parent.iterdir()) == [".gitignore", "OPENAI_API_KEY"]
    # The folder ignores itself, so a key can't be committed even where the project's own ignore file misses .modulus/
    assert (path.parent / ".gitignore").read_text() == "*\n"
    assert delete_secret("OPENAI_API_KEY") and not delete_secret("OPENAI_API_KEY")
    assert get_secret("OPENAI_API_KEY") is None and list_secrets() == []


@pytest.mark.parametrize("name", ["../x", "a/b", ".hidden", "1abc", "", "has space", "x" * 65])
def test_a_name_can_never_reach_outside_the_store(name):
    with pytest.raises(ValueError, match="starts with a letter"):
        set_secret(name, "value")
    assert get_secret(name) is None and not delete_secret(name)


def test_a_secret_is_one_non_empty_line():
    for bad in ("", "a\nb"):
        with pytest.raises(ValueError, match="single non-empty line"):
            set_secret("TOKEN", bad)
    assert not (SECRETS_DIR / "TOKEN").exists()
    set_secret("TOKEN", "abc\n")
    assert get_secret("TOKEN") == "abc"


def test_a_secret_reference_resolves_like_an_environment_one(monkeypatch):
    set_secret("MY_KEY", "s3cret-value")
    assert resolve_value("@secret:MY_KEY", {}) == "s3cret-value" and resolve("@secret:MY_KEY") == "s3cret-value"
    assert resolve_value("@secret:NOPE", {}) is None and resolve("plain") is None
    # A var can hold the reference, and so can a provider's key
    from modulus.core.models import VarsConfig
    config = {"vars": {"vars": VarsConfig({"K": "@secret:MY_KEY"})}}
    assert resolve_value("@var:K", config) == "s3cret-value"

    class Provider:
        api_key, type = "@secret:MY_KEY", "openai"
    assert provider_key(Provider, config) == "s3cret-value"


def test_a_project_resolves_secrets_from_its_own_store(tmp_path):
    set_secret("MY_KEY", "s3cret-value")
    (tmp_path / "modulus.toml").write_text("[vars]\n")
    project = load_project(tmp_path)
    assert project.resolve("@secret:MY_KEY") == "s3cret-value" and project.resolve("@secret:NOPE") is None


def test_a_node_setting_can_be_a_secret(tmp_path, monkeypatch):
    from modulus.core.resources.flow import Flow
    set_secret("SUFFIX", "!!")
    folder = tmp_path / "nodes/reverse"
    folder.mkdir(parents=True)
    (folder / "node.toml").write_text('[node]\nname = "reverse"\n[[field]]\nkey = "suffix"\nkind = "secret"\n')
    (folder / "node.py").write_text("def run(input, config, ctx):\n    return input + config['suffix']\n")
    types = node_project(tmp_path, monkeypatch)
    assert types.get("reverse") and not types.errors
    flow = Flow(FlowConfig("f", steps={"r": node("r", "reverse", suffix="@secret:SUFFIX")}), {}, types, tmp_path)
    assert flow.run("abc").output == "abc!!"


def test_verify_says_which_secret_is_missing(tmp_path):
    (tmp_path / "modulus.toml").write_text("[vars]\n")
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.toml").write_text(
        '[agent]\nllm = "m"\n[provider.p]\ntype = "openai"\napi_key = "@secret:MISSING_KEY"\n[llm.m]\nprovider = "p"\nmodel = "x"\n')
    problems = verify_project(load_project(tmp_path))
    assert any("api_key" in p and "no secret named MISSING_KEY" in p for p in problems), problems
    set_secret("MISSING_KEY", "now-it-is-set")
    assert not any("MISSING_KEY" in p for p in verify_project(load_project(tmp_path)))


def test_stored_values_are_scrubbed_from_crash_text():
    set_secret("MY_KEY", "s3cret-value")
    assert secret_values() == ["s3cret-value"]
    assert "s3cret-value" not in scrub_secrets("boom: key was s3cret-value, retrying")
    assert "<redacted:secret>" in scrub_secrets("boom: key was s3cret-value")


def editor(tmp_path):
    import http.client
    import json
    import threading

    from modulus.editor.server import serve
    (tmp_path / "modulus.toml").write_text("")
    server = serve(tmp_path, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def call(method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(method, path, body=json.dumps(body) if body is not None else None, headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read().decode()
        return response.status, raw

    return server, call


def test_the_editor_takes_a_secret_in_and_only_ever_gives_names_back(tmp_path):
    import json
    server, call = editor(tmp_path)
    try:
        status, raw = call("POST", "/api/secrets", {"name": "OPENAI_API_KEY", "value": "sk-very-secret-1234"})
        assert status == 200 and json.loads(raw) == {"names": ["OPENAI_API_KEY"]} and "sk-very" not in raw
        assert get_secret("OPENAI_API_KEY") == "sk-very-secret-1234"
        status, raw = call("GET", "/api/secrets")
        assert json.loads(raw) == {"names": ["OPENAI_API_KEY"]}
        status, raw = call("GET", "/api/project")
        assert json.loads(raw)["secrets"] == ["OPENAI_API_KEY"] and "sk-very" not in raw
        # The editor's file API must not be a way to read one back
        for path in (".modulus/secrets/OPENAI_API_KEY", "./.modulus/secrets/../secrets/OPENAI_API_KEY"):
            status, raw = call("GET", f"/api/file?path={path}")
            assert status == 400 and "sk-very" not in raw
        assert call("POST", "/api/secrets", {"name": "../evil", "value": "x"})[0] == 400
        assert call("POST", "/api/secrets", {"name": "OK_NAME", "value": ""})[0] == 400
        status, raw = call("POST", "/api/secrets/delete", {"name": "OPENAI_API_KEY"})
        assert status == 200 and json.loads(raw) == {"names": []}
        assert call("POST", "/api/secrets/delete", {"name": "OPENAI_API_KEY"})[0] == 404
    finally:
        server.shutdown()
        server.server_close()
