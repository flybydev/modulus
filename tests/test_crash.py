# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import importlib.util
import json
from pathlib import Path

import click
import pytest

from modulus.core import crash
import modulus.main as main_mod


def _load_coder_module():
    path = Path(__file__).resolve().parents[1] / "modulus" / "templates" / "home" / "functions" / "code.py"
    spec = importlib.util.spec_from_file_location("test_coder_crash_mod", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_record_and_read_crash_log(tmp_path, monkeypatch):
    monkeypatch.setenv("MODULUS_CWD", "/tmp/my-repo")
    try:
        raise ValueError("something broke")
    except ValueError as exc:
        saved = crash.record_crash(type(exc), exc, exc.__traceback__, project_root=tmp_path, command=["modulus", "code"])

    assert saved is not None
    assert saved.is_file()
    data = json.loads(saved.read_text(encoding="utf-8"))
    assert data["exception_type"] == "ValueError"
    assert data["exception_message"] == "something broke"
    assert data["cwd"] == "/tmp/my-repo"
    assert data["command"] == ["modulus", "code"]
    assert "ValueError: something broke" in data["traceback"]

    latest = crash.latest_crash(project_root=tmp_path, cwd="/tmp/my-repo")
    assert latest is not None
    assert latest["id"] == data["id"]

    by_prefix = crash.read_crash(data["id"][:12], project_root=tmp_path)
    assert by_prefix is not None
    assert by_prefix["id"] == data["id"]

    assert crash.latest_crash(project_root=tmp_path, cwd="/tmp/other-repo") is None


def test_scrub_secrets_redacts_keys_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "supersecretvalue123456")
    try:
        raise RuntimeError(
            "failed with supersecretvalue123456 and sk-ant-api03-abcdef1234567890 and Bearer tok_1234567890abcdef"
        )
    except RuntimeError as exc:
        saved = crash.record_crash(type(exc), exc, exc.__traceback__, project_root=tmp_path)

    assert saved is not None
    raw = saved.read_text(encoding="utf-8")
    assert "supersecretvalue123456" not in raw
    assert "sk-ant-api03-abcdef1234567890" not in raw
    assert "tok_1234567890abcdef" not in raw
    assert "<redacted:ANTHROPIC_API_KEY>" in raw


def test_prune_keeps_max_crashes(tmp_path, monkeypatch):
    monkeypatch.setattr(crash, "MAX_CRASHES", 3)
    for i in range(5):
        try:
            raise RuntimeError(f"boom {i}")
        except RuntimeError as exc:
            crash.record_crash(type(exc), exc, exc.__traceback__, project_root=tmp_path)

    files = list((tmp_path / ".modulus" / "crashes").glob("*.json"))
    assert len(files) == 3


def test_main_records_uncaught_exception_and_skips_normal_exits(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "modulus.toml").write_text("", encoding="utf-8")

    def boom():
        raise RuntimeError("unexpected crash")

    monkeypatch.setattr(main_mod, "app", boom)
    with pytest.raises(RuntimeError, match="unexpected crash"):
        main_mod.main()

    err = capsys.readouterr().err
    assert "[modulus] crash log saved to" in err
    crashes = crash.list_crashes(project_root=tmp_path)
    assert len(crashes) == 1
    assert crashes[0]["exception_type"] == "RuntimeError"

    # Normal exits must not create crash logs
    for exc_factory in (lambda: SystemExit(0), lambda: KeyboardInterrupt(), lambda: click.exceptions.Exit(1)):
        def normal_exit(f=exc_factory):
            raise f()
        monkeypatch.setattr(main_mod, "app", normal_exit)
        with pytest.raises((SystemExit, KeyboardInterrupt, click.exceptions.Exit)):
            main_mod.main()

    assert len(crash.list_crashes(project_root=tmp_path)) == 1


def test_coder_now_and_read_crash_log(tmp_path, monkeypatch):
    project_root = tmp_path / "home"
    project_root.mkdir()
    (project_root / "modulus.toml").write_text("", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()

    monkeypatch.chdir(project_root)
    monkeypatch.setenv("MODULUS_CWD", str(repo))

    try:
        raise AttributeError("'Event' object has no attribute 'response'")
    except AttributeError as exc:
        crash.record_crash(type(exc), exc, exc.__traceback__, project_root=project_root, command=["modulus", "code"])

    code_mod = _load_coder_module()
    now_text = code_mod.now()
    assert "Recent crash log:" in now_text
    assert "AttributeError" in now_text
    assert "read_crash_log" in now_text

    report = code_mod.read_crash_log()
    assert "Exception: AttributeError: 'Event' object has no attribute 'response'" in report
    assert "Traceback (most recent call last):" in report

    listing = code_mod.read_crash_log(list_recent=True)
    assert "AttributeError" in listing
