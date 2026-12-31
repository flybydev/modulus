# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Live sessions that report to each other: a coordinator (BOSS), its worker, and a manager between them."""
import asyncio
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from modulus.core.sessions import bus, messages, reports
from modulus.core.sessions.bus import AttachConnection, list_live_sessions, live_dir, send_session_message
from modulus.core.sessions.messages import Message
from modulus.core.sessions.server import SessionBusServer
from modulus.terminal.chat import TerminalChat
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from modulus.terminal.sessions import reporting
from tests.support.waiting import wait_for


def attach_live(chat, home, monkeypatch, sid):
    monkeypatch.setenv("MODULUS_HOME", str(home))
    monkeypatch.delenv("MODULUS_DISABLE_SESSION_BUS", raising=False)
    chat.session_id = sid


def make_chat(responder=None) -> TerminalChat:
    agent = SimpleNamespace(llm=SimpleNamespace(get_model=lambda: "fake-model"))
    flow = SimpleNamespace(agent_names=lambda: ["lead"], agents={"lead": agent})
    node_cfg = SimpleNamespace(params={"title": "Test Chat"})

    def _push(node_name, text, session_id=None, on_event=None, cancel=None):
        reply = responder(text) if responder is not None else "ok"
        if on_event is not None:
            on_event({"event": "reply", "text": reply})
        return reply

    deployment = SimpleNamespace(
        name="code",
        root=Path.cwd(),
        memories={},
        flows={"code": flow},
        config=SimpleNamespace(nodes={"chat": node_cfg}),
        info=lambda: {"nodes": [{"name": "chat", "flows": ["code"]}]},
        push=_push,
    )
    console = Console(file=StringIO(), width=100, force_terminal=False)
    return TerminalChat(SimpleNamespace(deployment=deployment), "chat", session_id="sess1", console=console)


@pytest.fixture
def short_home() -> Iterator[Path]:
    """Short temp directory so AF_UNIX socket paths stay under macOS's 104-byte limit."""
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mbus-") as d:
        yield Path(d)


def chat_as(session_id, reports_to=None, responder=None):
    """A chat as `modulus --resume <session_id>` starts it, with --reports-to when given."""
    chat = make_chat(responder)
    chat.session_id = session_id
    chat.reports_to = reports_to
    return chat


def entry_of(session_id):
    return next(e for e in list_live_sessions() if e["session_id"] == session_id)


@pytest.fixture
def live(short_home, monkeypatch):
    """A home and folder of their own, with the session bus on and no Rex pane."""
    monkeypatch.setenv("MODULUS_HOME", str(short_home))
    monkeypatch.setenv("MODULUS_CWD", str(short_home))
    monkeypatch.chdir(short_home)
    monkeypatch.delenv("MODULUS_DISABLE_SESSION_BUS", raising=False)
    monkeypatch.delenv("REX_BLOCK", raising=False)
    return short_home


def running(chat):
    return ModulusTerminalApp(chat).run_test(size=(100, 30))


BOSS, WORKER, MANAGER = "cccc11112222", "wwww33334444", "mmmm77778888"


class Gate:
    """An answer that waits until it's let go, to have a request running for as long as a test needs it."""

    def __init__(self):
        self.started, self.go = threading.Event(), threading.Event()

    def __call__(self, text, event, _on_event):
        self.started.set()
        while not self.go.wait(0.02):
            if event.cancel.is_set():
                event.error = {"message": "Stopped", "stopped": True}
                return None
        return f"did {text}"


def boss_chat():
    """A coordinator, and every message its task was given."""
    chat, got = chat_as(BOSS), []
    chat.deployment.push = lambda _node, text, _session_id=None, _on_event=None, event=None: got.append(text)
    return chat, got


def worker_chat(answer=lambda text, event, on_event: f"did {text}", reports_to=BOSS, session=WORKER):
    """A chat whose requests end as the real runtime ends them: with the answer, or the error, on the event."""
    chat = chat_as(session, reports_to)

    def push(_node, text, _session_id=None, on_event=None, event=None):
        said = answer(text, event, on_event)
        if said is not None:
            event.response = said
        return event
    chat.deployment.push = push
    return chat


@contextlib.asynccontextmanager
async def both(worker, boss):
    async with running(boss), running(worker):
        yield


def send(text, session=WORKER):
    """As the coordinator's send_to_session gives a worker a request."""
    connection = AttachConnection(session)
    try:
        return connection.send_and_wait(1, text)
    finally:
        connection.close()


def report_of(answer, request="add g", hooks=None):
    """The one report that a worker's request leaves in the coordinator's mailbox."""
    chat = worker_chat(answer)
    chat._hook = lambda name: (hooks or {}).get(name)

    async def _run():
        async with running(chat):
            send(request)
            assert await wait_for(lambda: reports.pending(BOSS))
    asyncio.run(_run())
    [report] = reports.pending(BOSS)
    return report


def crash(session, reports_to, **task):
    """What a session that crashed leaves behind: its registry entry."""
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    file = live_dir() / f"{session}.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps({"session_id": session, "pid": gone.pid, "reports_to": reports_to, "socket": "/nowhere",
                                "tasks": [{"id": 1, "title": "", **task}]}))
    return file


def chat_of(turns, gate=None, reports_to=""):
    """A chat of session WORKER that notes the requests it's given; `gate` holds up the ones that start with "slow"."""
    def answer(text, event, on_event):
        turns.append(text)
        return gate(text, event, on_event) if gate is not None and text.startswith("slow") else f"did {text}"
    return worker_chat(answer, reports_to=reports_to)


def message_state(message_id, session=WORKER):
    return messages.status(session, message_id)["state"]


@pytest.fixture
def quick_messages(monkeypatch):
    monkeypatch.setattr(reporting, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(reporting, "SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(bus, "_STATUS_SECONDS", 0.3)


def old_report(**more):
    return {"id": "outcome-1", "kind": "outcome", "coordinator": BOSS, "worker": WORKER,
            "text": f"--- Report from session {WORKER}, task #1 ---\nfinished (done)", "summary": '"finished (done)"',
            "standing": False, "left": False, "pane": "", "pid": os.getpid(), "created": 1.0, "data": {"task": 1}, **more}


def put_report(report):
    mailbox = reports.folder() / BOSS
    mailbox.mkdir(parents=True, exist_ok=True)
    (mailbox / f"{report['id']}.json").write_text(json.dumps(report))


def first_task_transcript(chat) -> str:
    """Everything printed in the chat's first task, a line for each item."""
    return "\n".join(map(str, chat.tasks.tasks[1].transcript))


def transcript(chat):
    """What the focused task shows, as rendered, in one line."""
    return " ".join(" ".join(chat.render_ansi(getattr(item, "renderable", item), 500).split())
                    for item in chat.tasks.current.transcript)


OTHER = "oooo55556666"


def send_message(text, id="", session=WORKER, priority=""):
    """Send a message to a live session and wait for how it stands, which the reply says."""
    connection = AttachConnection(session)
    try:
        return connection.send_and_wait(1, text, id=id, priority=priority)
    finally:
        connection.close()


def take_notes(chat):
    """The running agent is given the notes that wait, and its model replies to them."""
    task = chat.tasks.tasks[1]
    assert chat._drain_task_interjections(task) == []       # not as messages of the person's
    text, read = chat.sent.notes(task, reporting.ON_THE_WAY_CHARS)
    assert read() == text
    return text


class Receiver:
    """A session that keeps messages, and answers after `slow` seconds; `lose` of them never reach it."""

    def __init__(self, home, slow=0.0, keeps=True):
        self.home, self.slow, self.got = home, slow, []
        self.server = SessionBusServer(
            session_id=WORKER, deployment="code", folder=str(home), home=home, keeps=keeps, snapshot=dict,
            on_message=lambda task, _from, text, **id: self.take("message", task or 1, text, **id),
            on_input=lambda task, text, sender="", **id: self.take("input", task, text, **id))

    def take(self, kind, task, text, id=""):
        there = messages.keep(WORKER, Message(id, kind, task, text), self.home) if id else None
        if there is None:
            self.got.append((text, id))
        time.sleep(self.slow)
        stands = {"id": id, "state": "queued"} if id else {}
        return {"queued": True, **stands} if kind == "input" else {"task": task, **stands}

    def __enter__(self):
        self.server.start()
        return self

    def __exit__(self, *exc):
        self.server.stop()

    def send(self, kind, text="go", **more):
        if kind == "message":
            return send_session_message(WORKER, text, home=self.home, **more)
        connection = AttachConnection(WORKER, home=self.home)
        try:
            return connection.send_and_wait(1, text, **more)
        finally:
            connection.close()
