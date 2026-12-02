# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from dataclasses import dataclass, field
from typing import Optional, Dict, Any


@dataclass
class EmbeddingConfig:
    name: str
    provider: str
    model: str
    params: Dict[str, Any] = field(default_factory=dict)
