# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

# modulus/core/models/vars.py
from dataclasses import dataclass, field
from typing import Any


@dataclass
class VarsConfig:
    values: dict[str, str]
    # [prices]: model name -> dollars per million tokens ({"input", "output", "cached_input", "cache_write"})
    prices: dict[str, dict[str, float]] = field(default_factory=dict)
    # [profile.<name>]: named overrides for [vars], e.g. to switch providers and models together
    profiles: dict[str, dict[str, str]] = field(default_factory=dict)
    # [state]: where durable state lives (backend = "local" or "memory")
    state: dict[str, Any] = field(default_factory=dict)
    # [budget]: monthly spend cap (monthly = dollars, warn_at = fraction between 0 and 1)
    budget: dict[str, Any] = field(default_factory=dict)
    # [telemetry]: where to send OpenTelemetry traces of runs (endpoint, headers, service_name, content)
    telemetry: dict[str, Any] = field(default_factory=dict)