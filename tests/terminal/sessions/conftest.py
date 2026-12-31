# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Fixtures of the tests of the chat's sessions."""
import pytest

from modulus.terminal.sessions import jobs, reporting
from tests.support.jobs import LOOKS


@pytest.fixture
def quick_outcomes(monkeypatch):
    monkeypatch.setattr(reporting, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(reporting, "SETTLE_SECONDS", 0.2)


@pytest.fixture
def quick_jobs(monkeypatch):
    monkeypatch.setattr(reporting, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(reporting, "SETTLE_SECONDS", 0.2)
    monkeypatch.setattr(jobs, "LOOK_SECONDS", 0.1)
    look = jobs.Jobs.look

    def counted(self):
        before = self._looked
        look(self)
        LOOKS[self.session] += self._looked != before
    monkeypatch.setattr(jobs.Jobs, "look", counted)
