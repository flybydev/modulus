# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from typing import TYPE_CHECKING

from modulus.core.lazy import lazy_names

if TYPE_CHECKING:
    from .fastapi_runtime import FastAPIServer, build_app

# The terminal chat is in this package too, and doesn't need the web stack
__getattr__ = lazy_names(__name__, {"FastAPIServer": "fastapi_runtime", "build_app": "fastapi_runtime"})

__all__ = [
    "FastAPIServer",
    "build_app",
]
