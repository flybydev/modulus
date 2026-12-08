# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Fullscreen TUI dashboard for TerminalChat (/dashboard).

Shows live machine stats (CPU, RAM, disk, network), configured providers/models
with pricing and session token/cost usage, and all parallel tasks, agents, and
subagents with live snippets. Arrow keys navigate items and Enter opens that
item's chat view directly.
"""
from __future__ import annotations

import subprocess
import sys
import time

from modulus.core.resources.runtime.dashboard.inspector import (
    DashboardChatProtocol,
    _agent_model,
    _iter_deployment_agents,
    _provider_name,
    apply_dashboard_action,
    collect_dashboard_items,
    collect_provider_model_info,
)
from modulus.core.resources.runtime.dashboard.loop import (
    _read_key,
    run_dashboard,
)
from modulus.core.resources.runtime.dashboard.telemetry import (
    _bar,
    _battery_stats,
    _clip,
    _fmt_bytes,
    _fmt_duration,
    _fmt_rate,
    _gpu_stats,
    _memory_stats,
    _network_stats,
    _sparkline,
    collect_machine_info,
)
from modulus.core.resources.runtime.dashboard.view import DashboardState

__all__ = [
    "DashboardChatProtocol",
    "DashboardState",
    "_agent_model",
    "_bar",
    "_battery_stats",
    "_clip",
    "_fmt_bytes",
    "_fmt_duration",
    "_fmt_rate",
    "_gpu_stats",
    "_iter_deployment_agents",
    "_memory_stats",
    "_network_stats",
    "_provider_name",
    "_read_key",
    "_sparkline",
    "apply_dashboard_action",
    "collect_dashboard_items",
    "collect_machine_info",
    "collect_provider_model_info",
    "run_dashboard",
    "subprocess",
    "sys",
    "time",
]
