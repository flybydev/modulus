# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# modulus/core/models/vars.py
from dataclasses import dataclass
from typing import Dict

@dataclass
class VarsConfig:
    values: Dict[str, str]