# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import importlib
import io
import threading
import time
from types import SimpleNamespace

from rich.console import Console

from modulus.core.resources.runtime.terminal import Activity
from tests.tui_helpers import _chat

run_cmd = importlib.import_module("modulus.cli.commands.run")


def test_dashboard_renders_machine_models_and_navigates_tasks():

    from modulus.core.resources.runtime.dashboard import (
        DashboardState,
        apply_dashboard_action,
        collect_machine_info,
        collect_provider_model_info,
    )
    from modulus.core.resources.runtime.terminal import HELP, Running

    # Machine info returns standard fields without crashing
    m = collect_machine_info()
    assert m["host"]
    assert m["cpus"] >= 1
    assert "ip" in m

    chat, buf = _chat()
    # Attach a fake agent with provider/model/pricing and spent stats
    fake_provider = SimpleNamespace(config=SimpleNamespace(type="anthropic"))
    fake_llm = SimpleNamespace(
        provider=fake_provider,
        params={},
        get_model=lambda: "claude-sonnet-5-5",
    )
    fake_agent = SimpleNamespace(llm=fake_llm)
    chat.deployment.flows = {"main": SimpleNamespace(agents={"coder": fake_agent})}
    chat.deployment.prices = {}
    chat.spent = {"cost": 0.15, "requests": 2, "input": 10000, "output": 2000, "agents": {"coder": 0.15}}

    # Add an active agent + subagent
    act = Activity(chat.console)
    act.running = [
        Running("code", "lead", "coder", True, 0, time.monotonic() - 5.0, tool="read_file", text="Reading main.py"),
        Running("code", "explore", "explorer", True, 1, time.monotonic() - 2.0, text="Searching tests"),
    ]
    chat._active_activity = act

    # Add a running parallel task
    cancel1 = threading.Event()
    t = chat.tasks.new("audit security: Checking auth handlers...")
    t.status = "running"
    t.started = time.monotonic() - 3.0
    t.elapsed = None
    t.doing = "running search"
    t.event = SimpleNamespace(cancel=cancel1)
    t.activity = SimpleNamespace(input_tokens=800, output_tokens=150, cost=0.01)

    pm = collect_provider_model_info(chat)
    assert len(pm["rows"]) == 1
    assert pm["rows"][0]["provider"] == "anthropic"
    assert pm["rows"][0]["model"] == "claude-sonnet-5-5"
    assert pm["rows"][0]["price"]["input"] == 2.0
    assert pm["total_cost"] >= 0.16

    state = DashboardState(chat)
    # Items: agent coder, subagent explorer, parallel #1
    assert len(state.items) == 3
    assert state.items[0]["kind"] == "agent"
    assert state.items[1]["kind"] == "agent"
    assert state.items[2]["kind"] == "task"
    assert "Checking auth handlers" in state.items[2]["snippet"]

    # Render to string and verify all sections appear
    out_buf = io.StringIO()
    c = Console(file=out_buf, force_terminal=False, color_system=None, width=120)
    c.print(state.render(width=120, height=40))
    rendered = out_buf.getvalue()
    assert "Modulus Dashboard" in rendered
    assert "Machine" in rendered
    assert "Providers & Models" in rendered
    assert "anthropic" in rendered
    assert "claude-sonnet-5-5" in rendered
    assert "audit security" in rendered
    assert "Checking auth handlers" in rendered

    # Navigate down to subagent explorer (index 1) and press Enter
    assert state.handle_key("\x1b[B") is None
    assert state.selected == 1
    action = state.handle_key("\r")
    assert action == {"action": "open", "item": state.items[1]}
    assert apply_dashboard_action(chat, action) == "agent"
    assert act.view_index == 1

    # Navigate down to task #2 (index 2) and press Enter
    assert state.handle_key("\x1b[B") is None
    assert state.selected == 2
    action_p = state.handle_key("\r")
    assert action_p["action"] == "open"
    assert action_p["item"]["kind"] == "task"
    assert apply_dashboard_action(chat, action_p) == "task"
    assert chat.tasks.focused == t.id

    # Press 'x' to stop parallel #2, then 'd' to dismiss it
    state.handle_key("x")
    assert cancel1.is_set()
    assert t.status == "stopped"
    state.handle_key("d")
    assert t.id not in chat.tasks.tasks

    # Esc / q exits
    assert state.handle_key("q") == {"action": "exit"}
    assert state.handle_key("\x1b") == {"action": "exit"}

    # /dashboard command works in handle() and is in HELP
    assert "/dashboard" in dict(HELP)
    buf.truncate(0)
    buf.seek(0)
    assert chat.handle("/dashboard") is True
    assert "Modulus Dashboard" in buf.getvalue()


def test_opening_an_agent_in_the_dashboard_selects_its_entry_in_the_bar():
    from modulus.core.resources.runtime.dashboard import DashboardState, apply_dashboard_action

    chat, _ = _chat()
    chat.deployment.flows = {}
    act = chat._active_activity = Activity(chat.console)
    act.on_event({"event": "step", "flow": "code", "step": "coding", "subflow": "coding", "depth": 0})
    act.on_event({"event": "step", "flow": "coding", "step": "lead", "agent": "code", "depth": 1})
    act.on_event({"event": "step", "flow": "coding", "step": "explore", "agent": "explorer", "depth": 2, "helper": "h1"})
    agents = {item["title"].split()[-1]: item for item in DashboardState(chat).items if item["kind"] == "agent"}

    def shown_after(item):
        apply_dashboard_action(chat, {"action": "open", "item": item})
        return [state.name for state in act.entries()[act.view_index]]

    assert shown_after(agents["explorer"]) == ["explorer"]
    # Either step of the lead's chain is the chain
    assert shown_after(agents["code"]) == ["coding", "code"]
    assert shown_after(agents["explorer"]) == ["explorer"]
    assert shown_after({"kind": "main"}) == ["coding", "code"]


def test_dashboard_subagents_subflows_read_key_and_idle_parallel_view(monkeypatch):
    import os
    import sys

    from modulus.core.resources.runtime import dashboard as dash_mod

    chat, _ = _chat()

    # Subagent attached via AgentTool and agent inside a nested subflow
    sub_llm = SimpleNamespace(
        provider=SimpleNamespace(config=SimpleNamespace(type="google")),
        params={},
        get_model=lambda: "gemini-2.5-flash",
    )
    sub_agent = SimpleNamespace(name="explorer", llm=sub_llm, tools=[])
    subflow_llm = SimpleNamespace(
        provider=SimpleNamespace(config=SimpleNamespace(type="openai")),
        params={},
        get_model=lambda: "gpt-4o-mini",
    )
    subflow_agent = SimpleNamespace(name="helper", llm=subflow_llm, tools=[])
    lead_llm = SimpleNamespace(
        provider=SimpleNamespace(config=SimpleNamespace(type="anthropic")),
        params={},
        get_model=lambda: "claude-sonnet-5-5",
    )
    lead_agent = SimpleNamespace(name="coder", llm=lead_llm, tools=[SimpleNamespace(name="explore", agent=sub_agent)])
    subflow = SimpleNamespace(agents={"helper": subflow_agent}, subflows={})
    chat.deployment.flows = {"main": SimpleNamespace(agents={"coder": lead_agent}, subflows={"sub": subflow})}
    chat.deployment.prices = {}

    pm = dash_mod.collect_provider_model_info(chat)
    by_name = {r["agent"]: r for r in pm["rows"]}
    assert by_name["coder"]["provider"] == "anthropic"
    assert by_name["explorer"]["provider"] == "google"
    assert by_name["explorer"]["model"] == "gemini-2.5-flash"
    assert by_name["helper"]["provider"] == "openai"
    assert by_name["helper"]["model"] == "gpt-4o-mini"

    # _read_key: full CSI sequence (>3 bytes), SS3 arrow, and EOF
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, b"\x1b[5~\x1bOB")
        assert dash_mod._read_key(r_fd, timeout=0.5) == "\x1b[5~"
        assert dash_mod._read_key(r_fd, timeout=0.5) == "\x1bOB"
        os.close(w_fd)
        w_fd = -1
        assert dash_mod._read_key(r_fd, timeout=0.5) == "\x04"
    finally:
        os.close(r_fd)
        if w_fd != -1:
            os.close(w_fd)

    # Idle task focus path without crashing
    chat._active_activity = None
    t = chat.tasks.new("check lint")
    t.status = "running"
    t.started = time.monotonic() - 1.0
    t.doing = "running ruff"
    t.event = SimpleNamespace(cancel=threading.Event())
    state = dash_mod.DashboardState(chat)
    # SS3 Down keeps task selected at index 0
    assert state.handle_key("\x1bOB") is None
    assert state.selected == 0
    action = state.handle_key("\r")
    assert dash_mod.apply_dashboard_action(chat, action) == "task"
    assert chat.tasks.focused == t.id
    # EOF exits cleanly
    assert state.handle_key("\x04") == {"action": "exit"}

    # run_dashboard pauses and restores an outer Live when invoked while busy
    events_log = []

    class FakeOuterLive:
        def stop(self):
            events_log.append("outer_stop")

        def start(self):
            events_log.append("outer_start")

    outer = FakeOuterLive()
    chat.console._live_stack.append(outer)
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, b"q")
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdin, "fileno", lambda: r_fd)
        import termios
        import tty
        monkeypatch.setattr(termios, "tcgetattr", lambda fd: [])
        monkeypatch.setattr(termios, "tcsetattr", lambda fd, when, attrs: None)
        monkeypatch.setattr(tty, "setcbreak", lambda fd: None)
        res = dash_mod.run_dashboard(chat)
        assert res == {"action": "exit"}
        assert events_log == ["outer_stop", "outer_start"]
    finally:
        chat.console._live_stack.remove(outer)
        os.close(r_fd)
        os.close(w_fd)


def test_dashboard_machine_alignment_and_live_network_rates(monkeypatch):
    from modulus.core.resources.runtime import dashboard as dash_mod

    samples = iter([
        {
            "host": "workstation",
            "os": "Darwin 24.0.0 (arm64)",
            "python": "3.12.0",
            "cpus": 8,
            "load": (1.6, 1.4, 1.2),
            "cpu_pct": 20.0,
            "ram_used": 8 * 1024**3,
            "ram_total": 16 * 1024**3,
            "ram_pct": 50.0,
            "disk_used": 100 * 1024**3,
            "disk_total": 500 * 1024**3,
            "disk_pct": 20.0,
            "ip": "192.168.1.42",
            "rx_bytes": 1_000_000,
            "tx_bytes": 500_000,
        },
        {
            "host": "workstation",
            "os": "Darwin 24.0.0 (arm64)",
            "python": "3.12.0",
            "cpus": 8,
            "load": (1.6, 1.4, 1.2),
            "cpu_pct": 20.0,
            "ram_used": 8 * 1024**3,
            "ram_total": 16 * 1024**3,
            "ram_pct": 50.0,
            "disk_used": 100 * 1024**3,
            "disk_total": 500 * 1024**3,
            "disk_pct": 20.0,
            "ip": "192.168.1.42",
            "rx_bytes": 1_000_000 + 204_800,  # +200 KB in 2s -> 100.0 KB/s
            "tx_bytes": 500_000 + 51_200,     # +50 KB in 2s -> 25.0 KB/s
        },
    ])
    now = [100.0]
    monkeypatch.setattr(dash_mod, "collect_machine_info", lambda: dict(next(samples)))
    monkeypatch.setattr(dash_mod.time, "monotonic", lambda: now[0])

    chat, _ = _chat()
    state = dash_mod.DashboardState(chat, machine_ttl=1.0)
    assert state._machine["rx_bps"] is None
    assert state._machine["tx_bps"] is None

    # Advance clock by 2 seconds and refresh to compute live download/uplink rates
    now[0] = 102.0
    state.refresh()
    assert state._machine["rx_bps"] == 102_400.0
    assert state._machine["tx_bps"] == 25_600.0

    buf = io.StringIO()
    c = Console(file=buf, force_terminal=False, color_system=None, width=80)
    c.print(state._render_machine_panel())
    rendered = buf.getvalue()

    assert "online" in rendered
    assert "↓ 100.0 KB/s" in rendered
    assert "↑ 25.0 KB/s" in rendered
    assert "RX" in rendered and "TX" in rendered

    # CPU, RAM, and Disk '%' signs must all line up at the exact same column
    pct_cols = [line.index("%") for line in rendered.splitlines() if "%" in line]
    assert len(pct_cols) == 3
    assert len(set(pct_cols)) == 1


def test_dashboard_graphs_cpu_gpu_battery_and_network(monkeypatch):
    from modulus.core.resources.runtime import dashboard as dash_mod

    # Sparkline helper: empty, partial, and full-range
    assert dash_mod._sparkline([], width=6) == "······"
    s = dash_mod._sparkline([0.0, 50.0, 100.0], width=6, min_val=0.0, max_val=100.0)
    assert len(s) == 6
    assert s.startswith("···")
    assert s[3] == "▁"
    assert s[-1] == "█"

    # 1. Machine without GPU or battery: Graphs panel omits GPU and Battery rows
    base_sample = {
        "host": "server",
        "os": "Linux 6.8 (x86_64)",
        "python": "3.12.0",
        "cpus": 4,
        "load": (1.0, 0.8, 0.5),
        "cpu_pct": 25.0,
        "gpu_pct": None,
        "gpu_name": None,
        "battery_pct": None,
        "battery_charging": None,
        "battery_status": None,
        "ram_used": 4 * 1024**3,
        "ram_total": 16 * 1024**3,
        "ram_pct": 25.0,
        "disk_used": 50 * 1024**3,
        "disk_total": 200 * 1024**3,
        "disk_pct": 25.0,
        "ip": "10.0.0.5",
        "rx_bytes": 10_000,
        "tx_bytes": 5_000,
    }
    now = [200.0]
    monkeypatch.setattr(dash_mod, "collect_machine_info", lambda: dict(base_sample))
    monkeypatch.setattr(dash_mod.time, "monotonic", lambda: now[0])

    chat, _ = _chat()
    state = dash_mod.DashboardState(chat, machine_ttl=1.0)
    buf = io.StringIO()
    c = Console(file=buf, force_terminal=False, color_system=None, width=100)
    c.print(state._render_graphs_panel(100))
    rendered_no_hw = buf.getvalue()
    assert "Graphs" in rendered_no_hw
    assert "CPU" in rendered_no_hw
    assert "Net ↓" in rendered_no_hw
    assert "Net ↑" in rendered_no_hw
    assert "GPU" not in rendered_no_hw
    assert "Battery" not in rendered_no_hw

    # 2. Machine with GPU and battery: Graphs panel includes CPU, GPU, Battery, Net ↓, Net ↑
    hw_samples = iter([
        {
            **base_sample,
            "cpu_pct": 30.0,
            "gpu_pct": 40.0,
            "gpu_name": "Apple M3 Pro",
            "battery_pct": 85.0,
            "battery_charging": False,
            "battery_status": "batt",
            "rx_bytes": 100_000,
            "tx_bytes": 50_000,
        },
        {
            **base_sample,
            "cpu_pct": 65.0,
            "gpu_pct": 75.0,
            "gpu_name": "Apple M3 Pro",
            "battery_pct": 84.0,
            "battery_charging": False,
            "battery_status": "batt",
            "rx_bytes": 100_000 + 204_800,
            "tx_bytes": 50_000 + 102_400,
        },
        {
            **base_sample,
            "cpu_pct": 100.0,
            "gpu_pct": 100.0,
            "gpu_name": "Apple M3 Pro",
            "battery_pct": 83.0,
            "battery_charging": False,
            "battery_status": "batt",
            "rx_bytes": 100_000 + 409_600,
            "tx_bytes": 50_000 + 204_800,
        },
    ])
    monkeypatch.setattr(dash_mod, "collect_machine_info", lambda: dict(next(hw_samples)))
    now[0] = 300.0
    chat_hw, _ = _chat()
    state_hw = dash_mod.DashboardState(chat_hw, machine_ttl=1.0)
    now[0] = 302.0
    state_hw.refresh()

    assert list(state_hw._history["cpu"]) == [30.0, 65.0]
    assert list(state_hw._history["gpu"]) == [40.0, 75.0]
    assert list(state_hw._history["battery"]) == [85.0, 84.0]
    assert len(state_hw._history["net_rx"]) == 1
    assert len(state_hw._history["net_tx"]) == 1

    # Reopening DashboardState(chat_hw) preserves prior history and _prev_net
    now[0] = 304.0
    state_hw2 = dash_mod.DashboardState(chat_hw, machine_ttl=1.0)
    assert list(state_hw2._history["cpu"]) == [30.0, 65.0, 100.0]
    assert list(state_hw2._history["gpu"]) == [40.0, 75.0, 100.0]
    assert list(state_hw2._history["battery"]) == [85.0, 84.0, 83.0]
    assert len(state_hw2._history["net_rx"]) == 2
    assert len(state_hw2._history["net_tx"]) == 2

    # 80-column render must not crop the latest '█' bar alongside peak network labels
    buf2 = io.StringIO()
    c2 = Console(file=buf2, force_terminal=False, color_system=None, width=80)
    c2.print(state_hw2._render_graphs_panel(80))
    rendered_80 = buf2.getvalue()
    assert "Graphs" in rendered_80
    assert "CPU" in rendered_80
    assert "GPU" in rendered_80
    assert "100%" in rendered_80
    assert "Battery" in rendered_80
    assert "83% batt" in rendered_80
    assert "Net ↓" in rendered_80
    assert "Net ↑" in rendered_80
    assert "100.0 KB/s (pk 100.0 KB/s)" in rendered_80
    assert "50.0 KB/s (pk 50.0 KB/s)" in rendered_80
    net_rx_line = next(line for line in rendered_80.splitlines() if "Net ↓" in line)
    assert "█" in net_rx_line

    # 3. macOS _battery_stats() handles "not charging" as AC/not-charging rather than "chg"
    monkeypatch.setattr(dash_mod.sys, "platform", "darwin")
    monkeypatch.setattr(
        dash_mod.subprocess,
        "check_output",
        lambda *a, **kw: (
            b"Now drawing from 'AC Power'\n"
            b" -InternalBattery-0 (id=123)\t80%; AC attached; not charging present: true\n"
        ),
    )
    batt = dash_mod._battery_stats()
    assert batt == {"pct": 80.0, "charging": False, "status": "ac"}


def test_dashboard_screen_hides_horizontal_scrollbar():
    """#dashboard-scroll must suppress horizontal overflow and horizontal scrollbar."""
    import asyncio

    import pytest

    pytest.importorskip("textual")
    from textual.app import App

    from modulus.core.resources.runtime.dashboard.textual_screen import DashboardScreen

    class _HostApp(App):
        def on_mount(self) -> None:
            self.push_screen(DashboardScreen(chat=None))

    async def _check():
        app = _HostApp()
        async with app.run_test(size=(60, 24)) as pilot:
            await pilot.pause()
            scroll = app.screen.query_one("#dashboard-scroll")
            assert scroll.styles.overflow_x == "hidden"
            assert scroll.styles.scrollbar_size_horizontal == 0
            assert not scroll.show_horizontal_scrollbar

    asyncio.run(_check())


def test_dashboard_uses_tasks_snapshot_and_focuses_selected_task():
    import threading

    from modulus.core.resources.runtime.dashboard import (
        DashboardChatProtocol,
        apply_dashboard_action,
        collect_dashboard_items,
    )
    from modulus.core.resources.runtime.terminal.task import TaskManager

    # DashboardChatProtocol no longer declares _parallel_runs or _parallel_snapshot
    proto_attrs = set(DashboardChatProtocol.__annotations__) | set(DashboardChatProtocol.__dict__)
    assert "_parallel_runs" not in proto_attrs
    assert "_parallel_snapshot" not in proto_attrs
    assert "tasks" in proto_attrs

    # Minimal chat object with tasks.snapshot() and NO _parallel_snapshot/_parallel_runs
    tasks = TaskManager("sess-1")
    tasks.new("main")
    t2 = tasks.new("inspect logs")
    t2.status = "running"

    class _MinimalChat:
        def __init__(self) -> None:
            self.tasks = tasks
            self._input_lock = threading.RLock()
            self._active_activity = None
            self._selected_task = None
            self.deployment = SimpleNamespace(name="demo", agents={})
            self.spent = {"cost": 0.0, "requests": 0, "input": 0, "output": 0, "agents": {}}
            self._textual_app = None

    chat = _MinimalChat()
    items = collect_dashboard_items(chat)
    task_items = [it for it in items if it.get("kind") == "task"]
    assert len(task_items) == 1
    assert task_items[0]["id"] == t2.id
    assert "inspect logs" in task_items[0]["title"]

    # Selecting the task focuses it in TaskManager
    assert chat.tasks.focused == 1
    apply_dashboard_action(chat, {"action": "open", "item": {"kind": "task", "id": t2.id}})
    assert chat.tasks.focused == t2.id

    # Selecting main focuses task 1
    apply_dashboard_action(chat, {"action": "open", "item": {"kind": "main", "id": 1}})
    assert chat.tasks.focused == 1

    # When a Textual app is attached, selecting a task calls app.focus_task(pid)
    focused_calls: list[int] = []
    chat._textual_app = SimpleNamespace(focus_task=lambda tid: focused_calls.append(tid))
    apply_dashboard_action(chat, {"action": "open", "item": {"kind": "task", "id": t2.id}})
    assert focused_calls == [t2.id]


def test_dashboard_total_cost_excludes_finished_tasks():
    import threading
    from types import SimpleNamespace

    import pytest

    from modulus.core.resources.runtime.dashboard.inspector import collect_provider_model_info
    from modulus.core.resources.runtime.terminal.task import TaskManager

    tasks = TaskManager("sess-1")
    focused_task = tasks.new("focused running")
    done_task = tasks.new("finished task")
    bg_running = tasks.new("unfocused running")

    # Focused task (id=1) is running with an in-flight request
    focused_activity = SimpleNamespace(cost=0.40, input_tokens=40, output_tokens=20)
    focused_task.status = "running"
    focused_task.spent = {"cost": 1.00, "input": 100, "output": 50}
    focused_task.activity = focused_activity

    # Finished task whose cost is already in chat.spent
    done_task.status = "done"
    done_task.spent = {"cost": 1.25, "input": 100, "output": 50}
    done_task.activity = SimpleNamespace(cost=1.25, input_tokens=100, output_tokens=50)

    # Unfocused running task with an earlier finished request (in chat.spent and
    # task.spent) plus an in-flight activity
    bg_running.status = "running"
    bg_running.spent = {"cost": 2.50, "input": 200, "output": 75}
    bg_running.activity = SimpleNamespace(cost=0.75, input_tokens=60, output_tokens=30)

    # chat.spent holds all finished requests: 1.00 + 1.25 + 2.50 = 4.75
    chat = SimpleNamespace(
        tasks=tasks,
        _input_lock=threading.RLock(),
        _active_activity=focused_activity,
        deployment=SimpleNamespace(name="demo", agents={}),
        spent={"cost": 4.75, "requests": 3, "input": 400, "output": 175, "agents": {}},
    )

    info = collect_provider_model_info(chat)
    assert info["total_cost"] == pytest.approx(4.75 + 0.40 + 0.75)
    assert info["total_input"] == 400 + 40 + 60
    assert info["total_output"] == 175 + 20 + 30

