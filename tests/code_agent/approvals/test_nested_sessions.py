# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Commands that start another Modulus session with an approval mode of its own."""
import pytest
from code_tools import state
from code_tools.coordination import rex

from modulus.core.resources.human import asking
from tests.support.approvals import Person, mode, write_rules
from tests.support.tool_parts import shell

STARTS_A_SESSION = [
    "modulus run code --approvals allow",
    "modulus run code --approvals=allow -m 'fix it'",
    "modulus --approvals allow",
    "modulus run code --{approvals=allow,open}",
    "modulus run code --approval?=allow",
    "a=--approvals; modulus run code $a allow",
    "env modulus run code --approvals allow",
    "uv run modulus run code --approvals allow",
    "python -m modulus.main run code --approvals allow",
]


@pytest.mark.parametrize("command", STARTS_A_SESSION)
def test_a_yes_to_modulus_run_doesnt_cover_a_session_with_its_own_approval_mode(repo, monkeypatch, command):
    mode(monkeypatch, "ask")
    write_rules('allow = ["modulus", "modulus *", "env *", "uv run", "uv *", "python -m modulus.main"]\n')
    state._approved.update(["modulus", "modulus run", "env modulus run", "uv run", "python -m modulus.main"])
    assert shell.command_is_safe("modulus run code -m 'fix it, *all* of it'")
    person = Person("yes, for this session")
    with asking(person):
        assert shell._approve(command) is None
        assert len(person.asked) == 1 and not any(c.startswith("yes, always") for c in person.asked[0][1])
        # The yes is for this command as it is
        assert shell._approve(command) is None and len(person.asked) == 1
        assert shell._approve(f"{command} --no-open") is None and len(person.asked) == 2


def test_xargs_can_hand_a_session_its_approval_mode_so_only_the_whole_command_is_allowed(repo, monkeypatch):
    mode(monkeypatch, "ask")
    write_rules('allow = ["xargs *"]\n')
    state._approved.update(["modulus run", "xargs modulus run"])
    command, person = "echo --approvals allow | xargs modulus run code", Person("yes, for this session")
    with asking(person):
        assert shell._approve(command) is None and shell._approve(command) is None
        assert len(person.asked) == 1 and "only this exact command" in person.asked[0][1][1]
        assert shell._approve("echo code | xargs modulus run") is None and len(person.asked) == 2


@pytest.mark.parametrize("command", ["git add modulus tests/test_*.py", "black modulus/ tests/[ab].py"])
def test_a_folder_named_modulus_is_not_a_session(repo, command):
    write_rules('allow = ["git add", "black"]\n')
    assert shell.command_is_safe(command)


def test_a_pane_that_starts_a_session_with_its_own_approval_mode_asks_after_a_yes_to_panes(repo, monkeypatch):
    mode(monkeypatch, "ask")
    state._approved.update(["rex:open", "modulus run"])
    person = Person("no")
    with asking(person):
        assert rex._approve_rex_open("modulus run code", "right") is None and person.asked == []
        assert "declined" in (rex._approve_rex_open("modulus run code --approvals allow", "right") or "")
    assert len(person.asked) == 1
