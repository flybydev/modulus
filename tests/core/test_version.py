# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for modulus/core/version.py."""
from importlib import metadata

from modulus.core import version


def test_a_checkouts_own_file_says_its_version_then_the_installed_package(tmp_path, monkeypatch):
    def not_installed(name):
        raise metadata.PackageNotFoundError(name)
    monkeypatch.setattr(version, "CHECKOUT", tmp_path)
    monkeypatch.setattr(metadata, "version", {"flyby-modulus": "0.1.0"}.__getitem__)
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.2.0"\n')
    assert version.modulus_version() == "0.2.0"
    (tmp_path / "pyproject.toml").unlink()
    assert version.modulus_version() == "0.1.0"
    monkeypatch.setattr(metadata, "version", not_installed)
    assert version.modulus_version() == ""
