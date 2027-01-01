# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Fixtures of the tests of approvals: the classifier, the panes and the folders a command may write in."""
import tempfile
from types import SimpleNamespace

import pytest
from code_tools import state
from code_tools.approvals import classifier as classifier_module
from code_tools.approvals import classifier_facts, delete_targets
from code_tools.coordination import rex

from modulus.core.sessions.bus import with_session_context
from tests.support.approvals import Classifier


@pytest.fixture
def classifier(monkeypatch):
    def use(*replies):
        fake = Classifier(*replies)
        monkeypatch.setattr(classifier_module, "get_classifier_llm", lambda: fake)
        return fake
    return use


@pytest.fixture
def panes(monkeypatch):
    calls = []
    monkeypatch.setattr(rex, "rex_available", lambda: "rex")
    monkeypatch.setattr(rex, "run_program", lambda args, timeout=30: calls.append(args) or (0, '{"block_ids": ["block:1"]}'))
    monkeypatch.setattr(rex, "_typed", {})
    monkeypatch.setattr(rex, "_allowed_in", set())
    rex.rex_panes.clear()
    yield calls
    rex.rex_panes.clear()


@pytest.fixture
def places(repo, tmp_path, monkeypatch):
    """A chat's own folder, a temporary folder and one that's neither, beside the workspace."""
    monkeypatch.setattr(classifier_facts, "_reads", {})
    monkeypatch.setattr(classifier_facts, "_TEMPORARY", ())
    monkeypatch.setattr(delete_targets, "_TEMPORARY", ())
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    with with_session_context("abc123def456", 1, str(repo)):
        own = state.session_folder(create=True)
        for folder in (tmp_path / "tmp", tmp_path / "me", repo / "sub"):
            folder.mkdir()
        yield SimpleNamespace(own=own, tmp=tmp_path / "tmp", me=(tmp_path / "me").resolve(), repo=repo)


@pytest.fixture
def outside(tmp_path, monkeypatch):
    """A config file outside the workspace, in a home folder that isn't the real one."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    file = (tmp_path / "home" / "conf" / "modulus.toml").resolve()
    file.parent.mkdir(parents=True)
    file.write_text("[vars]\n")
    return file
