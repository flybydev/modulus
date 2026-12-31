# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Fixtures of the tests of sessions."""
import pytest

from modulus.terminal.sessions import outcomes, reporting


@pytest.fixture
def quick_questions(live, monkeypatch):
    monkeypatch.setattr(reporting, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(reporting, "SETTLE_SECONDS", 0.3)
    # Only questions are counted here: how a request ended is a report too (tests/terminal/sessions/test_outcomes.py, also with questions)
    monkeypatch.setattr(outcomes, "push_outcome", lambda *args, **kwargs: None)
    # Approvals are asked, whatever the machine's own settings say
    monkeypatch.setenv("CODE_APPROVALS", "ask")
