# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ProviderConfig:
    name: str
    type: str
    api_key: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
