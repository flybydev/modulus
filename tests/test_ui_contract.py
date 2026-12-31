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
from modulus.core.resources.human import asking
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
    _KEY_TO_SEQ,
    ModulusTerminalApp,
    _SelectableRichLog,
)
from modulus.core.resources.tool import with_purpose

from .tui_helpers import until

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


async def _panel_shown(app, text: str) -> str:
    """
    The screen once a panel with `text` is on it and the transcript above has followed to its last line. The panel takes
    rows from the transcript, which scrolls to its end only after the next refresh: on a busy machine a fixed pause can
    end in between.
    """
    log = app.query_one("#transcript")
    await until(lambda: text in _export_screen_text(app) and log.scroll_y == log.max_scroll_y,
                f"the panel with {text!r} is shown below the transcript's last line")
    return _export_screen_text(app)


async def _question_shown(app) -> str:
    return await _panel_shown(app, "press 1-")


_HOME_TEMPLATE = pathlib.Path(__file__).resolve().parent.parent / "modulus" / "templates" / "home"


def _make_contract_chat(width: int, height: int, memories: dict[str, Any] | None = None) -> TerminalChat:
    from modulus.core.project import load_project
    deploy_cfg = load_project(_HOME_TEMPLATE).flow_service("code")
    agent = SimpleNamespace(llm=SimpleNamespace(get_model=lambda: "claude-sonnet-4-6"))
    flow = SimpleNamespace(agent_names=lambda: ["code"], agents={"code": agent})
    deployment = SimpleNamespace(
        name=deploy_cfg.name,
        root=pathlib.Path("/workspace"),
        memories=memories or {},
        flows={"code": flow},
        config=deploy_cfg,
        info=lambda: {"nodes": [{"name": "chat", "flows": ["code"]}]},
    )
    console = Console(width=width, height=height, force_terminal=True)
    return TerminalChat(SimpleNamespace(deployment=deployment), "chat", session_id="sess1", console=console)


def _load_home_code_tool_module(module_name: str):
    import sys

    functions_dir = _HOME_TEMPLATE / "functions"
    mod_path = functions_dir / "code_tools" / f"{module_name}.py"
    sys.path.insert(0, str(functions_dir))
    try:
        spec = importlib.util.spec_from_file_location(f"_contract_{module_name}", mod_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if str(functions_dir) in sys.path:
            sys.path.remove(str(functions_dir))


def _capture_approval_prompt(fn) -> tuple[str, list[str], dict]:
    from modulus.core.resources.human import question_info

    captured: list[tuple[str, list[str], dict]] = []

    def _asker(question: str, choices: list[str] | None = None) -> str:
        captured.append((question, list(choices or []), question_info()))
        return "no"

    with asking(_asker):
        try:
            fn()
        except ValueError:
            pass
    assert len(captured) == 1, f"expected 1 approval prompt, got {len(captured)}"
    return captured[0]


@pytest.fixture(autouse=True)
def _deterministic_ui(monkeypatch):
    """Freeze spinner frames, elapsed-time clocks, watcher IDs, and machine telemetry."""
    orig_render = Spinner.render
    monkeypatch.setattr(Spinner, "render", lambda self, time=0.0: orig_render(self, 0.0))

    fake_time = SimpleNamespace(monotonic=lambda: FIXED_NOW, time=lambda: FIXED_NOW)
    monkeypatch.setattr(task_mod, "time", fake_time)
    monkeypatch.setattr(activity_mod, "time", fake_time)
    monkeypatch.setattr(inbox_mod, "time", fake_time)
    monkeypatch.setattr(dashboard_mod, "time", fake_time)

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
def test_ui_contract_command_approval(size, monkeypatch):
    from tests.tool_parts import shell as shell_mod

    w, h = size
    monkeypatch.setattr(shell_mod, "workspace", lambda: pathlib.Path("/workspace"))
    monkeypatch.setattr(shell_mod, "_approved", set())
    question, choices, info = _capture_approval_prompt(lambda: shell_mod.run_command("git push origin main"))

    async def _run():
        chat = _make_contract_chat(w, h)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            chat.tasks.current.questions.append({
                "question": question,
                "choices": choices,
                "from": info,
                "event": threading.Event(),
                "answer": None,
            })
            app._refresh_bottom()
            _assert_golden(f"command_approval_{w}x{h}.txt", await _question_shown(app))

    _run_with_timeout(_run)


@pytest.mark.parametrize("size", SIZES)
def test_ui_contract_long_command_approval(size, monkeypatch):
    from tests.tool_parts import shell as shell_mod

    w, h = size
    monkeypatch.setattr(shell_mod, "workspace", lambda: pathlib.Path("/workspace"))
    monkeypatch.setattr(shell_mod, "_approved", set())
    body = "\n".join(f"line {i:02d} of the generated script" for i in range(1, 61))
    command = f"python3 - <<'EOF'\n{body}\nEOF"
    question, choices, info = _capture_approval_prompt(lambda: shell_mod.run_command(command))

    async def _run():
        chat = _make_contract_chat(w, h)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            chat.tasks.current.questions.append({
                "question": question,
                "choices": choices,
                "from": info,
                "event": threading.Event(),
                "answer": None,
            })
            app._refresh_bottom()
            screen = await _question_shown(app)
            assert "press 1-" in screen and "1. " in screen
            assert "more lines (ctrl+o to view all)" in screen
            _assert_golden(f"long_command_approval_{w}x{h}.txt", screen)
            await pilot.press("ctrl+o")
            await until(lambda: any("line 30 of the generated script" in strip.text
                                    for strip in app.query_one("#transcript").lines), "ctrl+o shows the whole command")

    _run_with_timeout(_run)


@pytest.mark.parametrize("size", SIZES)
def test_ui_contract_rex_approval(size, monkeypatch):
    w, h = size
    rex_mod = _load_home_code_tool_module("rex")
    monkeypatch.setenv("REX_BLOCK", "block:anchor")
    monkeypatch.setattr(rex_mod.shutil, "which", lambda name: "/usr/local/bin/rex" if name == "rex" else None)
    monkeypatch.setattr(rex_mod, "_run", lambda args, timeout=30: (0, ""))
    monkeypatch.setattr(rex_mod, "_rex_panes", set())
    question, choices, info = _capture_approval_prompt(lambda: rex_mod.read_terminal("block:pane-2"))

    async def _run():
        chat = _make_contract_chat(w, h)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            chat.tasks.current.questions.append({
                "question": question,
                "choices": choices,
                "from": info,
                "event": threading.Event(),
                "answer": None,
            })
            app._refresh_bottom()
            _assert_golden(f"rex_approval_{w}x{h}.txt", await _question_shown(app))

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
    from modulus.core.resources.inbox import with_inbox, with_spawner

    w, h = size
    shell_mod = _load_home_code_tool_module("shell")

    async def _run():
        chat = _make_contract_chat(w, h)
        chat._save_session_tasks = lambda: None  # type: ignore[method-assign]
        stop_worker = threading.Event()
        chat.run_request = lambda _task, _prompt: stop_worker.wait(5.0)  # type: ignore[method-assign]
        t1 = chat.tasks.current
        t1.title = "main task"
        t1.inbox = TaskInbox(lambda _item: None)
        started_pids: list[str] = []
        try:
            with (
                with_inbox(t1.inbox),
                with_spawner(chat._make_task_spawner(t1)),
                asking(lambda *_args, **_kwargs: "yes"),
            ):
                shell_mod.schedule_wakeup(90, "check build status", every=90)
                started = shell_mod.run_command(
                    "sleep 30",
                    background=True,
                    notify=True,
                    notify_on="ERROR",
                )
                first_line = started.splitlines()[0]
                if " (" in first_line:
                    started_pids.append(first_line.split()[1])
                chat.start_agent_task("watch deploy", "monitor deploy", parent_task_id=1)

            t2 = chat.tasks.tasks[2]
            t2.started = FIXED_NOW - 20.0

            app = ModulusTerminalApp(chat)
            async with app.run_test(size=size) as pilot:
                await pilot.pause(0.1)
                chat.handle("/watchers")
                await pilot.pause(0.05)
                _assert_golden(f"watchers_output_{w}x{h}.txt", _export_screen_text(app))
        finally:
            stop_worker.set()
            t1.inbox.cancel_all(close=True)
            for pid in started_pids:
                try:
                    shell_mod.stop_process(pid)
                except ValueError:
                    pass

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
            _assert_golden(f"btw_panel_{w}x{h}.txt", await _panel_shown(app, "Port 8765 by default."))

    _run_with_timeout(_run)


@pytest.mark.parametrize("size", SIZES)
def test_ui_contract_btw_panel_long(size):
    w, h = size

    async def _run():
        chat = _make_contract_chat(w, h)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            chat._view.open_btw(1, "list the numbers")
            chat._view.update_btw(1, status="done", answer="\n".join(f"line {i}" for i in range(1, 41)))
            app._refresh_bottom()
            _assert_golden(f"btw_panel_long_top_{w}x{h}.txt", await _panel_shown(app, "list the numbers"))
            for _ in range(5):
                await pilot.press("shift+down")
            await pilot.pause(0.05)
            _assert_golden(f"btw_panel_long_scrolled_{w}x{h}.txt", _export_screen_text(app))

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
    mod = _load_home_code_tool_module("routing")
    return dict(mod.PREFIXES)


def _build_code_agent_tools(tmp_path: pathlib.Path, monkeypatch) -> list[dict[str, Any]]:
    home = tmp_path / "home"
    init_home(home)
    monkeypatch.chdir(home)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    project = load_project(home)
    _, agents, _ = build_flows(project, ["coding"])
    code_agent = agents["code"]
    tools = []
    for tool in sorted(code_agent.tools.values(), key=lambda t: t.name):
        # As the agent offers it to its model: with the purpose argument
        spec = with_purpose(tool.spec())
        tools.append({
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters,
        })
    return tools


_KEY_BINDING_CONTRACTS: list[dict[str, str]] = [
    {
        "binding": "alt+left/right",
        "handler": "ModulusTerminalApp.on_key",
        "test": "tests/test_ui_contract.py::test_key_binding_behaviors",
    },
    {
        "binding": "down_then_enter",
        "handler": "TerminalChat._feed_key / ModulusTerminalApp.on_key",
        "test": "tests/test_ui_contract.py::test_key_binding_behaviors",
    },
    {
        "binding": "task_list_x_and_d",
        "handler": "TerminalChat._feed_key",
        "test": "tests/test_ui_contract.py::test_key_binding_behaviors",
    },
    {
        "binding": "esc",
        "handler": "TerminalChat._feed_key / ModulusTerminalApp.on_key",
        "test": "tests/test_ui_contract.py::test_key_binding_behaviors",
    },
    {
        "binding": "ctrl+c",
        "handler": "ModulusTerminalApp.on_key",
        "test": "tests/test_ui_contract.py::test_key_binding_behaviors",
    },
    {
        "binding": "ctrl+d",
        "handler": "ModulusTerminalApp.on_key",
        "test": "tests/test_ui_contract.py::test_key_binding_behaviors",
    },
    {
        "binding": "ctrl+o",
        "handler": "TerminalChat._feed_key",
        "test": "tests/test_ui_contract.py::test_key_binding_behaviors",
    },
    {
        "binding": "shift+up/shift+down (scroll the /btw box while it is open)",
        "handler": "ModulusTerminalApp.on_key",
        "test": "tests/test_ui_contract.py::test_ui_contract_btw_panel_long",
    },
    {
        "binding": "shift+tab (the next mode, in a flow that declares one)",
        "handler": "ModulusTerminalApp.on_key",
        "test": "tests/test_textual_ui.py::test_shift_tab_cycles_the_approval_mode_idle_and_leaves_the_draft",
    },
    {
        "binding": "mouse_scroll",
        "handler": "ModulusTerminalApp.on_mouse_scroll_up / on_mouse_scroll_down",
        "test": "tests/test_ui_contract.py::test_key_binding_behaviors",
    },
    {
        "binding": "text_selection",
        "handler": "_SelectableRichLog.get_selection / selection_updated",
        "test": "tests/test_ui_contract.py::test_key_binding_behaviors",
    },
]


def test_key_binding_behaviors():
    """Verify every key-binding contract through Textual pilot."""

    async def _run():
        chat = _make_contract_chat(80, 24)
        t1 = chat.tasks.current
        t1.title = "main task"
        t2 = chat.tasks.new("second task")
        t2.status = "running"
        t2.cancel = threading.Event()
        t3 = chat.tasks.new("done task")
        t3.status = "done"

        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause(0.1)

            # alt+right / alt+left switch focused task
            assert chat.tasks.current is t1
            await pilot.press("alt+right")
            await until(lambda: chat.tasks.current is t2, "alt+right goes to the next task")
            await pilot.press("alt+left")
            await until(lambda: chat.tasks.current is t1, "alt+left goes back")

            # down selects in task list (first down -> t1, second down -> t2); enter focuses selected task
            await pilot.press("down", "down")
            await until(lambda: chat._selected_task == t2.id, "down selects task 2")
            await pilot.press("enter")
            await until(lambda: chat.tasks.current is t2 and chat._selected_task is None, "enter focuses task 2")
            assert "second task" in _export_screen_text(app)

            # single esc dismisses task selection; double esc clears draft
            await pilot.press("down")
            await until(lambda: chat._selected_task is not None, "down selects a task")
            await pilot.press("escape")
            await until(lambda: chat._selected_task is None, "esc drops the selection")

            await pilot.press("a", "b")
            await until(lambda: chat._draft == "ab", "typing reaches the draft")
            await pilot.press("escape")
            await pilot.press("escape")
            await until(lambda: chat._draft == "", "esc twice clears the draft")

            # x in task list stops running task; d dismisses done task
            chat.tasks.focus(t1.id)
            await pilot.press("down", "down")
            await until(lambda: chat._selected_task == t2.id, "down selects the running task")
            await pilot.press("x")
            await until(lambda: t2.status == "stopped", "x stops it")

            await pilot.press("down")
            await until(lambda: chat._selected_task == t3.id, "down selects the done task")
            await pilot.press("d")
            await until(lambda: all(row["id"] != t3.id for row in chat.tasks.snapshot()), "d dismisses it")

            # enter takes the command the menu shows, in an idle task
            await pilot.press("/", "h", "e", "enter")
            await until(lambda: chat._draft.startswith("/help"), "enter takes /help from the menu")

            # ctrl+o flushes draft and sets steer_now when busy
            t1.status = "running"
            chat._draft = "steer now"
            chat._cursor = len(chat._draft)
            await pilot.press("ctrl+o")
            await until(lambda: chat._draft == "" and chat._steer_now.is_set(), "ctrl+o sends the draft now")
            # Left queued, it would start as a request once the task is idle, and ctrl+d below only quits an idle chat
            with chat._input_lock:
                assert list(t1.queued) == ["steer now"]
                t1.queued.clear()

            # ctrl+c cancels focused running task's active event
            t1.event = SimpleNamespace(cancel=threading.Event())
            app._active_event = t1.event
            await pilot.press("ctrl+c")
            await until(t1.event.cancel.is_set, "ctrl+c stops the running request")
            app._active_event = None
            t1.event = None

            # mouse scroll does not trigger input history
            chat._history = ["old command"]
            chat._draft = ""
            log = app.query_one("#transcript", _SelectableRichLog)
            for idx in range(40):
                log.write(f"line {idx}")
            await pilot.pause(0.05)
            await pilot.mouse_down(log, offset=(2, 2))
            await pilot.mouse_up(log, offset=(2, 2))
            assert chat._draft == ""
            assert chat._history_idx is None

            # text selection hook on _SelectableRichLog
            from textual.geometry import Offset
            from textual.selection import Selection

            sel = log.get_selection(Selection.from_offsets(Offset(0, 0), Offset(5, 0)))
            assert sel is not None

            # ctrl+d exits the app when idle
            t1.status = "idle"
            await pilot.press("ctrl+d")
            await until(lambda: not app.is_running, "ctrl+d quits")
            assert app._user_quit is True and app.return_value is True

    _run_with_timeout(_run)


def test_command_surface_contract(tmp_path, monkeypatch):
    app_bindings = [
        b.key if hasattr(b, "key") else b[0]
        for b in getattr(ModulusTerminalApp, "BINDINGS", [])
    ]
    payload = {
        "slash_commands": [{"command": cmd, "help": desc} for cmd, desc in HELP],
        "key_bindings": {
            "textual_key_to_seq": sorted(_KEY_TO_SEQ.keys()),
            "textual_app_bindings": app_bindings,
            "contracts": _KEY_BINDING_CONTRACTS,
        },
        "route_prefixes": _load_route_prefixes(),
        "code_agent_tools": _build_code_agent_tools(tmp_path, monkeypatch),
    }
    _assert_golden("command_surface.json", json.dumps(payload, indent=2, sort_keys=True) + "\n")
