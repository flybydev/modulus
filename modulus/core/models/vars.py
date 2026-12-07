# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# modulus/core/models/vars.py
from dataclasses import dataclass, field
from typing import Dict

@dataclass
class VarsConfig:
    values: Dict[str, str]
    # [prices]: model name -> dollars per million tokens ({"input", "output", "cached_input", "cache_write"})
    prices: Dict[str, Dict[str, float]] = field(default_factory=dict)
    # [profile.<name>]: named overrides for [vars], e.g. to switch providers and models together
    profiles: Dict[str, Dict[str, str]] = field(default_factory=dict)