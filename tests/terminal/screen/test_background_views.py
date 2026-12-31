# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""How the terminal shows what a task has in the background: the selected shell or monitor in the pane, the keys that
choose one in the chat and in the attached viewer, and the counts in the bar."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from modulus.core.resources.background import Shell, background_of, stop_one
from modulus.core.resources.inbox import TaskInbox, with_inbox
from modulus.core.sessions.bus import AttachConnection, shell_output
from modulus.terminal.dashboard import apply_dashboard_action
from modulus.terminal.screen.activity import Activity
from modulus.terminal.screen.attach_app import AttachApp
from modulus.terminal.screen.background_pane import BackgroundPane, Entry, PolledOutput
from modulus.terminal.screen.running import Running
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from modulus.terminal.tasks.task import _TaskConsole
from tests.support.background import collect, in_a_chat
from tests.support.helper_views import transcript_text
from tests.support.sessions import make_chat
from tests.support.tui import FakeConn, attach_snapshot, screen_text
from tests.support.waiting import happened, wait_for

# ---------- a selected shell or monitor ----------


def _pane(inbox: TaskInbox, can_stop: bool = True) -> BackgroundPane:
    def output(shell: str, lines: int) -> str:
        return next(s for s in inbox.shells() if s.id == shell).tail(lines)

    return BackgroundPane(lambda: background_of(inbox).data(), output,
                          (lambda entry: stop_one(background_of(inbox), *entry)) if can_stop else None)


def _view(pane: BackgroundPane, entry: Entry) -> str:
    """The entry's heading and lines, or nothing when it's no longer listed."""
    view = pane.view(entry)
    return "\n".join(line.plain for line in (view.heading(set()), *view.lines([]))) + "\n" if view is not None else ""


def test_a_selected_shell_shows_its_command_and_its_output_as_it_is_printed(shell, inbox, tmp_path):
    command = "echo first; while [ ! -f go ]; do sleep 0.05; done; echo second; while [ ! -f end ]; do sleep 0.05; done; exit 3"
    with with_inbox(inbox):
        shell.run_command(command, background=True)
    pane = _pane(inbox)
    [entry] = pane.entries()
    view = _view(pane, entry)
    assert f"shell {entry.id} · running · since " in view and f"$ {command}\n" in view
    assert "\nfirst\n" in view and "\nsecond" not in view

    (tmp_path / "go").touch()
    assert happened(lambda: "\nfirst\nsecond\n" in _view(pane, entry))
    (tmp_path / "end").touch()
    assert happened(lambda: "exited with code 3 · since " in _view(pane, entry) and ", ended " in _view(pane, entry))
    # It's over: still there to read, with nothing to stop
    assert pane.entries() == [entry] and "ctrl+x" not in _view(pane, entry)
    assert not pane.stop(entry)


def test_a_shells_output_is_drawn_in_colors_not_escape_codes_and_a_huge_line_is_cut():
    row = {"id": "p1", "command": "make", "status": "running", "since": 0.0}
    printed = "\x1b[31mred\x1b[0m\n" + "x" * 100_000 + "\n"
    view = BackgroundPane(lambda: {"shells": [row]}, lambda _id, _n: printed, None).view(Entry("shell", "p1"))
    assert view is not None
    _, red, huge = view.lines([])
    assert red.plain == "red" and red.spans and len(huge.plain) == 2000


def test_a_view_is_drawn_again_for_new_output_and_not_for_the_time_passing(monkeypatch):
    row = {"id": "p1", "command": "make", "status": "running", "since": 100.0}
    printed = ["one\n"]
    pane = BackgroundPane(lambda: {"shells": [row]}, lambda _id, _n: printed[0], None)
    monkeypatch.setattr(time, "time", lambda: 105.0)
    first = pane.view(Entry("shell", "p1"))
    assert first is not None and "(5s)" in first.heading(set()).plain
    monkeypatch.setattr(time, "time", lambda: 106.0)
    later = pane.view(Entry("shell", "p1"))
    assert later is not None and "(6s)" in later.heading(set()).plain and later.key == first.key
    printed[0] = "one\ntwo\n"
    more = pane.view(Entry("shell", "p1"))
    assert more is not None and more.key != first.key


def test_a_shell_without_output_says_so():
    row = {"id": "p1", "command": "sleep 9", "status": "running", "since": 0.0}
    for output, said in ((None, "(reading its output)"), ("", "(no output yet)")):
        pane = BackgroundPane(lambda: {"shells": [row]}, lambda _id, _n, output=output: output, None)
        assert said in _view(pane, Entry("shell", "p1"))
    row["status"] = "exited"
    pane = BackgroundPane(lambda: {"shells": [row]}, lambda _id, _n: "", None)
    assert "(no output)" in _view(pane, Entry("shell", "p1"))


@pytest.mark.parametrize(("kind", "watches", "said"), [
    ("wakeup", {"note": "check the build", "every": 60.0, "due_at": 1000.0}, "watches: check the build · every 1m 0s · next at "),
    ("session", {"session": "04fb6fc5aaaa"}, "watches: session 04fb6fc5aaaa: "),
    ("process_exit", {"process": "p3", "command": "make all"}, "watches: the exit of p3: make all"),
    ("process_output", {"process": "p3", "command": "make all", "pattern": "ready"},
     "watches: output matching /ready/ of p3: make all"),
])
def test_a_selected_monitor_shows_what_it_watches_its_last_event_and_how_it_ended(kind, watches, said, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1000.0)
    row: dict[str, Any] = {"id": "w1", "kind": kind, "watches": watches, "status": "live", "since": 940.0,
                           "last_event": None, "ended": None}
    pane = BackgroundPane(lambda: {"monitors": [row]}, lambda _id, _n: None, lambda _entry: None)
    entry = Entry("monitor", "w1")
    view = _view(pane, entry)
    assert said in view and " · watching · since " in view and "(1m 0s)" in view
    assert "last event: none yet" in view and "ended" not in view and "ctrl+x stops it" in view

    row["last_event"] = {"what": "it happened", "at": 990.0}
    happened = f"last event: {time.strftime('%H:%M:%S', time.localtime(990))} it happened\n"
    assert happened in _view(pane, entry)

    row.update(status="ended", ended={"reason": "its session closed", "at": 995.0})
    view = _view(pane, entry)
    assert " · ended · since " in view and view.endswith(f"{time.strftime('%H:%M:%S', time.localtime(995))} its session closed\n")
    assert happened in view and "ctrl+x" not in view and "next at" not in view


def test_the_entries_are_the_shells_then_the_monitors_with_the_live_ones_first(shell, inbox):
    first, second = inbox.schedule_wakeup(60, "one"), inbox.schedule_wakeup(60, "two")
    with with_inbox(inbox):
        shell.run_command("true", background=True)
        assert happened(lambda: background_of(inbox).shell_count == 0)
        shell.run_command("sleep 60", background=True)
    over, running = (s.id for s in inbox.shells())
    inbox.cancel(first)
    pane = _pane(inbox)
    assert pane.entries() == [("shell", running), ("shell", over), ("monitor", second), ("monitor", first)]
    inbox.cancel_all()
    assert pane.entries() == [("shell", running)]
    assert pane.view(Entry("monitor", first)) is None


def test_stopping_the_selected_entry_stops_only_it_and_its_view_says_so(shell, inbox):
    with with_inbox(inbox):
        shell.run_command("sleep 60", background=True)
        shell.run_command("sleep 60", background=True)
    inbox.schedule_wakeup(60, "one")
    inbox.schedule_wakeup(60, "two")
    pane = _pane(inbox)
    chosen, other, one, two = pane.entries()
    # Looking stops nothing
    for entry in pane.entries():
        _view(pane, entry)
    assert background_of(inbox).counts() == {"shell_count": 2, "monitor_count": 2}

    assert pane.stop(chosen)
    assert happened(lambda: f"stopped {chosen.id}" in _view(pane, chosen))
    assert "exited with code" in _view(pane, chosen)
    assert [s.id for s in inbox.shells() if s.live] == [other.id] and background_of(inbox).monitor_count == 2
    assert "stopped" not in _view(pane, other)

    assert pane.stop(one)
    assert happened(lambda: 'stopped wake-up "one"' in _view(pane, one))
    assert [m.id for m in inbox.monitors() if m.live] == [two.id] and background_of(inbox).shell_count == 1


def test_a_shell_that_ends_while_it_is_shown_keeps_its_place_so_down_skips_none():
    rows = [{"id": f"p{n}", "command": "make", "status": "running", "since": 0.0} for n in (1, 2, 3)]
    pane = BackgroundPane(lambda: {"shells": rows}, lambda _id, _n: "", None)
    first = pane.after(None)
    assert first == ("shell", "p1")
    rows[0]["status"] = "exited"
    assert "↓ next" in _view(pane, Entry("shell", "p1"))
    assert pane.after(first) == ("shell", "p2")
    # One that starts meanwhile comes after those, and the next time around the live ones are first again
    rows.append({"id": "p4", "command": "make", "status": "running", "since": 0.0})
    assert pane.after(Entry("shell", "p3")) == ("shell", "p4") and pane.after(Entry("shell", "p4")) is None
    assert pane.after(None) == ("shell", "p2") and pane.after(Entry("shell", "p4")) == ("shell", "p1")


def test_a_second_press_while_stopping_does_nothing_and_a_failure_is_shown():
    go, calls = threading.Event(), []
    row = {"id": "p1", "command": "make", "status": "running", "since": 0.0}

    def stop(entry: Entry) -> str:
        calls.append(entry)
        go.wait(10)
        raise OSError("the session is gone")

    pane = BackgroundPane(lambda: {"shells": [row]}, lambda _id, _n: "", stop)
    entry = Entry("shell", "p1")
    assert pane.stop(entry) and not pane.stop(entry)
    assert "stopping" in _view(pane, entry) and "ctrl+x" not in _view(pane, entry)
    go.set()
    assert happened(lambda: "could not stop p1: the session is gone" in _view(pane, entry))
    assert calls == [entry] and "ctrl+x stops it" in _view(pane, entry)


def test_a_pane_that_only_looks_offers_no_stop(shell, inbox):
    with with_inbox(inbox):
        shell.run_command("sleep 60", background=True)
    pane = _pane(inbox, can_stop=False)
    [entry] = pane.entries()
    assert "ctrl+x" not in _view(pane, entry) and not pane.stop(entry)
    assert background_of(inbox).shell_count == 1


def test_polled_output_never_waits_asks_again_and_keeps_what_it_read_when_the_session_goes():
    go, asked, answers = threading.Event(), [], ["one\n", "two\n"]

    def fetch(_shell: str, _lines: int) -> str:
        go.wait(10)
        asked.append(1)
        if len(asked) > len(answers):
            raise OSError("closed")
        return answers[len(asked) - 1]

    output = PolledOutput(fetch, every=0.0)
    assert output("p1", 5) is None and output("p1", 5) is None
    go.set()
    assert happened(lambda: output("p1", 5) == "two\n")
    assert happened(lambda: output("p1", 5) and len(asked) > 4) and output("p1", 5) == "two\n"

    def gone(_shell: str, _lines: int) -> str:
        raise OSError("closed")

    never = PolledOutput(gone, every=0.0)
    assert happened(lambda: never("p1", 5)) and "could not be read: closed" in str(never("p1", 5))


def test_a_client_reads_a_shells_output_and_only_an_interactive_one_stops_it(live_home, shell):
    async def scenario(chat, _app) -> None:
        with with_inbox(chat.tasks.current.inbox):
            shell.run_command("echo hello; sleep 60", background=True)
        [running] = chat.background().shells
        said = await asyncio.to_thread(shell_output, chat.session_id, 1, running.id, 5)
        assert said == "hello\n"
        with pytest.raises(OSError, match="no shell p0 in task #1"):
            await asyncio.to_thread(shell_output, chat.session_id, 1, "p0", 5)

        watching = AttachConnection(chat.session_id, interactive=False)
        typing = AttachConnection(chat.session_id)
        got: list[dict[str, Any]] = []
        threading.Thread(target=collect, args=(typing, got), daemon=True).start()
        try:
            watching.stop_background(1, "shell", running.id)
            # The session answers the other client's request, which came later, and the shell still runs
            typing.stop_background(1, "monitor", "w0")
            assert await wait_for(lambda: any(m.get("id") == "w0" for m in list(got)))
            assert running.live
            typing.stop_background(1, "shell", running.id)
            assert await wait_for(lambda: any(m.get("id") == running.id for m in list(got)))
            [answer] = [m for m in got if m.get("id") == running.id]
            assert answer == {"type": "stop_result", "task": 1, "kind": "shell", "id": running.id,
                              "result": f"stopped {running.id}"}
            assert not running.live
        finally:
            watching.close()
            typing.close()

    in_a_chat(scenario)


def test_a_shell_that_is_slow_to_stop_does_not_hold_up_the_clients_other_requests(live_home):
    async def scenario(chat, _app) -> None:
        over = threading.Event()
        chat.tasks.current.inbox.add_shell(Shell("p9", "stubborn", 0.0, lambda: 0 if over.is_set() else None, lambda _n: "",
                                                 lambda: over.wait(30)))
        conn = AttachConnection(chat.session_id)
        got: list[dict[str, Any]] = []
        threading.Thread(target=collect, args=(conn, got), daemon=True).start()
        try:
            conn.stop_background(1, "shell", "p9")
            conn.stop_background(1, "monitor", "w0")
            assert await wait_for(lambda: any(m.get("id") == "w0" for m in list(got)))
            assert not any(m.get("id") == "p9" for m in list(got))
            over.set()
            assert await wait_for(lambda: any(m.get("result") == "stopped p9" for m in list(got)))
        finally:
            over.set()
            conn.close()

    in_a_chat(scenario)


# ---------- choosing one with ↓, in the chat and in the attached viewer ----------


REQUEST = "the request's own line"


def _chosen(app) -> str:
    """What's in brackets in the bar."""
    for line in screen_text(app).splitlines():
        if ("agents (" in line or "[shell " in line or "[monitor " in line) and "[" in line:
            return line[line.index("[") + 1:line.rindex("]")]
    return ""


def _with_keys(scenario: Callable[[Any, Any, Any], Any]) -> None:
    """Run scenario(chat, app, pilot) in a chat whose task has printed a line."""
    chat = make_chat()

    async def run() -> None:
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            chat._ensure_task_inbox(chat.tasks.current)
            _TaskConsole(chat, chat.tasks.current).print(REQUEST)
            await scenario(chat, app, pilot)

    asyncio.run(run())


def test_down_goes_through_the_agents_the_shells_and_the_monitors_and_back(live_home, shell):
    async def scenario(chat, app, pilot) -> None:
        task = chat.tasks.current
        with with_inbox(task.inbox):
            shell.run_command("echo from the shell; sleep 60", background=True)
        task.inbox.schedule_wakeup(60, "check the build")
        [running], [monitor] = chat.background().shells, chat.background().monitors
        task.status, task.activity = "running", Activity(_TaskConsole(chat, task))
        lead = {"flow": "coding", "step": "lead", "agent": "code", "type": "agent", "depth": 0}
        task.activity.on_event({"event": "step", **lead})
        task.activity.on_event({"event": "step", **lead, "step": "explore", "agent": "explore", "depth": 1, "helper": "h1",
                                "from": ["code"]})
        assert await wait_for(lambda: _chosen(app) == "code")
        before = transcript_text(app)
        assert REQUEST in before

        await pilot.press("down")
        assert await wait_for(lambda: _chosen(app) == "2: explore")
        assert "↓ shells and monitors, then the whole request" in screen_text(app)
        await pilot.press("down")
        assert await wait_for(lambda: _chosen(app) == f"shell {running.id}" and "from the shell" in transcript_text(app))
        assert REQUEST not in transcript_text(app) and "· 1 shell · 1 monitor" in screen_text(app)
        await pilot.press("down")
        assert await wait_for(lambda: _chosen(app) == f"monitor {monitor.id}" and "watches: check the build" in transcript_text(app))
        assert "↓ back to the whole request" in screen_text(app)
        await pilot.press("down")
        assert await wait_for(lambda: _chosen(app) == "code")
        assert transcript_text(app) == before
        task.activity = None

    _with_keys(scenario)


def test_what_the_lead_is_writing_isnt_drawn_under_the_monitor_that_is_shown(live_home):
    async def scenario(chat, app, pilot) -> None:
        task = chat.tasks.current
        task.inbox.schedule_wakeup(60, "check the build")
        task.status, task.activity = "running", Activity(_TaskConsole(chat, task))
        lead = {"flow": "coding", "step": "lead", "agent": "code", "type": "agent", "depth": 0}
        task.activity.on_event({"event": "step", **lead})
        task.activity.on_event({"event": "delta", **lead, "kind": "text", "text": "half an answer"})
        assert await wait_for(lambda: "half an answer" in screen_text(app))
        await pilot.press("down")
        assert await wait_for(lambda: _chosen(app).startswith("monitor ") and "half an answer" not in screen_text(app))
        assert "code is writing its answer" in screen_text(app)
        await pilot.press("down")
        assert await wait_for(lambda: "half an answer" in screen_text(app))
        task.activity = None

    _with_keys(scenario)


def test_opening_an_agent_or_the_session_in_the_dashboard_leaves_the_monitor_that_is_shown(live_home):
    async def scenario(chat, app, pilot) -> None:
        task = chat.tasks.current
        task.inbox.schedule_wakeup(60, "check the build")
        task.status, task.activity = "running", Activity(_TaskConsole(chat, task))
        lead = {"flow": "coding", "step": "lead", "agent": "code", "type": "agent", "depth": 0}
        task.activity.on_event({"event": "step", **lead})
        task.activity.on_event({"event": "step", **lead, "step": "explore", "agent": "explore", "depth": 1, "helper": "h1",
                                "from": ["code"]})
        for row, chosen in ((1, "2: explore"), (0, "code")):
            for _ in range(3):
                if task.picked is None:
                    await pilot.press("down")
                    await pilot.pause(0.05)
            assert await wait_for(lambda: _chosen(app).startswith("monitor "))
            app.open_dashboard()
            await pilot.pause(0.1)
            await pilot.press(*["down"] * row, "enter")
            assert await wait_for(lambda want=chosen: _chosen(app) == want), chosen
            assert "watches: check the build" not in transcript_text(app)
        task.activity = None
        await pilot.press("down")
        assert await wait_for(lambda: task.picked is not None)
        apply_dashboard_action(chat, {"action": "open", "item": {"kind": "main"}})
        assert await wait_for(lambda: REQUEST in transcript_text(app)) and _chosen(app) == ""

    _with_keys(scenario)


def test_with_only_a_shell_down_shows_it_as_it_prints_and_down_again_is_the_whole_request(live_home, shell, tmp_path):
    async def scenario(chat, app, pilot) -> None:
        with with_inbox(chat.tasks.current.inbox):
            shell.run_command("echo first; while [ ! -f go ]; do sleep 0.05; done; echo second; sleep 60", background=True)
        [running] = chat.background().shells
        await pilot.press("down")
        assert await wait_for(lambda: transcript_text(app).endswith("\nfirst"))
        assert transcript_text(app).startswith("$ echo first; while") and f"shell {running.id} · running · since" in screen_text(app)
        # What the task prints meanwhile isn't in the shell's view, and is there afterwards
        _TaskConsole(chat, chat.tasks.current).print("printed meanwhile")
        (tmp_path / "go").touch()
        assert await wait_for(lambda: transcript_text(app).endswith("\nfirst\nsecond"))
        assert "printed meanwhile" not in transcript_text(app)
        await pilot.press("down")
        assert await wait_for(lambda: transcript_text(app).endswith(f"{REQUEST}\nprinted meanwhile"))
        assert not app.query_one("#view-line").display and _chosen(app) == ""

    _with_keys(scenario)


def test_ctrl_x_stops_only_the_shell_or_monitor_that_is_shown(live_home, shell):
    async def scenario(chat, app, pilot) -> None:
        inbox = chat.tasks.current.inbox
        with with_inbox(inbox):
            shell.run_command("sleep 60", background=True)
            shell.run_command("sleep 60", background=True)
        inbox.schedule_wakeup(60, "check the build")
        first, second = chat.background().shells
        # With none shown, and with a letter while one is, nothing stops
        await pilot.press("ctrl+x", "down", "x", "backspace")
        assert await wait_for(lambda: "ctrl+x stops it" in screen_text(app))
        assert chat.background().counts() == {"shell_count": 2, "monitor_count": 1}

        await pilot.press("ctrl+x")
        assert await wait_for(lambda: f"· stopped {first.id} ·" in screen_text(app))
        assert not first.live and second.live and "exited with code" in screen_text(app)
        assert "· 1 shell · 1 monitor" in screen_text(app) and "ctrl+x" not in screen_text(app)

        # The one that ended keeps its place, so the other shell is next and then the monitor
        await pilot.press("down")
        assert await wait_for(lambda: _chosen(app) == f"shell {second.id}")
        await pilot.press("down", "ctrl+x")
        assert await wait_for(lambda: 'stopped wake-up "check the build"' in screen_text(app))
        assert second.live and chat.background().monitor_count == 0
        assert "stopped" in transcript_text(app).splitlines()[-1]

    _with_keys(scenario)


def test_a_message_or_a_new_conversation_leaves_the_shells_view_and_a_refresh_as_the_chat_closes_is_harmless(live_home, shell):
    async def scenario(chat, app, pilot) -> None:
        chat.tasks.current.inbox.schedule_wakeup(60, "check the build")
        await pilot.press("down")
        assert await wait_for(lambda: "watches: check the build" in transcript_text(app))
        await pilot.press(*"/cost", "enter")
        assert await wait_for(lambda: REQUEST in transcript_text(app) and "watches:" not in transcript_text(app))

        await pilot.press("down")
        assert await wait_for(lambda: "watches: check the build" in transcript_text(app))
        # Cleared from elsewhere: there's nothing left to show
        chat.tasks.current.inbox.cancel_all()
        assert await wait_for(lambda: REQUEST in transcript_text(app) and chat.tasks.current.picked is None)

        # A refresh while the chat closes, its top line already gone, raises nothing
        chat.tasks.current.inbox.schedule_wakeup(60, "check the build")
        await pilot.press("down")
        assert await wait_for(lambda: "watches: check the build" in transcript_text(app))
        with app.batch_update():
            await app.query_one("#view-line").remove()
            app._refresh_bottom()

    _with_keys(scenario)


def test_down_leaves_a_selected_queued_message_before_it_goes_to_a_monitor(live_home, shell):
    async def scenario(chat, app, pilot) -> None:
        chat.tasks.current.inbox.schedule_wakeup(60, "check the build")
        chat.tasks.current.status = "running"       # an idle task starts what's queued at the app's next tick
        chat._queued.append("later")
        await pilot.press("up")
        assert await wait_for(lambda: chat._selected_queued == 0)
        await pilot.press("down")
        assert await wait_for(lambda: chat._selected_queued is None)
        assert chat.tasks.current.picked is None
        await pilot.press("down")
        assert await wait_for(lambda: chat.tasks.current.picked is not None)

    _with_keys(scenario)


def test_someone_who_scrolled_back_in_a_shells_output_stays_there_as_it_prints(live_home, shell, tmp_path):
    async def scenario(chat, app, pilot) -> None:
        with with_inbox(chat.tasks.current.inbox):
            shell.run_command("seq 100; while [ ! -f go ]; do sleep 0.05; done; echo more; sleep 60", background=True)
        await pilot.press("down")
        log = app.query_one("#transcript")
        assert await wait_for(lambda: transcript_text(app).endswith("\n100") and log.is_vertical_scroll_end)
        await pilot.press("pageup")
        assert await wait_for(lambda: not log.is_vertical_scroll_end and log.scroll_y == log.scroll_target_y)
        at = log.scroll_y
        (tmp_path / "go").touch()
        assert await wait_for(lambda: transcript_text(app).endswith("\nmore"))
        await pilot.pause()
        assert log.scroll_y == at

    _with_keys(scenario)


@pytest.mark.parametrize("read_only", [False, True])
def test_the_attached_viewer_shows_them_too_and_stops_one_unless_it_is_read_only(live_home, shell, tmp_path, read_only):
    async def scenario(chat, _app, _pilot) -> None:
        with with_inbox(chat.tasks.current.inbox):
            shell.run_command("echo first; while [ ! -f go ]; do sleep 0.05; done; echo second; sleep 60", background=True)
        chat.tasks.current.inbox.schedule_wakeup(60, "check the build")
        [running], [monitor] = chat.background().shells, chat.background().monitors
        viewer = AttachApp(AttachConnection(chat.session_id, interactive=not read_only), read_only=read_only)
        async with viewer.run_test(size=(120, 30)) as pilot:
            before = transcript_text(viewer)
            assert REQUEST in before
            await pilot.press("down")
            assert await wait_for(lambda: transcript_text(viewer).endswith("\nfirst"))
            assert _chosen(viewer) == f"shell {running.id}" and REQUEST not in transcript_text(viewer)
            (tmp_path / "go").touch()
            assert await wait_for(lambda: transcript_text(viewer).endswith("\nfirst\nsecond"))

            await pilot.press("ctrl+x")
            if read_only:
                assert "ctrl+x" not in screen_text(viewer)
            else:
                assert await wait_for(lambda: f"· stopped {running.id} ·" in screen_text(viewer) and "· 1 shell" not in screen_text(viewer))
                assert "exited with code" in screen_text(viewer)
            await pilot.press("down")
            assert await wait_for(lambda: "watches: check the build" in transcript_text(viewer))
            assert _chosen(viewer) == f"monitor {monitor.id}"
            await pilot.press("down")
            assert await wait_for(lambda: transcript_text(viewer) == before and _chosen(viewer) == "")
            assert running.live is read_only and chat.background().monitor_count == 1
            assert chat.tasks.current.picked is None      # what a viewer looks at is its own
            viewer.action_detach()

    _with_keys(scenario)


@pytest.mark.parametrize("read_only", [False, True])
def test_the_attached_viewer_goes_from_the_last_agent_to_the_monitors(read_only):
    snapshot = attach_snapshot()
    ended = {"reason": "its session closed", "at": 5.0}
    snapshot["tasks"][0].update(shell_count=0, monitor_count=0, shells=[], monitors=[
        {"id": "w1", "kind": "session", "watches": {"session": "04fb6fc5"}, "status": "ended", "since": 1.0,
         "last_event": None, "ended": ended}])
    snapshot["agents"] = {"1": [{"id": 1, "name": "code", "helper": None, "status": ""},
                                {"id": 2, "name": "explore", "helper": "h1", "status": "waiting"}]}

    async def run() -> None:
        app = AttachApp(FakeConn(snapshot), read_only=read_only)
        async with app.run_test(size=(120, 30)) as pilot:
            seen = []
            for _ in range(4):
                await pilot.pause()
                seen.append(_chosen(app))
                if seen[-1] == "monitor w1":
                    assert "its session closed" in transcript_text(app)
                await pilot.press("down")
            assert seen == ["code", "2: explore", "monitor w1", "code"]

    asyncio.run(run())


@pytest.mark.parametrize("message", [{"type": "error", "error": "no such request"},
                                     {"type": "closed", "message": "no such request"}])
def test_the_attached_viewer_says_so_when_a_stop_is_refused_or_the_session_goes(message):
    snapshot = attach_snapshot()
    snapshot["tasks"][0].update(shell_count=0, monitor_count=1, shells=[], monitors=[
        {"id": "w1", "kind": "session", "watches": {"session": "04fb6fc5"}, "status": "live",
         "since": time.time(), "last_event": None, "ended": None}])

    class Silent(FakeConn):
        def stop_background(self, task_id: int, kind: str, id: str) -> None:
            pass

    async def run() -> None:
        app = AttachApp(Silent(snapshot))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.press("down", "ctrl+x")
            assert await wait_for(lambda: "· stopping ·" in screen_text(app))
            app.handle_message(message)
            assert await wait_for(lambda: "could not stop w1: no such request" in screen_text(app) and "ctrl+x stops it" in screen_text(app))

    asyncio.run(run())


@pytest.mark.parametrize("gone", ["#view-line", "#transcript", "#agents"])
def test_a_refresh_while_the_attached_viewer_closes_and_a_widget_is_gone_raises_nothing(gone):
    snapshot = attach_snapshot()
    monitor = {"id": "w1", "kind": "session", "watches": {"session": "04fb6fc5"}, "status": "live", "since": time.time(),
               "last_event": None, "ended": None}
    snapshot["tasks"][0].update(shell_count=0, monitor_count=1, shells=[], monitors=[monitor])

    async def run() -> None:
        app = AttachApp(FakeConn(snapshot))
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.press("down")
            assert await wait_for(lambda: "watches: session 04fb6fc5" in transcript_text(app))
            await app.query_one(gone).remove()
            # Something new to draw
            app.tasks[0]["monitors"] = [{**monitor, "last_event": {"what": "it finished", "at": time.time()}}]
            app._refresh_picked()

    asyncio.run(run())


# ---------- the bar ----------


BAR = [((0, 0), ""), ((1, 0), "· 1 shell"), ((0, 1), "· 1 monitor"), ((1, 2), "· 1 shell · 2 monitors")]


def _behind(line: str) -> str:
    return line[line.index("·"):].strip() if "·" in line and ("shell" in line or "monitor" in line) else ""


def _counted(screen: str) -> list[str]:
    return [found for line in screen.splitlines() if "enter sends" not in line and (found := _behind(line))]


@pytest.mark.parametrize(("counts", "text"), BAR)
def test_the_chat_shows_the_counts_idle_and_at_work(live_home, counts, text):
    shells, monitors = counts

    async def scenario(chat, app) -> None:
        inbox = chat.tasks.current.inbox
        for n in range(shells):
            inbox.add_shell(Shell(f"p{n}", "sleep 60", 0.0, lambda: None if app.is_running else 0, lambda _n: "",
                                  lambda: None))
        for n in range(monitors):
            inbox.schedule_wakeup(60, f"note {n}")
        app._refresh_bottom()
        await asyncio.sleep(0.2)
        assert _counted(screen_text(app)) == ([text] if text else [])

        # At work without another agent beside the lead: a line of its own
        lead = Running(flow="code", step="code", name="code", is_agent=True, depth=0, started=time.monotonic())
        activity = chat.tasks.current.activity = Activity(chat.console)
        activity.running = [lead]
        app._refresh_bottom()
        await asyncio.sleep(0.2)
        screen = screen_text(app)
        assert _counted(screen) == ([text] if text else []) and "agents (" not in screen

        # With one: at the end of the agents bar
        activity.running = [lead, Running(flow="code", step="code", name="explore", is_agent=True, depth=1,
                                          started=time.monotonic())]
        app._refresh_bottom()
        await asyncio.sleep(0.2)
        [bar] = [line for line in screen_text(app).splitlines() if "agents (" in line]
        assert "explore" in bar and _behind(bar) == text
        chat.tasks.current.activity = None

    in_a_chat(scenario)


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize(("counts", "text"), BAR)
def test_the_attached_viewer_shows_the_counts_and_follows_them(counts, text, read_only):
    shells, monitors = counts
    snapshot = attach_snapshot()
    snapshot["tasks"][0].update(shell_count=shells, monitor_count=monitors)
    conn = FakeConn(snapshot)

    async def run() -> None:
        app = AttachApp(conn, read_only=read_only)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.2)
            assert _counted(screen_text(app)) == ([text] if text else [])
            conn.inbox.put({"type": "tasks", "tasks": [{**snapshot["tasks"][0], "shell_count": 3, "monitor_count": 0}]})
            assert await wait_for(lambda: _counted(screen_text(app)) == ["· 3 shells"])

    asyncio.run(run())
