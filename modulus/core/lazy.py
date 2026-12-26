# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Names a package offers without importing the modules they're in until they're used: provider SDKs and the web stack
take longer to import than the rest of Modulus, and a session uses one provider.
"""
import sys
from collections.abc import Callable
from importlib import import_module
from typing import Any


def lazy_names(package: str, modules: dict[str, str]) -> Callable[[str], Any]:
    """A package's `__getattr__`, which finds each name in `modules` (name -> submodule) when it's first asked for."""

    def load(name: str) -> Any:
        if name not in modules:
            raise AttributeError(f"module {package!r} has no attribute {name!r}")
        value = getattr(import_module(f"{package}.{modules[name]}"), name)
        # Found directly from now on
        setattr(sys.modules[package], name, value)
        return value

    return load
