# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Fullscreen TUI dashboard for TerminalChat (/dashboard).

Shows live machine stats (CPU, RAM, disk, network), configured providers/models
with pricing and session token/cost usage, and all tasks, agents, and
subagents with live snippets. Arrow keys navigate items and Enter opens that
item's chat view directly.
"""
from __future__ import annotations

from modulus.terminal.dashboard.inspector import (
    DashboardChatProtocol,
    apply_dashboard_action,
    collect_dashboard_items,
    collect_provider_model_info,
)
from modulus.terminal.dashboard.telemetry import collect_machine_info
from modulus.terminal.dashboard.textual_screen import run_dashboard
from modulus.terminal.dashboard.view import DashboardState

__all__ = [
    "DashboardChatProtocol",
    "DashboardState",
    "apply_dashboard_action",
    "collect_dashboard_items",
    "collect_machine_info",
    "collect_provider_model_info",
    "run_dashboard",
]
