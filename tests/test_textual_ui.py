# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Textual UI & visual regression tests for ModulusTerminalApp and DashboardScreen."""
from __future__ import annotations

import asyncio
import pathlib
from types import SimpleNamespace

import pytest
from rich.console import Console

from modulus.core.resources.runtime.dashboard import DashboardState
from modulus.core.resources.runtime.dashboard.textual_screen import DashboardApp, DashboardScreen
from modulus.core.resources.runtime.terminal import Activity, TerminalChat
from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp


def _make_demo_chat(width: int = 120, height: int = 36) -> TerminalChat:
    agent = SimpleNamespace(llm=SimpleNamespace(get_model=lambda: "claude-sonnet-4-6"))
    flow = SimpleNamespace(agent_names=lambda: ["coder"], agents={"coder": agent})
    node_cfg = SimpleNamespace(params={"title": "Modulus Code"})
    deployment = SimpleNamespace(
        name="coder",
        root=pathlib.Path.cwd(),
        memories={},
        flows={"code": flow},
        config=SimpleNamespace(nodes={"chat": node_cfg}),
        info=lambda: {"nodes": [{"name": "chat", "flows": ["code"]}]},
    )
    console = Console(width=width, height=height, force_terminal=True)
    return TerminalChat(SimpleNamespace(deployment=deployment), "chat", session_id="sess1", console=console)


def _export_screen_text(app) -> str:
    """Capture the current Textual compositor screen as plain text lines."""
    width = app.size.width
    height = app.size.height
    c = Console(width=width, height=height, record=True, force_terminal=True, file=open("/dev/null", "w"))
    c.print(app.screen._compositor)
    return c.export_text()


@pytest.mark.parametrize("size", [(80, 24), (120, 36), (160, 45)])
def test_textual_chat_banner_and_idle_chrome_match_baseline(size):
    w, h = size

    async def _run():
        chat = _make_demo_chat(w, h)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            screen_txt = _export_screen_text(app)
            assert "Modulus Code" in screen_txt
            assert "deployment coder" in screen_txt
            assert "claude-sonnet-4-6" in screen_txt
            assert "/help for commands" in screen_txt
            assert ">" in screen_txt
            assert "enter sends" in screen_txt

            # Type text and verify it appears in the docked input chrome
            await pilot.press("h", "i")
            await pilot.pause(0.05)
            screen_txt2 = _export_screen_text(app)
            assert "> hi" in screen_txt2

    asyncio.run(_run())


def test_textual_btw_and_parallel_views():
    async def _run():
        chat = _make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)
            # Open /btw panel
            chat._view.open_btw(1, "what port?")
            chat._view.update_btw(1, status="done", answer="Port 8000.")
            app._refresh_bottom()
            await pilot.pause(0.05)
            txt = _export_screen_text(app)
            assert "what port?" in txt
            assert "Port 8000." in txt
            assert "esc to dismiss" in txt

            # Esc dismisses /btw
            await pilot.press("escape")
            await pilot.pause(0.05)
            txt_after = _export_screen_text(app)
            assert "what port?" not in txt_after

            # Open /parallel task view
            chat._parallel_runs[1] = {
                "id": 1,
                "prompt": "refactor parser",
                "status": "running",
                "started": 0.0,
                "finished": None,
                "tools": 2,
                "history": ["  Read parser.py"],
                "doing": "Running pytest",
            }
            chat._selected_parallel = 1
            chat._viewing_parallel = 1
            app._refresh_bottom()
            await pilot.pause(0.05)
            ptxt = _export_screen_text(app)
            assert "refactor parser" in ptxt
            assert "Running pytest" in ptxt
            assert "parallel tasks:" in ptxt

    asyncio.run(_run())


@pytest.mark.parametrize("size", [(80, 24), (120, 36), (160, 45)])
def test_textual_dashboard_matches_rich_baseline(size):
    w, h = size

    async def _run():
        chat = _make_demo_chat(w, h)
        # Render Rich baseline at same size
        c = Console(width=w, height=h, record=True, force_terminal=True)
        c.print(DashboardState(chat).render(width=w, height=h))
        baseline = c.export_text()

        # Render Textual DashboardApp at same size
        app = DashboardApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            textual_txt = _export_screen_text(app)
            markers = [
                "Modulus Dashboard",
                "Machine",
                "Providers & Models",
                "Graphs",
                "claude-sonnet-4-6",
            ]
            if h >= 30:
                markers.append("Tasks, Agents & Subagents")
            for marker in markers:
                assert marker in baseline
                assert marker in textual_txt

            # Pressing q exits cleanly
            await pilot.press("q")
            await pilot.pause(0.05)

    asyncio.run(_run())


def test_textual_chat_pushes_and_exits_dashboard_screen():
    async def _run():
        chat = _make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)
            app.open_dashboard()
            await pilot.pause(0.1)
            assert isinstance(app.screen, DashboardScreen)
            txt = _export_screen_text(app)
            assert "Modulus Dashboard" in txt

            # Esc returns to main chat screen
            await pilot.press("escape")
            await pilot.pause(0.1)
            assert not isinstance(app.screen, DashboardScreen)
            txt_back = _export_screen_text(app)
            assert "Modulus Code" in txt_back

    asyncio.run(_run())
