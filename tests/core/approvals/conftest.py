# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Fixtures of the tests of approvals."""
import pytest
from code_tools.approvals import rule_commands


@pytest.fixture
def ask_mode(monkeypatch):
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    monkeypatch.setattr(rule_commands, "_listed", {})
