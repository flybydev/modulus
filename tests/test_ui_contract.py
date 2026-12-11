# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""UI and command-surface contract goldens for the terminal app and code agent.

Locks down the Textual UI renders at fixed sizes (80x24 and 120x40) and the
command/tool surface so later changes cannot silently alter or drop them.

Set MODULUS_UPDATE_GOLDENS=1 to rewrite the golden files intentionally.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import pathlib
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console
from rich.spinner import Spinner

from modulus.cli.commands.init import init_home
from modulus.core.build import build_flows
from modulus.core.project import load_project
from modulus.core.resources import inbox as inbox_mod
from modulus.core.resources.inbox import TaskInbox
from modulus.core.resources.memory.notes import NotesMemory
from modulus.core.resources.runtime import dashboard as dashboard_mod
from modulus.core.resources.runtime.dashboard.textual_screen import DashboardApp
from modulus.core.resources.runtime.terminal import TerminalChat
from modulus.core.resources.runtime.terminal import activity as activity_mod
from modulus.core.resources.runtime.terminal import task as task_mod
from modulus.core.resources.runtime.terminal.activity import Activity, Running
from modulus.core.resources.runtime.terminal.formatting import HELP
from modulus.core.resources.runtime.terminal.textual_app import (
    ModulusTerminalApp,
    _SelectableRichLog,
)

pytestmark = pytest.mark.slow

GOLDEN_DIR = pathlib.Path(__file__).parent / "golden" / "ui"
UPDATE_GOLDENS = os.environ.get("MODULUS_UPDATE_GOLDENS") == "1"
SIZES = [(80, 24), (120, 40)]
FIXED_NOW = 1_000_000.0

STUB_MACHINE_INFO: dict[str, Any] = {
    "host": "devbox",
    "os": "Linux 6.8.0 (x86_64)",
    "python": "3.12.0",
    "cpus": 8,
    "load": (1.25, 0.90, 0.75),
    "cpu_pct": 22.0,
    "gpu_pct": 15.0,
    "gpu_name": "Demo GPU",
    "battery_pct": 84.0,
    "battery_charging": True,
    "battery_status": "ac",
    "ram_used": 8 * 1024**3,
    "ram_total": 16 * 1024**3,
    "ram_pct": 50.0,
    "disk_used": 120 * 1024**3,
    "disk_total": 500 * 1024**3,
    "disk_pct": 24.0,
    "ip": "10.0.0.42",
    "rx_bytes": 1024 * 1024,
    "tx_bytes": 512 * 1024,
}


def _normalize_text(text: str) -> str:
    lines = [line.rstrip() for line in text.splitlines()]
    return "\n".join(lines).rstrip("\n") + "\n"


def _assert_golden(filename: str, actual: str) -> None:
    normalized = _normalize_text(actual)
    path = GOLDEN_DIR / filename
    if UPDATE_GOLDENS:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(normalized, encoding="utf-8")
        return
    assert path.exists(), (
        f"Missing golden file {path}. Run with MODULUS_UPDATE_GOLDENS=1 to create it."
    )
    expected = path.read_text(encoding="utf-8")
    assert normalized == expected, (
        f"UI contract golden mismatch for {filename}. "
        "If this change is deliberate, rerun with MODULUS_UPDATE_GOLDENS=1 "
        "and explain the golden change in your commit message."
    )


def _run_with_timeout(coro_fn, timeout: float = 15.0) -> None:
    exc: list[BaseException] = []

    def _target() -> None:
        try:
            asyncio.run(asyncio.wait_for(coro_fn(), timeout=timeout))
        except BaseException as e:
            exc.append(e)

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(timeout=timeout + 2.0)
    if t.is_alive():
        pytest.fail(f"Textual UI contract test deadlocked / timed out after {timeout}s")
    if exc:
        raise exc[0]


def _export_screen_text(app) -> str:
    width = app.size.width
    height = app.size.height
    with open(os.devnull, "w", encoding="utf-8") as devnull:
        c = Console(width=width, height=height, record=True, force_terminal=True, file=devnull)
        c.print(app.screen._compositor)
    return c.export_text()


def _make_contract_chat(width: int, height: int, memories: dict[str, Any] | None = None) -> TerminalChat:
    agent = SimpleNamespace(llm=SimpleNamespace(get_model=lambda: "claude-sonnet-4-6"))
    flow = SimpleNamespace(agent_names=lambda: ["coder"], agents={"coder": agent})
    node_cfg = SimpleNamespace(params={"title": "Modulus Code"})
    deployment = SimpleNamespace(
        name="coder",
        root=pathlib.Path("/workspace"),
        memories=memories or {},
        flows={"code": flow},
        config=SimpleNamespace(nodes={"chat": node_cfg}),
        info=lambda: {"nodes": [{"name": "chat", "flows": ["code"]}]},
    )
    console = Console(width=width, height=height, force_terminal=True)
    return TerminalChat(SimpleNamespace(deployment=deployment), "chat", session_id="sess1", console=console)


@pytest.fixture(autouse=True)
def _deterministic_ui(monkeypatch):
    """Freeze spinner frames, elapsed-time clocks, watcher IDs, and machine telemetry."""
    orig_render = Spinner.render
    monkeypatch.setattr(Spinner, "render", lambda self, time=0.0: orig_render(self, 0.0))

    fake_time = SimpleNamespace(monotonic=lambda: FIXED_NOW, time=lambda: FIXED_NOW)
    monkeypatch.setattr(task_mod, "time", fake_time)
    monkeypatch.setattr(activity_mod, "time", fake_time)
    monkeypatch.setattr(inbox_mod, "time", fake_time)

    monkeypatch.setattr(inbox_mod, "_watcher_seq", 0)
    monkeypatch.setattr(dashboard_mod, "collect_machine_info", lambda: dict(STUB_MACHINE_INFO))


@pytest.mark.parametrize("size", SIZES)
def test_ui_contract_idle_chrome(size):
    w, h = size

    async def _run():
        chat = _make_contract_chat(w, h)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            screen_txt = _export_screen_text(app)
            _assert_golden(f"idle_chrome_{w}x{h}.txt", screen_txt)

            # Folded from test_textual_chat_banner_and_idle_chrome_match_baseline:
            # verify typing into the idle input box updates the docked prompt.
            await pilot.press("h", "i")
            await pilot.pause(0.05)
            assert "> hi" in _export_screen_text(app)

    _run_with_timeout(_run)


@pytest.mark.parametrize("size", SIZES)
def test_ui_contract_task_list(size):
    w, h = size

    async def _run():
        chat = _make_contract_chat(w, h)
        # Task 1: running
        t1 = chat.tasks.current
        t1.title = "implement parser"
        t1.status = "running"
        t1.started = FIXED_NOW - 42.0
        t1.doing = "Running pytest"

        # Task 2: done
        t2 = chat.tasks.new("fix lint")
        t2.status = "done"
        t2.elapsed = 18.0

        # Task 3: needs approval
        t3 = chat.tasks.new("deploy staging")
        t3.status = "waiting"
        t3.doing = "needs approval"

        # Task 4: agent-started
        t4 = chat.tasks.new("watch ci build")
        t4.status = "running"
        t4.started = FIXED_NOW - 12.0
        t4.doing = "Polling status"
        t4.started_by_task = 1

        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            app._refresh_bottom()
            await pilot.pause(0.05)
            _assert_golden(f"task_list_{w}x{h}.txt", _export_screen_text(app))

    _run_with_timeout(_run)


@pytest.mark.parametrize("size", SIZES)
def test_ui_contract_command_approval(size):
    w, h = size

    async def _run():
        chat = _make_contract_chat(w, h)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            chat.tasks.current.questions.append({
                "question": "Allow running shell command?\n  git push origin main",
                "choices": [
                    "Yes, run it",
                    "Always allow for this session",
                    "No, skip it",
                    "No, and tell the agent what to do instead",
                ],
                "title": "Command approval",
                "event": threading.Event(),
                "answer": None,
            })
            app._refresh_bottom()
            await pilot.pause(0.05)
            _assert_golden(f"command_approval_{w}x{h}.txt", _export_screen_text(app))

    _run_with_timeout(_run)


@pytest.mark.parametrize("size", SIZES)
def test_ui_contract_activity_line(size):
    w, h = size

    async def _run():
        chat = _make_contract_chat(w, h)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            t1 = chat.tasks.current
            t1.status = "running"
            t1.started = FIXED_NOW - 15.0
            act = Activity(chat.console)
            t1.activity = act
            act.started = FIXED_NOW - 15.0
            act.input_tokens = 12_400
            act.output_tokens = 850
            act.cost = 0.0412
            act.running = [
                Running(
                    flow="code",
                    step="code",
                    name="code",
                    is_agent=True,
                    depth=0,
                    started=FIXED_NOW - 15.0,
                    tool="run_tests",
                    tool_args="tests/test_ui_contract.py",
                    tool_started=FIXED_NOW - 5.0,
                    turn=2,
                    max_turns=25,
                    context_used=24_000,
                    output_tokens=850,
                    cost=0.0412,
                )
            ]
            app._refresh_bottom()
            await pilot.pause(0.05)
            _assert_golden(f"activity_line_{w}x{h}.txt", _export_screen_text(app))

    _run_with_timeout(_run)


@pytest.mark.parametrize("size", SIZES)
def test_ui_contract_help_output(size):
    w, h = size

    async def _run():
        chat = _make_contract_chat(w, h)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            chat.handle("/help")
            await pilot.pause(0.05)
            _assert_golden(f"help_output_{w}x{h}.txt", _export_screen_text(app))

    _run_with_timeout(_run)


@pytest.mark.parametrize("size", SIZES)
def test_ui_contract_watchers_output(size):
    w, h = size

    async def _run():
        chat = _make_contract_chat(w, h)
        t1 = chat.tasks.current
        t1.title = "main task"
        t1.inbox = TaskInbox(lambda _item: None)
        t1.inbox.register(
            kind="timer",
            label="check build status",
            fire_at=FIXED_NOW + 90.0,
            cancel_fn=lambda: None,
        )
        t1.inbox.register(
            kind="notify",
            label="pytest -q",
            fire_at=None,
            cancel_fn=lambda: None,
        )
        t2 = chat.tasks.new("monitor deploy")
        t2.status = "running"
        t2.started = FIXED_NOW - 20.0
        t2.started_by_task = 1

        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            chat.handle("/watchers")
            await pilot.pause(0.05)
            _assert_golden(f"watchers_output_{w}x{h}.txt", _export_screen_text(app))

    _run_with_timeout(_run)


@pytest.mark.parametrize("size", SIZES)
def test_ui_contract_memory_output(size):
    w, h = size

    class _StubNotesMemory(NotesMemory):
        def __init__(self) -> None:
            pass

        def folder(self) -> pathlib.Path:
            return pathlib.Path("/workspace/.modulus/notes")

        def list_notes(self):
            return [
                SimpleNamespace(
                    name="release_checklist",
                    type="project",
                    description="Always run scripts/check.sh before tagging",
                ),
                SimpleNamespace(
                    name="no_emojis",
                    type="feedback",
                    description="Keep prose plain with no emojis",
                ),
            ]

    async def _run():
        chat = _make_contract_chat(w, h, memories={"code": {"notes": _StubNotesMemory()}})
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            chat.handle("/memory")
            await pilot.pause(0.05)
            _assert_golden(f"memory_output_{w}x{h}.txt", _export_screen_text(app))

    _run_with_timeout(_run)


@pytest.mark.parametrize("size", SIZES)
def test_ui_contract_cost_output(size):
    w, h = size

    async def _run():
        chat = _make_contract_chat(w, h)
        chat.spent = {
            "cost": 0.1845,
            "requests": 3,
            "input": 48_200,
            "output": 3_400,
            "agents": {"code": 0.1520, "explore": 0.0325},
        }
        t1 = chat.tasks.current
        t1.title = "implement feature"
        t1.spent = {"cost": 0.1420, "requests": 2, "input": 36_000, "output": 2_500, "agents": {"code": 0.1420}}
        t2 = chat.tasks.new("review diff")
        t2.spent = {"cost": 0.0425, "requests": 1, "input": 12_200, "output": 900, "agents": {"explore": 0.0425}}

        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            chat.handle("/cost")
            await pilot.pause(0.05)
            _assert_golden(f"cost_output_{w}x{h}.txt", _export_screen_text(app))

    _run_with_timeout(_run)


@pytest.mark.parametrize("size", SIZES)
def test_ui_contract_btw_panel(size):
    w, h = size

    async def _run():
        chat = _make_contract_chat(w, h)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            chat._view.open_btw(1, "what port does the editor run on?")
            chat._view.update_btw(1, status="done", answer="Port 8765 by default.")
            app._refresh_bottom()
            await pilot.pause(0.05)
            _assert_golden(f"btw_panel_{w}x{h}.txt", _export_screen_text(app))

    _run_with_timeout(_run)


@pytest.mark.parametrize("size", SIZES)
def test_ui_contract_dashboard_screen(size):
    w, h = size

    async def _run():
        chat = _make_contract_chat(w, h)
        chat.spent = {
            "cost": 0.1250,
            "requests": 2,
            "input": 32_000,
            "output": 2_100,
            "agents": {"coder": 0.1250},
        }
        t1 = chat.tasks.current
        t1.title = "main session"
        t1.status = "running"
        t1.started = FIXED_NOW - 30.0
        t1.doing = "Editing tests"
        t2 = chat.tasks.new("background lint")
        t2.status = "done"
        t2.elapsed = 9.0

        app = DashboardApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            _assert_golden(f"dashboard_screen_{w}x{h}.txt", _export_screen_text(app))

    _run_with_timeout(_run)


def _load_route_prefixes() -> dict[str, str]:
    import sys

    functions_dir = (
        pathlib.Path(__file__).resolve().parent.parent
        / "modulus"
        / "templates"
        / "home"
        / "functions"
    )
    git_flow_path = functions_dir / "code_tools" / "git_flow.py"
    sys.path.insert(0, str(functions_dir))
    try:
        spec = importlib.util.spec_from_file_location("_contract_git_flow", git_flow_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return dict(mod.PREFIXES)
    finally:
        if str(functions_dir) in sys.path:
            sys.path.remove(str(functions_dir))


def _build_code_agent_tools(tmp_path: pathlib.Path, monkeypatch) -> list[dict[str, Any]]:
    home = tmp_path / "home"
    init_home(home)
    monkeypatch.chdir(home)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    project = load_project(home)
    _, agents, _ = build_flows(project, ["code"])
    code_agent = agents["code"]
    tools = []
    for tool in sorted(code_agent.tools.values(), key=lambda t: t.name):
        spec = tool.spec()
        tools.append({
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters,
        })
    return tools


def test_command_surface_contract(tmp_path, monkeypatch):
    # Verify key-binding / interaction hooks exist on the Textual classes.
    assert hasattr(ModulusTerminalApp, "on_key")
    assert hasattr(ModulusTerminalApp, "on_mouse_scroll_up")
    assert hasattr(ModulusTerminalApp, "on_mouse_scroll_down")
    assert hasattr(_SelectableRichLog, "get_selection")
    assert hasattr(_SelectableRichLog, "selection_updated")

    payload = {
        "slash_commands": [{"command": cmd, "help": desc} for cmd, desc in HELP],
        "key_bindings": {
            "alt+left/right": "switch focused task to previous/next task",
            "down_then_enter": "select task in task list and focus it",
            "task_list_x_and_d": "x stops a running task; d dismisses a finished/idle task",
            "esc": "dismiss /btw, task selection, slash menu, or double-Esc clears input",
            "ctrl+c": "stop focused running task, or quit when idle",
            "ctrl+d": "quit terminal chat",
            "ctrl+o": "flush draft and steer running agent immediately",
            "mouse_scroll": "scroll transcript RichLog without triggering input history",
            "text_selection": "drag-select text in transcript and copy to clipboard",
        },
        "route_prefixes": _load_route_prefixes(),
        "code_agent_tools": _build_code_agent_tools(tmp_path, monkeypatch),
    }
    _assert_golden("command_surface.json", json.dumps(payload, indent=2, sort_keys=True) + "\n")
