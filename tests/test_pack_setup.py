# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus pack setup <name>` runs an installed pack's setup hook (setup.py's setup(project, log)): for
the discord pack, registering its commands with Discord. And the discord hook reads the values it
needs the way flows write them, @env: included.
"""
from pathlib import Path

import pytest
from typer.testing import CliRunner

from modulus.cli.main import app

REPO_NODES = Path(__file__).resolve().parent.parent / "nodes"

SETUP_PY = '''
def setup(project, log):
    (project.root / "setup-ran.txt").write_text("ran for " + project.root.name)
    log("greet is set up")
'''


@pytest.fixture
def registry(tmp_path, monkeypatch):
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
def project(tmp_path, monkeypatch):
    root = tmp_path / "myapp"
    root.mkdir()
    (root / "modulus.toml").write_text("[vars]\n")
    monkeypatch.chdir(root)
    return root


def test_pack_setup_runs_the_hook(registry, project):
    assert CliRunner().invoke(app, ["install", "greet"]).exit_code == 0
    result = CliRunner().invoke(app, ["pack", "setup", "greet"])
    assert result.exit_code == 0, result.output
    assert (project / "setup-ran.txt").read_text() == "ran for myapp"
    assert "greet is set up" in result.output


def test_pack_setup_of_a_pack_without_a_hook_says_so(registry, project):
    assert CliRunner().invoke(app, ["install", "greet"]).exit_code == 0
    (project / "packs/greet/setup.py").unlink()
    result = CliRunner().invoke(app, ["pack", "setup", "greet"])
    assert result.exit_code == 0 and "no setup" in result.output.lower()


def test_pack_setup_of_a_pack_not_installed_fails(registry, project):
    result = CliRunner().invoke(app, ["pack", "setup", "greet"])
    assert result.exit_code != 0 and "modulus install" in result.output


def test_the_discord_hook_resolves_env_values(project, monkeypatch):
    from tests.test_pack_discord import FakeDiscord
    fake = FakeDiscord()
    try:
        monkeypatch.setenv("MODULUS_REGISTRY", str(REPO_NODES))
        monkeypatch.setenv("DISCORD_API_URL", fake.url)
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        monkeypatch.setenv("DISCORD_APPLICATION_ID", "app1")
        monkeypatch.setenv("DISCORD_PUBLIC_KEY", "00" * 32)
        monkeypatch.setenv("DISCORD_GUILD_ID", "g42")
        (project / "flows").mkdir(exist_ok=True)
        (project / "flows/main.toml").write_text(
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
