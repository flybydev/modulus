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
from types import ModuleType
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


class BrokenSDK(ImportError):
    """A provider's Python package is installed, but importing it fails."""


class LazySDK:
    """
    A provider's SDK (`module`, which `pip install package` gives), imported when something in it is first used. A
    thread that uses it while another imports it waits for that import: Python locks each module.
    """

    def __init__(self, module: str, package: str):
        self._module, self._package = module, package

    def _load(self) -> ModuleType:
        try:
            return import_module(self._module)
        except Exception as e:
            raise BrokenSDK(f"The Python package `{self._package}` can't be imported ({type(e).__name__}: {e}): run "
                            f"`pip install --force-reinstall '{self._package}'` in Modulus's environment") from e

    def __getattr__(self, name: str) -> Any:
        # What Python itself looks for (copying, inspecting) isn't a use of the SDK
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self._load(), name)
