# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from dataclasses import dataclass, field
from typing import Optional, Dict, Any


@dataclass
class MemoryConfig:
    name: str
    type: str
    persist: Optional[bool]          # None: the type's default (vector memories persist)
    namespace: Optional[str] = None
    embedding: Optional[str] = None
    params: Dict[str, Any] = field(default_factory=dict)