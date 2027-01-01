# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`git_and_checks` and `shell` of the code agent's tools, for tests, however many modules each is in.

A name is looked up where the code that uses it is, so a patch on the module it's defined in misses the others that
imported it, without a word. Here a name is read from whichever part has it and set in every part that has it:
`monkeypatch.setattr(git_and_checks, "run_process", fake)` stays right when code moves to a module of its own. List that here.
"""

import importlib
import pkgutil
from collections import ChainMap
from collections.abc import Iterable
from contextlib import contextmanager
from types import ModuleType
from typing import Any

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function


class Parts:
    """The modules of `code_tools` with these names, as one."""

    def __init__(self, *modules: str):
        object.__setattr__(self, "_modules", modules)

    def _parts(self) -> list[ModuleType]:
        return [importlib.import_module(f"code_tools.{module}") for module in self._modules]

    @property
    def __dict__(self) -> ChainMap[str, Any]:
        """Every part's names: monkeypatch takes the value it puts back from here in newer pytests."""
        return ChainMap(*(vars(part) for part in self._parts()))

    def _having(self, name: str) -> list[ModuleType]:
        if having := [part for part in self._parts() if hasattr(part, name)]:
            return having
        raise AttributeError(f"none of {', '.join(self._modules)} has {name!r}")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._having(name)[0], name)

    def __setattr__(self, name: str, value: Any) -> None:
        having = self._having(name)
        # One value is all monkeypatch keeps to put back
        if any(getattr(part, name) is not getattr(having[0], name) for part in having):
            raise AttributeError(f"{name!r} isn't the same thing in each of {', '.join(p.__name__ for p in having)}")
        for part in having:
            setattr(part, name, value)


git_and_checks = Parts("git.merge_step", "stopping", "checks.static_checks", "git.change_since", "git.held_back",
                       "checks.weakened_tests", "checks.choosing_tests", "checks.running_tests", "git.change_report", "routing",
                       "git.commit_step", "checks.verify_merged", "git.commit_intent", "checks.check_step",
                       "checks.related_run", "checks.evidence", "git.land", "git.give_up")
shell = Parts("shell.commands", "shell.parsing", "shell.dangers", "shell.git_calls", "shell.rules", "shell.approval",
              "shell.named_files", "shell.suite_turn", "shell.watching")


@contextmanager
def only_recorded():
    """No command given to run_command or run_python is started in here: they're only put in the list this gives."""
    ran: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(shell, "run_process", lambda command, *args, **options: ran.append(command) or (0, ""))
        patch.setattr(shell, "_start_background", lambda command, **options: ran.append(command) or "Started")
        yield ran


@contextmanager
def refused(why: str | None = None):
    """What's called in here is refused with these words, and starts nothing: not even when the refusal is broken."""
    with only_recorded() as ran:
        with pytest.raises(ValueError, match=why) as error:
            yield error
        assert not ran, f"refused, but started: {ran}"


def deleted_outside(command: str) -> list[Any]:
    """All that a command, run in the workspace, deletes outside it, as the saved rules' check reads it."""
    from code_tools.approvals import delete_targets as targets

    parts = targets._parts(command)
    return targets._deletes(parts, command, targets._places(parts, command, ()), targets._makes_links(parts))


def misjudged(commands: Iterable[str], safe: bool) -> list[str]:
    """The commands `command_is_safe` says something else of than `safe`, each asked with nothing approved before it."""
    wrong = []
    for command in commands:
        shell.approved_keys.clear()
        try:
            said = shell.command_is_safe(command)
        except Exception as e:
            said = repr(e)
        if said is not safe:
            wrong.append(f"{command!r}: {said}")
    return wrong


def code(name: str) -> Any:
    """What agents and flows name as `functions/code.<name>`, or else what a module of `code_tools` calls that."""
    try:
        return load_function(f"{HOME_TEMPLATE}/functions/code.{name}")
    except AttributeError:
        package = importlib.import_module("code_tools")
        modules = [importlib.import_module(m.name) for m in pkgutil.walk_packages(package.__path__, "code_tools.")
                   if not m.ispkg]
        having = [module for module in modules if hasattr(module, name)]
        if not having:
            raise
        # What the modules share is in state. Else two things with one name are an error: import the one that's meant
        if hasattr(shared := importlib.import_module("code_tools.state"), name):
            return getattr(shared, name)
        if any(getattr(module, name) is not getattr(having[0], name) for module in having):
            raise AttributeError(f"{name!r} isn't the same thing in each of {', '.join(m.__name__ for m in having)}") from None
        return getattr(having[0], name)
