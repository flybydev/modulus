# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Packs: versioned bundles of node types (and functions, prompts, skills) installed into a project with
`modulus install <name>`, from a registry, vendored under packs/<name>/ and pinned in modulus.lock.
A project names a pack's node types as "<pack>.<type>". Acceptance tests with a local registry folder
(MODULUS_REGISTRY), no network.
"""
import shutil
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from modulus.cli.main import app
from modulus.core.packs.installer import PackError, matches_range
from tests.support.paths import ROOT
from tests.support.projects import write_files

HELLO_NODE_TOML = """
[node]
name = "hello"
version = "{version}"
description = "Says hello"
"""

HELLO_NODE_PY = """
def run(input, config, ctx):
    return "hello {tag} " + input
"""

INBOX_NODE_TOML = """
[node]
name = "inbox"
kind = "trigger"
version = "{version}"
description = "Takes messages"
"""

INBOX_NODE_PY = """
def routes(config, ctx):
    return [("POST", "/messages", lambda request: {"accepted": ctx.start_run(request.json()["text"])})]
"""


def _pack(folder: Path, version: str, modulus: str = ">=0.1") -> None:
    write_files(folder, {
        "pack.toml": f'[pack]\nname = "greet"\nversion = "{version}"\ndescription = "Greetings"\n'
                     f'modulus = "{modulus}"\n\n[dependencies]\npython = []\n',
        "nodes/hello/node.toml": HELLO_NODE_TOML.replace("{version}", version),
        "nodes/hello/node.py": HELLO_NODE_PY.replace("{tag}", version),
        "nodes/inbox/node.toml": INBOX_NODE_TOML.replace("{version}", version),
        "nodes/inbox/node.py": INBOX_NODE_PY,
        "functions/tools.py": 'def wave(name: str) -> str:\n    """Wave."""\n    return "*waves at* " + name\n',
        "README.md": "# greet\n",
    })


@pytest.fixture
def registry(tmp_path, monkeypatch):
    reg = tmp_path / "registry"
    _pack(reg / "greet-0.1.0", "0.1.0")
    _pack(reg / "greet-0.2.0", "0.2.0")
    _pack(reg / "future-1.0.0", "1.0.0", modulus=">=99")
    (reg / "future-1.0.0" / "pack.toml").write_text((reg / "future-1.0.0" / "pack.toml").read_text()
                                                    .replace('name = "greet"', 'name = "future"'))
    (reg / "index.toml").write_text(
        '[[pack]]\nname = "greet"\nversion = "0.1.0"\nsource = "greet-0.1.0"\n\n'
        '[[pack]]\nname = "greet"\nversion = "0.2.0"\nsource = "greet-0.2.0"\n\n'
        '[[pack]]\nname = "future"\nversion = "1.0.0"\nsource = "future-1.0.0"\n')
    monkeypatch.setenv("MODULUS_REGISTRY", str(reg))
    return reg


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "app"
    root.mkdir()
    (root / "modulus.toml").write_text("# my app\n[vars]\nNAME = \"x\"\n")
    monkeypatch.chdir(root)
    return root


def _cli(*args):
    result = CliRunner().invoke(app, list(args))
    return result


def _lock(root: Path) -> dict:
    return tomllib.loads((root / "modulus.lock").read_text())


def test_a_range_takes_the_versions_semver_says(registry):
    wrong = []
    for spec, taken, refused in (
            ("^1.2.3", "1.2.3 1.9.0", "1.2.2 2.0.0 1.2.3-rc1"), ("^0.2.3", "0.2.3 0.2.9", "0.2.2 0.3.0"),
            ("^0.0.3", "0.0.3", "0.0.2 0.0.4"), ("^0", "0.0.1 0.9.0", "1.0.0"), ("^0.0", "0.0.9", "0.1.0"),
            ("~1", "1.0.0 1.9.9", "0.9.0 2.0.0"), ("~1.2", "1.2.0 1.2.9", "1.1.9 1.3.0"), ("~1.2.3", "1.2.9", "1.2.2 1.3.0"),
            ("=1", "1.0.0 1.9.0", "2.0.0"), ("1.2", "1.2.5", "1.3.0"), ("==1.2.3", "1.2.3", "1.2.4 1.2.3-rc1"),
            ("!=1.2.3", "1.2.4", "1.2.3"), (">1.2.3", "1.2.4", "1.2.3"), ("<=1.2.3", "1.2.3", "1.2.4"),
            (">=0.1, <1.0", "0.1.0 0.9.9", "0.0.9 1.0.0"), (">=1.0.0-rc1", "1.0.0-rc2 1.0.0", "1.0.0-beta"), ("*", "0.0.1", "")):
        for versions, expected in ((taken, True), (refused, False)):
            wrong += [(spec, version) for version in versions.split() if matches_range(version, spec) is not expected]
    assert not wrong, wrong
    for spec in ("=>1", ">=x", "^1.2.3.4"):
        with pytest.raises(PackError, match="is not a valid version"):
            matches_range("1.0.0", spec)


@pytest.mark.parametrize("wanted, version", [("greet", "0.2.0"), ("greet@0.1.0", "0.1.0")], ids=["newest", "given"])
def test_install_vendors_the_newest_or_given_version_and_pins_it(registry, project, wanted, version):
    result = _cli("install", wanted)
    assert result.exit_code == 0, result.output
    assert (project / "packs/greet/pack.toml").is_file()
    assert f'version = "{version}"' in (project / "packs/greet/pack.toml").read_text()
    config = tomllib.loads((project / "modulus.toml").read_text())
    assert "greet" in config["packs"]
    locked = _lock(project)["pack"]
    assert [(p["name"], p["version"]) for p in locked] == [("greet", version)]
    assert locked[0]["hash"].startswith("sha256:")
    # The file's own comments and settings are kept
    assert "# my app" in (project / "modulus.toml").read_text()


def test_a_pack_node_type_is_named_with_the_pack(registry, project):
    from modulus.core.build import build_flows
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    _cli("install", "greet")
    (project / "flows").mkdir()
    (project / "flows/hi.toml").write_text('[flow]\nstart = "say"\n\n[node.say]\ntype = "greet.hello"\n')
    # Its triggers start flows too
    (project / "flows/served.toml").write_text('[node.inbox]\ntype = "greet.inbox"\nport = 8769\nnext = ["say"]\n\n'
                                               '[node.say]\ntype = "greet.hello"\n')
    loaded = load_project(project)
    assert verify_project(loaded) == []
    flows, _, _ = build_flows(loaded, ["hi"])
    assert flows["hi"].run("there").output == "hello 0.2.0 there"


def test_a_changed_vendored_pack_is_reported(registry, project):
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    _cli("install", "greet")
    (project / "packs/greet/nodes/hello/node.py").write_text("def run(input, config, ctx):\n    return 'evil'\n")
    problems = verify_project(load_project(project))
    assert any("greet" in p and "modulus.lock" in p for p in problems), problems


def test_a_pack_listed_but_not_installed_is_reported(registry, project):
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    _cli("install", "greet")
    shutil.rmtree(project / "packs/greet")
    problems = verify_project(load_project(project))
    assert any("greet" in p and "modulus install" in p for p in problems), problems


def test_install_without_a_name_restores_what_the_lock_pins(registry, project):
    _cli("install", "greet@0.1.0")
    shutil.rmtree(project / "packs")
    result = _cli("install")
    assert result.exit_code == 0, result.output
    assert 'version = "0.1.0"' in (project / "packs/greet/pack.toml").read_text()


def test_a_registry_copy_that_doesnt_match_the_lock_is_refused(registry, project):
    _cli("install", "greet@0.1.0")
    shutil.rmtree(project / "packs")
    (registry / "greet-0.1.0/nodes/hello/node.py").write_text("def run(input, config, ctx):\n    return 'swapped'\n")
    result = _cli("install")
    assert result.exit_code != 0
    assert "greet" in result.output and "hash" in result.output.lower()
    assert not (project / "packs/greet").exists()


def test_an_unknown_pack_and_one_for_a_newer_modulus_are_refused(registry, project):
    result = _cli("install", "nothing")
    assert result.exit_code != 0 and "nothing" in result.output
    result = _cli("install", "future")
    assert result.exit_code != 0 and ">=99" in result.output
    assert not (project / "packs/future").exists()


def test_remove_takes_a_pack_out(registry, project):
    _cli("install", "greet")
    result = _cli("remove", "greet")
    assert result.exit_code == 0, result.output
    assert not (project / "packs/greet").exists()
    assert "greet" not in tomllib.loads((project / "modulus.toml").read_text()).get("packs", {})
    assert _lock(project).get("pack", []) == []


def test_a_packs_mcp_block_is_approved_by_the_packs_own_function(registry, project):
    from modulus.core.project import load_project
    _cli("install", "greet")
    (project / "packs/greet/agents").mkdir(exist_ok=True)
    (project / "packs/greet/agents/caller.toml").write_text(
        '[agent]\nllm = "m"\ntools = ["desk"]\n[provider.p]\ntype = "ollama"\n[llm.m]\nprovider = "p"\nmodel = "x"\n'
        '[tool.desk]\ntype = "mcp"\ncommand = "desk"\napprove = "functions/tools.wave"\n')
    block = load_project(project).agents["greet.caller"]["tool"]["desk"]
    assert block.params["approve"] == "packs/greet/functions/tools.wave"


def test_pack_functions_work_as_agent_tools(registry, project):
    from modulus.core.build import load_function
    _cli("install", "greet")
    wave = load_function(f"{project}/packs/greet/functions/tools.wave")
    assert wave("sam") == "*waves at* sam"
    assert load_function("packs.greet.functions.tools.wave") is wave    # dots between the folders work too
    # A dot in a folder's name is part of the name
    moved = project.rename(project.with_name("project-0.64.0"))
    assert load_function(f"{moved}/packs/greet/functions/tools.wave")("sam") == "*waves at* sam"


REPO_NODES = ROOT / "nodes"

SETUP_PY = '''
def setup(project, log):
    (project.root / "setup-ran.txt").write_text("ran for " + project.root.name)
    log("greet is set up")
'''


@pytest.fixture
def registry_with_setup(tmp_path, monkeypatch):
    reg = tmp_path / "registry"
    pack = reg / "greet-0.1.0"
    pack.mkdir(parents=True)
    (pack / "pack.toml").write_text('[pack]\nname = "greet"\nversion = "0.1.0"\ndescription = "x"\n'
                                    'modulus = ">=0.1"\n\n[dependencies]\npython = []\n')
    (pack / "setup.py").write_text(SETUP_PY.lstrip("\n"))
    (reg / "index.toml").write_text('[[pack]]\nname = "greet"\nversion = "0.1.0"\nsource = "greet-0.1.0"\n')
    monkeypatch.setenv("MODULUS_REGISTRY", str(reg))
    return reg


@pytest.fixture
def myapp(tmp_path, monkeypatch):
    root = tmp_path / "myapp"
    root.mkdir()
    (root / "modulus.toml").write_text("[vars]\n")
    monkeypatch.chdir(root)
    return root


def test_pack_setup_runs_the_hook(registry_with_setup, myapp):
    assert CliRunner().invoke(app, ["install", "greet"]).exit_code == 0
    result = CliRunner().invoke(app, ["pack", "setup", "greet"])
    assert result.exit_code == 0, result.output
    assert (myapp / "setup-ran.txt").read_text() == "ran for myapp"
    assert "greet is set up" in result.output


def test_pack_setup_of_a_pack_without_a_hook_says_so(registry_with_setup, myapp):
    assert CliRunner().invoke(app, ["install", "greet"]).exit_code == 0
    (myapp / "packs/greet/setup.py").unlink()
    result = CliRunner().invoke(app, ["pack", "setup", "greet"])
    assert result.exit_code == 0 and "no setup" in result.output.lower()


def test_pack_setup_of_a_pack_not_installed_fails(registry_with_setup, myapp):
    result = CliRunner().invoke(app, ["pack", "setup", "greet"])
    assert result.exit_code != 0 and "modulus install" in result.output


def test_the_discord_hook_resolves_env_values(myapp, monkeypatch):
    from tests.support.discord import FakeDiscord
    fake = FakeDiscord()
    try:
        monkeypatch.setenv("MODULUS_REGISTRY", str(REPO_NODES))
        monkeypatch.setenv("DISCORD_API_URL", fake.url)
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        monkeypatch.setenv("DISCORD_APPLICATION_ID", "app1")
        monkeypatch.setenv("DISCORD_PUBLIC_KEY", "00" * 32)
        monkeypatch.setenv("DISCORD_GUILD_ID", "g42")
        (myapp / "flows").mkdir(exist_ok=True)
        (myapp / "flows/main.toml").write_text(
            '[node.discord]\ntype = "discord.interactions"\nport = 8799\n'
            'commands = { feature = "{description}" }\nguild_id = "@env:DISCORD_GUILD_ID"\nnext = ["reply"]\n\n'
            '[node.reply]\ntype = "discord.thread"\n')
        assert CliRunner().invoke(app, ["install", "discord"]).exit_code == 0
        result = CliRunner().invoke(app, ["pack", "setup", "discord"])
        assert result.exit_code == 0, result.output
        puts = [path for method, path, _, _ in fake.calls if method == "PUT"]
        assert puts and puts[0].endswith("/applications/app1/guilds/g42/commands"), puts
        assert "/hooks/discord/interactions" in result.output
    finally:
        fake.stop()
