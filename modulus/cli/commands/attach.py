# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

import typer

from modulus.core.resources.human import only_theirs, pick
from modulus.core.sessions import messages
from modulus.core.sessions.bus import (
    TRANSCRIPT_KEYS,
    AttachConnection,
    agent_session,
    find_live_session,
    list_live_sessions,
    message_state,
    withdraw_message,
)
from modulus.core.sessions.messages import PRIORITIES, UNKNOWN, WITHDRAWN, valid_id
from modulus.core.text import numbered


def _describe(entry: dict) -> str:
    # Whole minutes only: the terminal's duration() is for how long work took, to the second
    age = max(0, int(time.time() - float(entry.get("started_at") or time.time())))
    tasks = len(entry.get("tasks") or [])
    name = f" {entry['name']}" if entry.get("name") else ""
    return f"{entry.get('session_id')}{name}  {entry.get('deployment', '')}  {entry.get('folder', '')}  {tasks} task(s)  {age // 60}m"


def pick_session(ask: Callable[[str], str] = input, interactive: bool | None = None) -> str | None:
    """List live sessions and choose one by number or id prefix."""
    sessions = list_live_sessions()
    if not sessions:
        typer.echo("No live sessions. Start one with `modulus` and try again.")
        return None
    for i, entry in enumerate(sessions, 1):
        typer.echo(f"  {i}. {_describe(entry)}")
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not interactive:
        return None
    answer = ask("Attach to (number or id): ").strip()
    if (chosen := numbered(answer, sessions)) is not None:
        return str(chosen["session_id"])
    return answer or None


def attach(session: str | None = None, ask: Callable[[str], str] = input, interactive: bool | None = None,
           read_only: bool = False) -> bool:
    """Attach to a live session by id or prefix, or pick one; it can type and answer unless read_only."""
    if session is None:
        session = pick_session(ask, interactive)
        if session is None:
            return False
    entry, error = find_live_session(session)
    if entry is None:
        typer.echo(error)
        return False
    try:
        conn = AttachConnection(str(entry["session_id"]), interactive=not read_only)
    except OSError as exc:
        typer.echo(f"Could not attach: {exc}")
        return False
    from modulus.terminal.screen.attach_app import AttachApp

    AttachApp(conn, read_only=read_only).run()
    conn.close()
    return True


# `modulus events`, `modulus answer` and `modulus send` are attach for programs: a supervising agent reads the
# session's events as JSON lines, answers a question by its id and sends messages, instead of reading the terminal
# and typing into it (which races whatever the screen shows next).

def _print_json(payload: dict, out: TextIO | None = None) -> None:
    line = json.dumps(payload, default=str)
    if out is None:
        typer.echo(line)
    else:
        out.write(line + "\n")
        out.flush()


def _pick_live_session(session: str | None) -> tuple[dict | None, int]:
    """The session named by id or prefix, or the only live one; an exit code when there isn't one."""
    if session is None:
        sessions = list_live_sessions()
        if len(sessions) == 1:
            return sessions[0], 0
        if not sessions:
            typer.echo("No live sessions. Start one with `modulus` and try again.")
            return None, 1
        # Several: the one started in this folder is almost always the one meant
        here = Path(os.environ.get("MODULUS_CWD") or os.getcwd()).resolve()
        local = [e for e in sessions if e.get("folder") and Path(str(e["folder"])).resolve() == here]
        if len(local) == 1:
            return local[0], 0
        typer.echo("Several sessions are live: name one by id or prefix.")
        for entry in sessions:
            typer.echo(f"  {_describe(entry)}")
        return None, 2
    entry, error = find_live_session(session)
    if entry is None:
        typer.echo(error)
        return None, 1
    return entry, 0


def events(session: str | None = None, output: str | None = None, transcripts: bool = False,
           list_only: bool = False) -> int:
    """Print a live session's events as JSON lines until it ends; the exit code to use."""
    if list_only:
        for entry in list_live_sessions():
            _print_json(entry)
        return 0
    entry, code = _pick_live_session(session)
    if entry is None:
        return code
    try:
        conn = AttachConnection(str(entry["session_id"]), interactive=False)
    except OSError as exc:
        typer.echo(f"Could not attach: {exc}")
        return 1
    out: TextIO | None = None
    if output:
        path = Path(output)
        if not path.is_absolute():
            path = Path(os.environ.get("MODULUS_CWD") or os.getcwd()) / path
        out = path.open("a", encoding="utf-8")
    ended = 0
    try:
        snapshot = dict(conn.snapshot)
        if not transcripts:
            snapshot = {k: v for k, v in snapshot.items() if k not in TRANSCRIPT_KEYS}
        _print_json(snapshot, out)
        for msg in conn.messages():
            _print_json(msg, out)
            if msg.get("type") == "closed" and "dropped" in str(msg.get("message", "")):
                ended = 1
    except KeyboardInterrupt:
        pass
    finally:
        conn.close()
        if out is not None:
            out.close()
    return ended


def answer_question(session: str | None, question_id: str | None = None, text: str | None = None) -> int:
    """Answer a session's pending question by id (or list them); prints JSON; the exit code to use."""
    entry, code = _pick_live_session(session)
    if entry is None:
        return code
    try:
        conn = AttachConnection(str(entry["session_id"]), interactive=question_id is not None)
    except OSError as exc:
        typer.echo(f"Could not attach: {exc}")
        return 1
    try:
        pending = [q for q in conn.snapshot.get("questions") or [] if isinstance(q, dict)]
        if question_id is None:
            for asked in pending:
                _print_json(asked)
            return 0
        asked = next((q for q in pending if q.get("id") == question_id), None)
        if asked is None:
            withdrawn = (conn.snapshot.get("withdrawn") or {}).get(question_id)
            _print_json({"id": question_id, "accepted": False,
                         "error": f"question {question_id} was withdrawn: {withdrawn}" if withdrawn is not None else
                         f"no pending question with id {question_id} (already answered, or never asked)"})
            return 1
        if text is None:
            _print_json({"id": question_id, "accepted": False, "error": "give the answer after the question id"})
            return 2
        picked = pick(text, asked.get("choices"))
        # Run by a session's agent, this is that agent's answer, with answer_session's limits
        if agent_session() and (why := only_theirs(asked, picked)):
            _print_json({"id": question_id, "accepted": False,
                         "error": f"{why}. Else answer no, or leave it to them (answer_session with pass_up=true)"})
            return 1
        person = sys.stdin is not None and sys.stdin.isatty()
        try:
            # Without a terminal it may be a script. An agent's is its session's, also in a terminal (AttachConnection)
            accepted = conn.answer_and_wait(question_id, picked, from_person=person)
        except OSError as exc:
            _print_json({"id": question_id, "accepted": False, "error": str(exc)})
            return 1
        result: dict = {"id": question_id, "answer": picked, "accepted": accepted}
        if accepted and not person and only_theirs({}, picked):
            result["note"] = "no rule was saved: without a terminal, the answer can't be told to be the person's"
        if not accepted:
            result["error"] = "someone else answered it first, or it was withdrawn"
        _print_json(result)
        return 0 if accepted else 1
    finally:
        conn.close()


def message_status(session: str, message_id: str, withdraw: bool = False) -> int:
    """
    Print how a message to a session stands, also when that has closed; the exit code is 1 when it isn't there. With
    `withdraw`, take it back first; the exit code is 1 when it had started or was over.
    """
    entry, problem = find_live_session(session)
    if entry is None and not (messages.folder() / session).is_dir():
        _print_json({"id": message_id, "error": f"{problem} For one that has closed, give its whole id."})
        return 2
    try:
        sid = str(entry["session_id"]) if entry is not None else session
        found = withdraw_message(sid, message_id, agent_session()) if withdraw else message_state(sid, message_id)
    except (OSError, ValueError) as exc:
        _print_json({"id": message_id, "error": str(exc)})
        return 2
    _print_json(found)
    return int(found["state"] != WITHDRAWN if withdraw else found["state"] == UNKNOWN)


def send(session: str | None, text: str, task: int | None = None, message_id: str | None = None,
         priority: str | None = None) -> int:
    """Send a session a message, or a command like /budget off, as the person's own; prints JSON; the exit code."""
    if message_id is not None and not valid_id(message_id):
        _print_json({"accepted": False, "error": "an id has up to 100 letters, digits, _, - and ., and doesn't start "
                                                 "with a dot"})
        return 2
    if priority is not None and priority not in PRIORITIES:
        _print_json({"accepted": False, "error": f"a priority is one of {', '.join(PRIORITIES)}"})
        return 2
    entry, code = _pick_live_session(session)
    if entry is None:
        return code
    try:
        conn = AttachConnection(str(entry["session_id"]), interactive=True)
    except OSError as exc:
        typer.echo(f"Could not attach: {exc}")
        return 1
    try:
        target = task if task is not None else int(conn.snapshot.get("focused") or 1)
        try:
            done = conn.send_and_wait(target, text, id=message_id or "", priority=priority or "",
                                      from_person=sys.stdin is not None and sys.stdin.isatty())
        except OSError as exc:
            _print_json({"task": target, "accepted": False, "error": str(exc)})
            return 1
        # A null priority: the session runs an older Modulus, which doesn't go by it
        _print_json({"task": target, "accepted": True, "kept": "id" in done, **({"priority": None} if priority else {}), **done})
        return 0
    finally:
        conn.close()


def _start_log(folder: Path) -> Path:
    """Where a started session's output goes: its terminal output has no terminal to go to."""
    import tempfile
    logs = Path(tempfile.gettempdir()).resolve() / f"modulus-sessions-{getattr(os, 'getuid', lambda: 0)()}"
    logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    return logs / f"{time.strftime('%Y%m%d-%H%M%S')}-{folder.name or 'root'}.log"


def start(text: str | None = None, folder: str | None = None, profile: str | None = None,
          wait: float = 60.0) -> int:
    """
    Start the code agent's chat without a terminal, in the background, with `text` as its first message; print
    the session as JSON once it's live. Supervise it with events, answer and send; end it with stop.
    """
    import subprocess
    import sys

    where = Path(folder or os.environ.get("MODULUS_CWD") or os.getcwd()).expanduser().resolve()
    if not where.is_dir():
        _print_json({"started": False, "error": f"no folder {where}"})
        return 1
    log = _start_log(where)
    args = [sys.executable, "-c", "from modulus.cli.main import app; app()", "--headless"]
    if text:
        args += ["--message", text]
    if profile:
        args += ["--profile", profile]
    env = {k: v for k, v in os.environ.items() if k not in ("MODULUS_CWD", "REX_BLOCK")}
    with log.open("ab") as out:
        child = subprocess.Popen(args, cwd=where, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                 stderr=subprocess.STDOUT, start_new_session=True)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        entry = next((e for e in list_live_sessions() if e.get("pid") == child.pid), None)
        if entry is not None:
            _print_json({"started": True, "session_id": entry["session_id"], "pid": child.pid,
                         "folder": str(where), "log": str(log)})
            return 0
        if child.poll() is not None:
            tail = log.read_text(encoding="utf-8", errors="replace")[-2000:]
            _print_json({"started": False, "error": f"it exited with code {child.returncode}", "log": str(log),
                         "output": tail})
            return 1
        time.sleep(0.2)
    _print_json({"started": False, "error": f"no live session after {wait:g}s (still starting?)", "pid": child.pid,
                 "log": str(log)})
    return 1


def stop(session: str | None = None, wait: float = 15.0) -> int:
    """End a live session the way /quit does (running requests are paused, so --resume carries them on)."""
    import signal

    entry, code = _pick_live_session(session)
    if entry is None:
        return code
    pid = int(entry["pid"])
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        _print_json({"session_id": entry["session_id"], "stopped": False, "error": str(exc)})
        return 1
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if not any(e.get("pid") == pid for e in list_live_sessions()):
            _print_json({"session_id": entry["session_id"], "stopped": True})
            return 0
        time.sleep(0.2)
    _print_json({"session_id": entry["session_id"], "stopped": False, "error": f"still running after {wait:g}s"})
    return 1
