# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests that docs/protocol.md, modulus/core/protocol.py and the code agree, and that other versions are understood."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import socket
import threading
from dataclasses import fields
from pathlib import Path

import pytest

from modulus.core import messages, protocol, reports, session_bus
from modulus.core.reports import Report
from modulus.core.resources.runtime.terminal import jobs, outcomes, reporting, sent
from modulus.core.session_bus import AttachConnection, SessionBusServer, list_live_sessions, send_session_message
from tests.test_reports_to import BOSS, WORKER, chat_as, running
from tests.test_reports_to import live as live
from tests.test_reports_to import short_home as short_home
from tests.test_session_bus import _wait_for

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "docs" / "protocol.md").read_text(encoding="utf-8")


# ---------- the page and the code ----------

def section(heading, text=PAGE):
    """What is under a heading, up to the next one of any level."""
    return re.split(r"^#+ ", text.split(f"# {heading}\n", 1)[1], maxsplit=1, flags=re.M)[0]


def tables(text):
    """The names in the first column of each table."""
    return [re.findall(r"^\| `([^`]+)` \|", table, flags=re.M) for table in re.findall(r"(?:^\|.*\n)+", text, flags=re.M)]


def examples(heading):
    return [json.loads(line) for block in re.findall(r"```json\n(.*?)```", section(heading), flags=re.S)
            for line in block.splitlines()]


def test_the_page_lists_the_codes_message_types_and_version():
    assert f"**Protocol version: {protocol.VERSION}.**" in PAGE
    assert tables(section("Requests")) == [list(protocol.REQUESTS)]
    assert tables(section("Attaching")) == [list(protocol.STREAM)]
    assert tables(section("Attached requests")) == [list(protocol.ATTACH_REQUESTS), list(protocol.ATTACH_REPLIES)]
    kinds, report_fields = tables(section("Reports"))
    assert kinds == list(protocol.REPORTS)
    assert report_fields == [f.name for f in fields(Report)]


def test_the_page_lists_the_fields_and_states_of_a_kept_message():
    kept = section("Kept messages")
    [listed] = tables(kept)
    written = json.loads(messages._raw(messages.Message("m1", "input", 1, "x")))
    assert listed == list(written)
    assert re.findall(r"^- \*\*`(\w+)`:\*\*", kept, flags=re.M) == [*messages.STATES, messages.UNKNOWN]
    assert f"for {messages.KEEP_SECONDS / 86400:g} days" in kept and f"After {sent.MAX_TRIES} starts" in kept


def test_running_describes_the_fields_of_every_stream_line():
    text = (ROOT / "docs" / "running.md").read_text(encoding="utf-8")
    [lines] = [t for t in tables(section("Watching, answering and sending from a program", text)) if "snapshot" in t]
    assert set(lines) - {"type"} == set(protocol.STREAM)      # "type" is the table's own heading


def test_the_page_lists_the_fields_of_a_registry_entry(short_home, monkeypatch):
    monkeypatch.setenv("REX_BLOCK", "block:1")
    with serving(short_home, reports_to=BOSS, was=["earlier"], name="worker-b"):
        [entry] = list_live_sessions(short_home)
    assert tables(section("Finding sessions")) == [list(entry)]


def test_the_page_lists_the_fields_of_a_job_and_of_what_became_of_the_work():
    job = section("Jobs")
    assert tables(job) == [list(jobs.Job().data())]
    states = {jobs.Job(running=1).state, jobs.Job(left=("a part",)).state, jobs.Job().state}
    assert set(re.findall(r"^- \*\*`(\w+)`:\*\*", job, flags=re.M)) == states
    [merge] = re.findall(r"^- `merge`: .*", section("Reports"), flags=re.M)
    assert all(f"`{field}`" in merge for field in outcomes.MERGE_FIELDS)


def test_the_page_has_the_codes_limits():
    limits = section("Limits")
    for limit in (f"{session_bus.MAX_MESSAGE_BYTES // 1024} KB", f"{session_bus.MAX_MESSAGE_BYTES * 2 // 1024} KB",
                  f"{session_bus.MAX_STREAM_BYTES // 1024} KB", f"| {session_bus.ATTACH_QUEUE_SIZE};",
                  f"| {session_bus.MAX_OUTPUT_LINES} |", f"{outcomes.MAX_OUTCOME_BYTES // 1024} KB"):
        assert limit in limits, limit


def test_the_code_sends_the_listed_types_and_no_others():
    terminal = ROOT / "modulus" / "core" / "resources" / "runtime" / "terminal"
    sent = set()
    for file in (ROOT / "modulus/core/session_bus.py", ROOT / "modulus/core/resources/notify.py", *terminal.glob("*.py")):
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            for key, value in zip(node.keys, node.values, strict=True) if isinstance(node, ast.Dict) else ():
                if isinstance(key, ast.Constant) and key.value == "type":
                    choices = (value.body, value.orelse) if isinstance(value, ast.IfExp) else (value,)
                    sent |= {one.value for one in choices if isinstance(one, ast.Constant)}
    # "bad" is what a client makes of a line it can't read
    assert sent - {"bad"} == {*protocol.REQUESTS, *protocol.ATTACH_REQUESTS, *protocol.ATTACH_REPLIES, *protocol.STREAM}


def test_the_code_posts_the_listed_kinds_of_reports_and_no_others():
    posted = set()
    for file in (ROOT / "modulus").rglob("*.py"):
        text = file.read_text(encoding="utf-8")
        if "Report(" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and ast.unparse(node.func) in ("Report", "reports.Report") and len(node.args) > 1:
                kind = node.args[1]
                posted.add(kind.value if isinstance(kind, ast.Constant) else
                           getattr(protocol, ast.unparse(kind).rsplit(".", 1)[-1]))
    # The one without a kind (code_tools/rex.py) is only made to look up a pane
    assert posted - {""} == set(protocol.REPORTS)


# ---------- requests ----------

class serving:
    """A session that takes every request, for a `with` block."""

    def __init__(self, home, **more):
        self.got = []
        self.server = SessionBusServer(
            session_id=WORKER, deployment="code", folder=str(home), home=home,
            on_message=lambda task, sender, text: self.got.append(text) or task or 1,
            snapshot=lambda: {"tasks": [], "questions": []},
            on_input=lambda task, text, **sender: self.got.append(text) or {"queued": False},
            on_answer=lambda question, text: True,
            on_stop=lambda task, kind, id: "stopped",
            on_output=lambda task, shell, lines: "printed", **more)

    def __enter__(self):
        self.server.start()
        return self

    def __exit__(self, *exc):
        self.server.stop()

    def ask(self, request):
        """The first line that comes back for one line."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(5)
            s.connect(str(self.server.socket_path))
            s.sendall((json.dumps(request) + "\n").encode())
            with s.makefile("rb") as replies:
                return json.loads(replies.readline())


def attached_reply(home, request):
    connection = AttachConnection(WORKER, home=home, timeout=5)
    try:
        connection._send(request)
        connection._sock.settimeout(5)
        return connection._read_line()
    finally:
        connection.close()


def test_the_pages_examples_are_taken(short_home):
    asked, attached = examples("Requests"), examples("Attached requests")
    assert [r["type"] for r in asked] == list(protocol.REQUESTS)
    assert [r["type"] for r in attached] == list(protocol.ATTACH_REQUESTS)
    with serving(short_home) as session:
        assert [session.ask(r)["ok"] for r in asked] == [True] * len(asked)
        assert [attached_reply(short_home, r)["type"] for r in attached] == ["input_result", "answer_result", "stop_result"]


def test_a_session_says_its_version_and_what_it_takes(short_home):
    with serving(short_home):
        [entry] = list_live_sessions(short_home)
        connection = AttachConnection(WORKER, home=short_home)
        connection.close()
    for said in (entry, connection.snapshot):
        assert said["protocol"] == protocol.VERSION
        assert {"message", "answer", "report.question"} <= set(said["capabilities"])


@pytest.mark.parametrize("kind", ["recall", ["message"], {"a": 1}, 7])
def test_an_unknown_request_is_refused_with_the_reason_and_not_taken_as_a_message(short_home, kind):
    with serving(short_home) as session:
        for more in ({}, {"text": "Do it"}, {"attach": True}):
            reply = session.ask({"type": kind, **more})
            assert reply["ok"] is False and "unknown request type" in reply["error"]
            assert f"protocol {protocol.VERSION}" in reply["error"]
        # The one that waits for its `ack` hears it too, with a text or without
        for more in ({}, {"text": "Do it"}):
            reply = attached_reply(short_home, {"type": kind, "ack": "a1", **more})
            assert reply["type"] == "error" and reply["ack"] == "a1" and "unknown request type" in reply["error"]
        assert session.got == []


def test_unknown_fields_of_a_request_are_ignored_and_requests_of_the_last_release_are_taken(short_home):
    """Those of 0.59 are written as it writes them: without a type."""
    with serving(short_home) as session:
        assert session.ask({"type": "message", "text": "hi", "priority": "now"}) == {"ok": True, "task": 1}
        reply = attached_reply(short_home, {"type": "input", "task": 1, "text": "go", "ack": "a", "priority": "now"})
        assert reply["type"] == "input_result" and session.got == ["hi", "go"]
        assert session.ask({"to_task": None, "from": {"session": BOSS, "task": 1, "folder": "/w"}, "text": "old"}) \
            == {"ok": True, "task": 1}
        assert session.ask({"output": {"task": 1, "shell": "p1", "lines": 5}}) == {"ok": True, "output": "printed"}
        assert session.ask({"attach": True, "interactive": False})["type"] == "snapshot"
        assert session.got == ["hi", "go", "old"]


# ---------- the last release (0.59): its messages as it writes them ----------

def test_a_session_of_the_last_release_can_be_written_to(short_home):
    """Its entry names no version, and it tells requests apart by these fields alone."""
    folder = session_bus.live_dir(short_home)
    folder.mkdir(parents=True)
    got = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as old:
        old.bind(str(folder / f"{WORKER}.sock"))
        old.listen(4)
        old.settimeout(5)
        (folder / f"{WORKER}.json").write_text(json.dumps({
            "session_id": WORKER, "deployment": "code", "folder": "/w", "pid": os.getpid(), "started_at": 1.0,
            "tasks": [{"id": 1, "title": "main"}], "socket": str(folder / f"{WORKER}.sock"), "reports_to": BOSS}))

        def answer(reply):
            conn, _ = old.accept()
            with conn, conn.makefile("rb") as sent:
                got.append(json.loads(sent.readline()))
                conn.sendall((json.dumps(reply) + "\n").encode())

        def asked(reply, ask):
            thread = threading.Thread(target=answer, args=(reply,), daemon=True)
            thread.start()
            result = ask()
            thread.join(5)
            return result

        assert asked({"ok": True, "task": 1}, lambda: send_session_message(WORKER, "hi", home=short_home))["ok"]
        assert asked({"ok": True, "output": "x"},
                     lambda: session_bus.shell_output(WORKER, 1, "p1", 5, home=short_home)) == "x"
        snapshot = {"ok": True, "type": "snapshot", "session_id": WORKER, "tasks": []}
        connection = asked(snapshot, lambda: AttachConnection(WORKER, home=short_home))
        connection.close()
        assert connection.snapshot == snapshot
    message, output, attach = got
    assert message["text"] == "hi" and "attach" not in message and "output" not in message
    assert output["output"] == {"task": 1, "shell": "p1", "lines": 5} and "attach" not in output
    assert attach["attach"] is True and attach["interactive"] is True


# ---------- reports ----------

@pytest.fixture
def quick(live, monkeypatch):
    monkeypatch.setattr(reporting, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(reporting, "SETTLE_SECONDS", 0.0)
    return live


def old_report(**more):
    return {"id": "outcome-1", "kind": "outcome", "coordinator": BOSS, "worker": WORKER,
            "text": f"--- Report from session {WORKER}, task #1 ---\nfinished (done)", "summary": '"finished (done)"',
            "standing": False, "left": False, "pane": "", "pid": os.getpid(), "created": 1.0, "data": {"task": 1}, **more}


def put(report):
    mailbox = reports.folder() / BOSS
    mailbox.mkdir(parents=True, exist_ok=True)
    (mailbox / f"{report['id']}.json").write_text(json.dumps(report))


def coordinator(turns):
    return chat_as(BOSS, None, lambda text: turns.append(text) or "ok")


def transcript(chat):
    return " ".join(" ".join(chat.render_ansi(getattr(item, "renderable", item), 500).split())
                    for item in chat.tasks.current.transcript)


def test_a_report_says_its_version_and_one_of_the_last_release_has_none(live):
    reports.post(Report("new", protocol.OUTCOME, BOSS, WORKER, "x"))
    put(old_report())
    old, new = reports.pending(BOSS)
    assert (old.protocol, old.capabilities) == (protocol.UNVERSIONED, [])
    assert (new.protocol, new.capabilities) == (protocol.VERSION, list(protocol.CAPABILITIES))
    # Leaving one to the person writes it again: it still says what its worker speaks
    assert reports.leave(BOSS, old.id) and reports.pending(BOSS)[0].protocol == protocol.UNVERSIONED


def test_a_report_of_the_last_release_reaches_the_coordinator_as_it_is(quick):
    turns = []
    put(old_report())

    async def _run():
        async with running(coordinator(turns)):
            assert await _wait_for(lambda: turns and reports.pending(BOSS) == [])
    asyncio.run(_run())
    [told] = turns
    assert told.endswith(f"--- Report from session {WORKER}, task #1 ---\nfinished (done)")


def test_a_report_of_an_unknown_kind_reaches_the_coordinator_with_the_reason(quick):
    from code_tools.sessions import answer_session, list_sessions

    turns = []
    # Not a short one: list_sessions also shows the folder, whose random name can have that in it
    unknown = "handover-of-the-parser"
    put(old_report(id=unknown, kind="handover", text="Take over the parser.", standing=True, protocol=9, goal="parser"))

    async def _run():
        async with running(coordinator(turns)):
            assert await _wait_for(lambda: turns)
            with session_bus.with_session_context(BOSS, 1, str(quick)):
                refused = await asyncio.to_thread(answer_session, WORKER, unknown, "yes")
                assert "can't be answered" in refused and "unknown report type: 'handover'" in refused
                assert unknown not in await asyncio.to_thread(list_sessions)
            assert [r.id for r in reports.pending(BOSS)] == [unknown]
    asyncio.run(_run())
    [told] = turns
    assert told.startswith("[automatic] 1 report from") and "Take over the parser." in told
    assert "unknown report type: 'handover'" in told and "speaks protocol 9" in told


@pytest.mark.parametrize("change, why", [
    ({"text": None}, "its text can't be read (it speaks protocol 9, this session"),
    ({"created": "today"}, "its created can't be read"),
    ({"protocol": "two"}, "its protocol can't be read"),
    ({"worker": ...}, "it has no worker"),
])
def test_a_report_that_cant_be_read_is_skipped_with_the_reason_and_holds_up_no_other(quick, change, why):
    turns = []
    broken = {k: v for k, v in old_report(**{"id": "broken", "protocol": 9, **change}).items() if v is not ...}
    put(broken)
    put(old_report())
    chat = coordinator(turns)

    async def _run():
        async with running(chat):
            assert await _wait_for(lambda: turns and reports.pending(BOSS) == [])
            assert await _wait_for(lambda: why in transcript(chat))
            assert transcript(chat).count("was skipped") == 1
    asyncio.run(_run())
    assert len(turns) == 1 and "finished (done)" in turns[0]
    assert (reports.folder() / BOSS / "broken.json").exists()
