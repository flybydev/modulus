# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import pytest


@pytest.fixture(autouse=True)
def runs_in_a_temporary_folder(tmp_path_factory, monkeypatch):
    """Run files (modulus.core.runs) go to a temporary folder, not the folder the tests run in."""
    from modulus.core import runs
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path_factory.mktemp("runs"))


@pytest.fixture(autouse=True)
def a_google_cloud_project(monkeypatch, tmp_path_factory):
    """The home template uses Vertex AI, which needs a project; tests don't depend on this machine's gcloud setup."""
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path_factory.mktemp("gcloud")))


@pytest.fixture(autouse=True)
def clean_modulus_cwd(monkeypatch):
    """Tests must not inherit MODULUS_CWD from a parent `modulus code` process."""
    monkeypatch.delenv("MODULUS_CWD", raising=False)
