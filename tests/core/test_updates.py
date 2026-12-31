# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The "update available" line: from PyPI's last answer, saved in the home project."""

import json

from modulus.core import updates


def _setup(tmp_path, monkeypatch, latest, current, checkout=None):
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path))
    monkeypatch.setenv("MODULUS_UPDATE_CHECK", "on")
    monkeypatch.delenv("CI", raising=False)
    cache = tmp_path / ".modulus" / "update-check.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"checked": 0, "latest": latest}))
    monkeypatch.setattr(updates, "installed", lambda: (current, checkout))
    # This process started on `current`
    monkeypatch.setattr(updates, "_running", [])


def test_a_newer_release_says_how_to_update(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, "0.34.0", "0.33.0")
    assert updates.notice() == ("Update available: 0.34.0 (you have 0.33.0): /update installs it and restarts, "
                                "keeping the conversation")


def test_a_checkout_is_told_to_pull(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, "0.34.0", "0.33.0", checkout=tmp_path / "modulus")
    assert "git pull in" in updates.notice()


def test_the_same_or_an_older_release_says_nothing(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, "0.33.0", "0.33.0")
    assert updates.notice() is None
    _setup(tmp_path / "b", monkeypatch, "0.9.0", "0.33.0")
    assert updates.notice() is None


def test_it_can_be_turned_off_and_is_off_in_ci(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, "0.34.0", "0.33.0")
    monkeypatch.setenv("MODULUS_UPDATE_CHECK", "off")
    assert updates.notice() is None
    monkeypatch.setenv("MODULUS_UPDATE_CHECK", "on")
    monkeypatch.setenv("CI", "1")
    assert updates.notice() is None


def test_pypi_is_asked_at_most_once_a_day(tmp_path, monkeypatch):
    import time

    _setup(tmp_path, monkeypatch, "0.34.0", "0.33.0")
    started = []
    monkeypatch.setattr(updates.threading, "Thread", lambda **kw: started.append(kw) or type("T", (), {"start": lambda s: None})())
    (tmp_path / ".modulus" / "update-check.json").write_text(json.dumps({"checked": time.time(), "latest": "0.34.0"}))
    updates.check_in_background()
    assert not started
    (tmp_path / ".modulus" / "update-check.json").write_text(json.dumps({"checked": 0, "latest": "0.34.0"}))
    updates.check_in_background()
    assert len(started) == 1


def test_an_upgrade_uses_what_installed_modulus(monkeypatch, tmp_path):
    import sys

    monkeypatch.setattr(updates, "installed", lambda: ("0.33.0", tmp_path / "checkout"))
    command, how = updates.upgrade_command()
    assert command[:2] == ["git", "-C"] and command[-2:] == ["pull", "--ff-only"] and "checkout" in how

    monkeypatch.setattr(updates, "installed", lambda: ("0.33.0", None))
    monkeypatch.setattr(updates.sys, "prefix", "/Users/me/.local/share/uv/tools/flyby-modulus")
    monkeypatch.setattr(updates.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert updates.upgrade_command()[0] == ["uv", "tool", "upgrade", "--refresh", "flyby-modulus"]

    monkeypatch.setattr(updates.sys, "prefix", "/opt/homebrew/opt/python@3.15")
    monkeypatch.setattr(updates.sysconfig, "get_path", lambda name: str(tmp_path))
    (tmp_path / "EXTERNALLY-MANAGED").write_text("")
    command = updates.upgrade_command()[0]
    assert command[:6] == [sys.executable, "-m", "pip", "install", "--upgrade", "--no-cache-dir"]
    assert command[-1] == "--break-system-packages"


def test_a_failed_upgrade_says_what_failed(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(updates, "installed", lambda: ("0.33.0", None))
    monkeypatch.setattr(updates, "upgrade_command", lambda: (["pip", "install"], "pip"))
    monkeypatch.setattr(updates.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="no network"))
    ok, said = updates.upgrade()
    assert not ok and "failed" in said and "no network" in said


def test_an_upgrade_that_finds_nothing_newer_says_when_pypi_knows_better(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(updates, "installed", lambda: ("0.35.0", None))
    monkeypatch.setattr(updates, "upgrade_command", lambda: (["pip", "install"], "pip"))
    monkeypatch.setattr(updates.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="0.35.0\n",
                                                                                 stderr=""))
    monkeypatch.setattr(updates, "latest_known", lambda: "0.36.0")
    ok, said = updates.upgrade()
    assert ok and "PyPI lists 0.36.0" in said and "try `modulus update` again" in said
    monkeypatch.setattr(updates, "latest_known", lambda: "0.35.0")
    assert updates.upgrade()[1].startswith("Modulus 0.35.0 is the newest")


def test_version_option_prints_the_version_without_touching_a_project(tmp_path, monkeypatch):
    from pathlib import Path

    from typer.testing import CliRunner

    import modulus.cli.commands  # noqa: F401
    from modulus.cli import main as cli_main
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(updates, "installed", lambda: ("9.8.7", None))
    for flag in ("--version", "-V"):
        result = CliRunner().invoke(cli_main.app, [flag])
        assert result.exit_code == 0 and result.output.strip() == "modulus 9.8.7"
    monkeypatch.setattr(updates, "installed", lambda: ("9.8.7", Path("/src/modulus")))
    assert "(editable, /src/modulus)" in CliRunner().invoke(cli_main.app, ["--version"]).output
    # The eager option answers before the home project would be created
    assert not (tmp_path / "home").exists()


def test_a_newer_version_installed_while_the_chat_runs_offers_a_restart(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, "0.41.1", "0.41.1")
    assert updates.running() == "0.41.1" and updates.notice() is None
    # modulus update, in another terminal
    monkeypatch.setattr(updates, "installed", lambda: ("0.42.0", None))
    assert updates.running() == "0.41.1"
    assert updates.notice() == ("Modulus 0.42.0 is installed (this session runs 0.41.1): /restart to use it, "
                                "keeping the conversation")
    # Said even with the PyPI check off: it's about this machine, not PyPI
    monkeypatch.setenv("MODULUS_UPDATE_CHECK", "off")
    assert "/restart" in updates.notice()
