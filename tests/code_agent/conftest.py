# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Fixtures of the code agent's tests."""
import shutil

import pytest

from tests.support.working_flow import scripted_working_flow


@pytest.fixture
def working_flow(tmp_path, repo, monkeypatch, home_template):
    home = tmp_path / "home"
    shutil.copytree(home_template, home)
    monkeypatch.chdir(home)
    return scripted_working_flow(home)
