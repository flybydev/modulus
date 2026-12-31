# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Patching a tool module that's in several parts (tests/support/tool_parts.py), on two small modules."""

import sys
from types import ModuleType

import pytest

from tests.support.tool_parts import Parts


@pytest.fixture
def parts(monkeypatch):
    """`first` defines run, `second` imported it and has limit of its own; what `check` is differs between them."""
    first, second = ModuleType("first"), ModuleType("second")
    exec("def run(): return 'real'\ncheck = 'first'", vars(first))
    exec("def use(): return run()\nlimit = 1\ncheck = 'second'", vars(second))
    vars(second)["run"] = vars(first)["run"]
    for module in (first, second):
        monkeypatch.setitem(sys.modules, f"code_tools.{module.__name__}", module)
    return Parts("first", "second"), first, second


def test_a_patch_reaches_every_part_and_is_undone_in_each(parts):
    both, first, second = parts
    before = dict(vars(first)), dict(vars(second))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(both, "run", lambda: "fake")
        patch.setattr(both, "limit", 5)
        assert both.use() == first.run() == "fake"      # `use` finds the name in its own module
        assert both.limit == second.limit == 5 and not hasattr(first, "limit")
    assert (vars(first), vars(second)) == before


def test_a_name_no_part_has_is_an_error(parts):
    both, _, _ = parts
    with pytest.raises(AttributeError, match="none of first, second has 'moved'"):
        both.moved
    with pytest.MonkeyPatch.context() as patch, pytest.raises(AttributeError, match="none of first, second"):
        patch.setattr(both, "moved", 1, raising=False)


def test_a_name_that_isnt_the_same_in_each_part_cant_be_patched(parts):
    both, first, second = parts
    with pytest.MonkeyPatch.context() as patch, pytest.raises(AttributeError, match="isn't the same thing"):
        patch.setattr(both, "check", "fake")
    assert (first.check, second.check) == ("first", "second")
