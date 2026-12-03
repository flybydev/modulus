# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import pytest


@pytest.fixture(autouse=True)
def runs_in_a_temporary_folder(tmp_path_factory, monkeypatch):
    """Run files (modulus.core.runs) go to a temporary folder, not the folder the tests run in."""
    from modulus.core import runs
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path_factory.mktemp("runs"))
