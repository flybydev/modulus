# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from dataclasses import dataclass, field
from typing import Any


@dataclass
class MemoryConfig:
    name: str
    type: str
    persist: bool | None          # None: the type's default (vector memories persist)
    namespace: str | None = None
    embedding: str | None = None
    params: dict[str, Any] = field(default_factory=dict)