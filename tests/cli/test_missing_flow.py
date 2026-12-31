# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus verify` and `modulus run` with a flow that isn't there, or that can't be read."""


def test_verify_and_run_name_a_flow_that_isnt_there_instead_of_crashing(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import modulus.cli.commands  # noqa: F401
    from modulus.cli.main import app

    (tmp_path / "modulus.toml").write_text("")
    (tmp_path / "flows").mkdir()
    (tmp_path / "flows/broken.toml").write_text("[node.a\n")
    monkeypatch.chdir(tmp_path)
    missing = CliRunner().invoke(app, ["verify", "nope"])
    assert missing.exit_code == 1 and "There is no flow called nope" in missing.output
    broken = CliRunner().invoke(app, ["verify", "broken"])
    assert broken.exit_code == 1 and "There is no flow" not in broken.output and broken.output.strip()
    every = CliRunner().invoke(app, ["run", "--all", "-p", "hi"])
    assert every.exit_code == 1 and "Name the flow" in every.output and not isinstance(every.exception, TypeError)
