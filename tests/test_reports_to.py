# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for the link from a worker session to the session it reports to (`modulus --reports-to`)."""

from __future__ import annotations

import asyncio
import importlib
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from modulus.cli.main import app
from modulus.core import reports
from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
from modulus.core.session_bus import AttachConnection, SessionBusServer, list_live_sessions, with_session_context
from tests.test_session_bus import _wait_for, make_chat
from tests.test_session_bus import short_home as short_home

FUNCTIONS = str(Path(__file__).resolve().parent.parent / "modulus" / "templates" / "home" / "functions")
BOSS, WORKER, MANAGER = "cccc11112222", "wwww33334444", "mmmm77778888"


def test_a_circle_that_is_already_there_ends_the_chain(short_home):
    links = {WORKER: "a", "a": "b", "b": "a", "self": "self"}
    for session, up in links.items():
        reports.note_link(session, up, home=short_home)
    assert reports.chain_above(WORKER, short_home) == ["a", "b"]
    assert reports.chain_above("a", short_home) == ["b", "a"]
    assert reports.chain_above("self", short_home) == ["self"]
    assert reports.circle("new", WORKER, short_home) == ""
    assert "b -> a -> b" in reports.circle("b", "a", short_home)


@pytest.fixture
def live(short_home, monkeypatch):
    """A home and folder of their own, with the session bus on and no Rex pane."""
    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    monkeypatch.setenv("MODULUS_CWD", str(short_home))
    monkeypatch.chdir(short_home)
    monkeypatch.delenv("MODULUS_DISABLE_SESSION_BUS", raising=False)
    monkeypatch.delenv("REX_BLOCK", raising=False)
    if FUNCTIONS not in sys.path:
        monkeypatch.syspath_prepend(FUNCTIONS)
    return short_home


def chat_as(session_id, reports_to=None, responder=None):
    """A chat as `modulus --resume <session_id>` starts it, with --reports-to when given."""
    chat = make_chat(responder)
    chat.session_id = session_id
    chat.reports_to = reports_to
    return chat


def running(chat):
    return ModulusTerminalApp(chat).run_test(size=(100, 30))


def entry_of(session_id):
    return next(e for e in list_live_sessions() if e["session_id"] == session_id)


def test_a_worker_shows_who_it_reports_to(live):
    from code_tools.sessions import list_sessions

    async def _run():
        async with running(chat_as(BOSS)), running(chat_as(WORKER, BOSS)):
            assert entry_of(WORKER)["reports_to"] == BOSS
            assert "reports_to" not in entry_of(BOSS)
            connection = AttachConnection(WORKER, interactive=False)
            connection.close()
            assert connection.snapshot["reports_to"] == BOSS
            listed = {line[2:10]: line for line in list_sessions().splitlines()}
            assert "reports to cccc1111" in listed["wwww3333"] and "reports to" not in listed["cccc1111"]
            shown = CliRunner().invoke(app, ["events", "--list"]).output
            assert {e["session_id"]: e.get("reports_to") for e in map(json.loads, shown.splitlines())} == {
                BOSS: None, WORKER: BOSS}

    asyncio.run(_run())


def test_the_coordinator_and_its_workers_find_each_other(live):
    from modulus.core.session_bus import Coordinator, coordinator_of, workers_of

    async def _run():
        async with running(chat_as(WORKER, BOSS)):
            async with running(chat_as(BOSS)):
                assert coordinator_of(WORKER) == Coordinator(BOSS, live=True)
                assert coordinator_of(BOSS) is None
                assert [e["session_id"] for e in workers_of(BOSS)] == [WORKER]
                assert workers_of(WORKER) == []
                with with_session_context(WORKER, 1, str(live)):
                    assert coordinator_of() == Coordinator(BOSS, live=True)
                with with_session_context(BOSS, 1, str(live)):
                    assert [e["session_id"] for e in workers_of()] == [WORKER]
            # A closed coordinator is still the one it reports to
            assert coordinator_of(WORKER) == Coordinator(BOSS, live=False)
        assert coordinator_of() is None and workers_of() == []

    asyncio.run(_run())


def test_the_link_survives_new(live):
    async def _run():
        worker = chat_as(WORKER, BOSS)
        async with running(worker):
            worker.handle("/new")
            assert worker.session_id == WORKER != worker.conversation
            assert entry_of(worker.session_id)["reports_to"] == BOSS
        # The new conversation has it saved too
        again = chat_as(worker.conversation)
        async with running(again):
            assert entry_of(again.session_id)["reports_to"] == BOSS

    asyncio.run(_run())


def test_the_link_survives_a_restart_of_the_worker(live):
    async def _run():
        async with running(chat_as(WORKER, BOSS)):
            pass
        async with running(chat_as(WORKER)):
            assert entry_of(WORKER)["reports_to"] == BOSS

    asyncio.run(_run())


def test_a_session_switched_to_has_its_own_link(live):
    from modulus.core.sessions import record_session

    record_session("code", str(live), "other5556666")

    async def _run():
        worker = chat_as(WORKER, BOSS)
        async with running(worker):
            worker.handle("/sessions other5556666")
            assert "reports_to" not in entry_of(WORKER) and entry_of(WORKER)["conversation"] == "other5556666"
            worker.handle(f"/sessions {WORKER}")
            assert entry_of(WORKER)["reports_to"] == BOSS

    asyncio.run(_run())


def test_restarting_a_worker_resumes_its_session_without_the_option(live):
    from modulus.core.resources.runtime.terminal.commands import restart_argv

    # The option would be refused while the coordinator is closed
    assert restart_argv(WORKER, ["x", "run", "code", "--reports-to", BOSS])[-4:] == ["run", "code", "--resume", WORKER]
    assert restart_argv(WORKER, ["x", f"--reports-to={BOSS}"])[-2:] == ["--resume", WORKER]
    assert not any("--reports-to" in arg for arg in restart_argv(WORKER, ["x", f"--reports-to={BOSS}"]))


def test_a_restarting_terminal_is_told_the_workers_current_session(live):
    told = []
    reports = SimpleNamespace(can_resume=True, resume=lambda argv, cwd: told.append(argv[-3:]))
    worker, other = chat_as(WORKER, BOSS), chat_as("other5556666")
    worker.reports = other.reports = reports
    worker._announce_restart()
    worker.handle("/new")
    assert told == [["--no-open", "--resume", WORKER], ["--no-open", "--resume", worker.conversation]]
    # Any other chat is opened again as before
    told.clear()
    other._announce_restart()
    assert told == [["run", "code", "--no-open"]]


def test_a_worker_is_still_the_coordinators_after_it_restarts(live, monkeypatch):
    from code_tools import rex
    from code_tools.sessions import send_to_session

    # What a restarted coordinator knows of the panes it opened
    monkeypatch.setattr(rex, "_rex_panes", set())
    got: list[str] = []
    worker = chat_as(WORKER, BOSS, lambda text: (got.append(text), "done")[1])

    async def _run():
        async with running(worker):
            async with running(chat_as(BOSS)):
                pass
            async with running(chat_as(BOSS)):
                with with_session_context(BOSS, 1, str(live)):
                    assert "as a request" in send_to_session(WORKER, "task 1")
                    assert await _wait_for(lambda: got == ["task 1"])
                    sent = send_to_session(WORKER, "task 2", fresh=True)
                    assert "as a request" in sent and f"Sent to session {WORKER[:8]}" in sent and "its new session" not in sent
                    assert await _wait_for(lambda: got == ["task 1", "task 2"])

    asyncio.run(_run())


def test_a_paneless_worker_is_followed_by_its_process(live, monkeypatch):
    from code_tools import sessions

    entries = [{"session_id": "stranger", "pid": 1}, {"session_id": "in-a-pane", "pid": 2, "rex_block": "block:9"},
               {"session_id": "renewed", "pid": 2}]
    monkeypatch.setattr("modulus.core.session_bus.list_live_sessions", lambda home=None: entries)
    found = sessions._in_pane({"session_id": "before", "pid": 2}, other_than="before", wait=0)
    assert found is not None and found["session_id"] == "renewed"


LINK = f"--reports-to {BOSS}"


@pytest.mark.parametrize("command, runs", [
    ("modulus", f"modulus {LINK}"),
    ("modulus run code", f"modulus run {LINK} code"),
    ("modulus --project ~/.modulus run code", f"modulus --project ~/.modulus run {LINK} code"),
    ("modulus run modulus", f"modulus run {LINK} modulus"),
    ("cd ../other && modulus -m 'run the tests; then stop'",
     f"cd ../other && modulus {LINK} -m 'run the tests; then stop'"),
    ("cd a && FOO=1 exec /opt/bin/modulus --profile cheap run code --resume x 2>&1",
     f"cd a && FOO=1 exec /opt/bin/modulus --profile cheap run {LINK} code --resume x 2>&1"),
    ("(cd a; modulus --profile=p) # a worker", f"(cd a; modulus {LINK} --profile=p) # a worker"),
    ("modulus run code --approvals ask", f"modulus run {LINK} code --approvals ask"),
    ("modulus --approvals ask", f"modulus {LINK} --approvals ask"),
    ("modulus --reports-to abcd", None),
    ("modulus run code --reports-to=abcd", None),
    ("modulus -p 'one request'", None),
    ("modulus events --list", None),
    ("modulus run other", None),
    ("modulus --version", None),
    ("echo modulus", None),
    ("echo 'a && modulus'", None),
    ("git commit -m modulus && npm run dev", None),
    ("cat <<EOF\nmodulus\nEOF", None),
])
def test_open_terminal_links_the_modulus_chats_it_starts(live, monkeypatch, command, runs):
    from code_tools import rex

    ran = []

    def fake_rex(args, timeout=30):
        ran.append(args[-1])
        return 0, '{"block_ids": ["block:new"]}'
    monkeypatch.setattr(rex, "_rex_available", lambda: "rex")
    monkeypatch.setattr(rex, "_approve_rex_open", lambda command, direction: None)
    monkeypatch.setattr(rex, "with_coauthor", lambda command: command)
    monkeypatch.setattr(rex, "_rex_panes", set())
    monkeypatch.setattr(rex, "_run", fake_rex)
    boss = SessionBusServer(session_id=BOSS, deployment="code", folder=str(live), on_message=lambda *a: 1)
    boss.start()
    try:
        with with_session_context(BOSS, 1, str(live)):
            rex.open_terminal(command)
    finally:
        boss.stop()
    # Closed (or with its session bus off), a chat couldn't start with it as its coordinator
    with with_session_context(BOSS, 1, str(live)):
        rex.open_terminal(command)
    assert ran == [runs or command, command]


def test_the_option_names_a_live_session(live, monkeypatch):
    terminal = importlib.import_module("modulus.core.resources.runtime.terminal")
    project = live / "project"
    (project / "flows").mkdir(parents=True)
    (project / "modulus.toml").write_text("")
    (project / "flows" / "echo.toml").write_text(
        '[node.chat]\ntype = "terminal.chat"\nnext = ["say"]\n[node.say]\ntype = "template"\n'
        'template = "heard {input}"\nnext = ["answer"]\n[node.answer]\ntype = "terminal.reply"\n')
    started = []

    def fake_chat(source, node, **options):
        started.append(options)
        return SimpleNamespace(run=lambda: None, restart_argv=None, update_first=False, session_settings=dict)
    monkeypatch.setattr(terminal, "TerminalChat", fake_chat)

    def run(*args):
        monkeypatch.chdir(live)
        return CliRunner().invoke(app, ["--project", str(project), "run", "echo", *args])

    refused = run("--reports-to", "cccc")
    assert refused.exit_code == 1 and "--reports-to: No live session matches 'cccc'" in refused.output
    assert run("--reports-to", "").exit_code == 1
    assert started == []
    boss = SessionBusServer(session_id=BOSS, deployment="code", folder=str(live), on_message=lambda *a: 1)
    boss.start()
    try:
        accepted = run("--reports-to", "cccc")
        assert accepted.exit_code == 0, accepted.output
        # The full id, whatever was typed
        assert started[0]["reports_to"] == BOSS
        itself = run("--resume", BOSS, "--reports-to", "cccc")
        assert itself.exit_code == 1 and "can't report to itself" in itself.output
        # BOSS reports to a session that is closed, and that one to the one being resumed
        reports.note_link(MANAGER, WORKER)
        boss.stop()
        boss = SessionBusServer(session_id=BOSS, deployment="code", folder=str(live), on_message=lambda *a: 1,
                                reports_to=MANAGER)
        boss.start()
        around = run("--resume", WORKER, "--reports-to", "cccc")
        assert around.exit_code == 1 and len(started) == 1
        assert f"{WORKER} -> {BOSS} -> {MANAGER} -> {WORKER}" in around.output
    finally:
        boss.stop()
    assert run().exit_code == 0 and started[1]["reports_to"] is None


def test_a_resumed_session_whose_link_now_closes_a_circle_starts_without_it(live):
    async def _run():
        # The worker reported to the boss, which has a coordinator by now: the manager, which reports to the worker
        async with running(chat_as(WORKER, BOSS)):
            pass
        # The boss is kept from the circle itself when it can know of the closed worker's link
        async with running(chat_as(MANAGER, WORKER)), running(chat_as(BOSS, MANAGER)):
            assert "reports_to" not in entry_of(BOSS)
        # On 0.59, the worker didn't note it
        shutil.rmtree(reports.folder() / WORKER / "links")
        async with running(chat_as(MANAGER, WORKER)), running(chat_as(BOSS, MANAGER)):
            again = chat_as(WORKER)
            async with running(again):
                assert "reports_to" not in entry_of(WORKER) and again.reports_to is None
                connection = AttachConnection(WORKER, interactive=False)
                connection.close()
                said = " ".join(str(connection.snapshot["transcript"]).replace("\\n", " ").split())
                assert said.count("no longer reports to another one") == 1
                assert f"{WORKER} -> {BOSS} -> {MANAGER} -> {WORKER}" in said
                assert reports.chain_above(BOSS) == [MANAGER, WORKER]
        # For good: also once the others are gone
        for session in (BOSS, MANAGER):
            reports.note_link(session, "")
        async with running(chat_as(WORKER)):
            assert "reports_to" not in entry_of(WORKER)

    asyncio.run(_run())


@pytest.mark.parametrize("resumed, refused", [(BOSS, True), (MANAGER[:6], True), (WORKER, False)])
def test_open_terminal_doesnt_make_a_worker_of_a_session_above(live, monkeypatch, resumed, refused):
    from code_tools import rex

    reports.note_link(BOSS, MANAGER)
    boss = SessionBusServer(session_id=BOSS, deployment="code", folder=str(live), on_message=lambda *a: 1,
                            reports_to=MANAGER)
    boss.start()
    try:
        with with_session_context(BOSS, 1, str(live)):
            command = f"modulus run code --resume {resumed}"
            if refused:
                with pytest.raises(ValueError, match="can't report to itself"):
                    rex._as_worker(command)
            else:
                assert f"--reports-to {BOSS}" in rex._as_worker(command)
    finally:
        boss.stop()


def test_links_that_already_go_in_a_circle_are_followed_once(live):
    for session, up in ((WORKER, BOSS), (BOSS, MANAGER), (MANAGER, BOSS)):
        reports.note_link(session, up)
    assert reports.chain_above(WORKER) == [BOSS, MANAGER]
    assert reports.circle("new", WORKER) == ""


def test_the_default_command_takes_the_option(live, monkeypatch):
    given = {}
    monkeypatch.setattr("modulus.cli.commands.code", lambda *args, **options: given.update(options) or True)
    assert CliRunner().invoke(app, ["--reports-to", "cccc"]).exit_code == 0
    assert given["reports_to"] == "cccc"
