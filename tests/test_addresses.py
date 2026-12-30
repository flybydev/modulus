# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for session addresses: what stays when a chat's conversation changes, and what is reached by it."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time

import pytest
from hypothesis import given
from hypothesis import strategies as st
from typer.testing import CliRunner

from modulus.cli.main import app as cli
from modulus.core import addresses, messages, reports, sessions
from modulus.core.resources.runtime.terminal import addressing, jobs
from modulus.core.resources.runtime.terminal.sent import SentText, with_id
from modulus.core.session_bus import (
    AttachConnection,
    find_live_session,
    list_live_sessions,
    live_dir,
    session_env,
    with_session_context,
)
from tests.test_messages import chat_of, send, state
from tests.test_messages import quick as quick
from tests.test_outcomes import Gate, soon
from tests.test_reports import answer_here, ask, asker, coordinator, the_question
from tests.test_reports_to import BOSS, WORKER, chat_as, entry_of, running
from tests.test_reports_to import live as live
from tests.test_reports_to import short_home as short_home
from tests.test_session_bus import before_addresses as before_addresses

CONVERSATION = "0123456789ab"


def saved(live, conversation=CONVERSATION, **more):
    """A conversation as an earlier run of the chat left it."""
    sessions.record_session("code", str(live), conversation, **more)
    return sessions.saved_session("code", str(live), conversation)


def shown(chat):
    return "\n".join(map(str, chat.tasks.tasks[1].transcript))


def chosen(live, wanted):
    """The conversation that `--resume <wanted>` opens."""
    found = sessions.find_session(sessions.list_sessions("code", str(live)), wanted)
    return found["id"] if found else None


def session_at(wanted):
    found, problem = find_live_session(wanted)
    assert found is not None, problem
    return found


# ---------- claiming ----------

def test_new_addresses_differ_and_cant_be_taken_for_a_name_or_a_conversation(live):
    made = {addresses.new_address() for _ in range(200)}
    assert len(made) == 200 and all(len(one) == 8 and one.startswith("s-") for one in made)
    assert all(addresses.name_problem(one) for one in made)


def test_an_address_is_one_process_s_until_it_lets_go(live):
    first = addresses.claim("s-aaaaaa")
    assert first is not None and addresses.claim("s-aaaaaa") is None
    first.release()
    second = addresses.claim("s-aaaaaa")
    assert second is not None
    # Released twice, the first one doesn't free what the second has
    first.release()
    assert addresses.claim("s-aaaaaa") is None
    second.release()


def test_an_address_is_free_again_after_a_crash(live):
    held = subprocess.Popen(
        [sys.executable, "-c", "import sys, time\nfrom modulus.core import addresses\n"
         "kept = addresses.claim('s-aaaaaa')\nprint(kept is not None, flush=True)\ntime.sleep(60)"],
        stdout=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})
    try:
        assert held.stdout is not None and held.stdout.readline().strip() == "True"
        assert addresses.claim("s-aaaaaa") is None
    finally:
        held.kill()
        held.wait()
    again = addresses.claim("s-aaaaaa")
    assert again is not None
    again.release()


def test_a_second_chat_of_a_conversation_gets_its_own_address_and_leaves_the_first_ones(live):
    saved(live, "earlier", address="s-aaaaaa")
    saved(live, address="s-aaaaaa")
    first, second = chat_as(CONVERSATION), chat_as(CONVERSATION)

    async def _run():
        async with running(first):
            async with running(second):
                assert first.session_id == "s-aaaaaa" != second.session_id
                assert first.conversation == second.conversation == CONVERSATION
                assert (entry_of("s-aaaaaa")["was"], entry_of(second.session_id).get("was")) == (["earlier"], None)
                assert {e["session_id"] for e in list_live_sessions()} == {"s-aaaaaa", second.session_id}
                second._save_session_tasks()
                assert saved_address() == "s-aaaaaa"
                # Its next conversation is its own
                second.handle("/new")
                assert saved_address(second.conversation) == second.session_id
            assert saved_address() == "s-aaaaaa"

    def saved_address(conversation=CONVERSATION):
        return sessions.address_of(sessions.saved_session("code", str(live), conversation))
    asyncio.run(_run())


def test_a_chat_starts_also_when_its_address_cant_be_locked(live, monkeypatch):
    saved(live, address="s-aaaaaa")

    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(addresses, "claim", full)
    chat = chat_as(CONVERSATION)
    said = []
    monkeypatch.setattr(addressing, "_say", lambda _chat, text, style="": said.append(text))

    async def _run():
        async with running(chat):
            assert chat.session_id == "s-aaaaaa" and entry_of("s-aaaaaa")["conversation"] == CONVERSATION
    asyncio.run(_run())
    assert len(said) == 1 and "No space left" in said[0]


# ---------- conversations ----------

def test_an_address_goes_on_to_the_new_conversation_and_resuming_it_opens_the_latest(live):
    saved(live, address="s-aaaaaa")
    chat = chat_as(CONVERSATION)

    async def _run():
        async with running(chat):
            chat.handle("/new")
            assert chat.session_id == "s-aaaaaa"
            assert entry_of("s-aaaaaa")["was"] == [CONVERSATION]
    asyncio.run(_run())
    assert chosen(live, "s-aaaaaa") == chat.conversation != CONVERSATION
    assert chosen(live, CONVERSATION) == CONVERSATION
    # The one before is opened under another address, and keeps that
    older = chat_as(CONVERSATION)

    async def _again():
        async with running(older):
            assert older.session_id not in ("s-aaaaaa", CONVERSATION) and older.conversation == CONVERSATION
    asyncio.run(_again())
    assert chosen(live, older.session_id) == CONVERSATION
    assert chosen(live, "s-aaaaaa") == chat.conversation


@given(st.lists(st.tuples(st.sampled_from("abcde"), st.sampled_from(["s-1", "s-2", None])), max_size=12))
def test_an_address_is_one_conversations_whatever_is_saved(tmp_path_factory, steps):
    folder = tmp_path_factory.mktemp("sessions")
    kept, sessions.SESSIONS = sessions.SESSIONS, folder
    try:
        last = {}
        for conversation, address in steps:
            sessions.record_session("code", "/work", conversation, address=address)
            if address:
                last[address] = conversation
        entries = sessions.list_sessions("code", "/work")
        for address, conversation in last.items():
            holders = [e["id"] for e in entries if sessions.address_of(e) == address]
            assert holders in ([conversation], [])
            assert all(e["id"] not in (e.get("was") or []) for e in entries)
    finally:
        sessions.SESSIONS = kept


def test_chats_that_save_at_once_dont_undo_each_others_change(live):
    def record(worker):
        for n in range(8):
            sessions.record_session("code", f"/work{worker}", f"c{worker}-{n}", address=f"s-{worker}")
    threads = [threading.Thread(target=record, args=(worker,)) for worker in range(6)]
    for one in threads:
        one.start()
    for one in threads:
        one.join()
    for worker in range(6):
        entries = sessions.list_sessions("code", f"/work{worker}")
        assert [e["id"] for e in entries] == [f"c{worker}-{n}" for n in reversed(range(8))]
        assert [e["id"] for e in entries if sessions.address_of(e) == f"s-{worker}"] == [f"c{worker}-7"]


def test_an_address_outlasts_the_list_of_recent_conversations(live):
    saved(live, "first", address="s-aaaaaa", snippet="long ago", reports_to=BOSS)
    saved(live, "older", address="s-bbbbbb")
    saved(live, "newer", address="s-bbbbbb")
    for n in range(sessions.MAX_SESSIONS):
        saved(live, f"plain{n}")
    assert chosen(live, "s-aaaaaa") == "first" and chosen(live, "s-bbbbbb") == "newer"
    first, older = (sessions.saved_session("code", str(live), one) for one in ("first", "older"))
    assert first["reports_to"] == BOSS and "snippet" not in first
    # It mustn't take the address of the conversation it went on to
    assert sessions.address_of(older) == ""
    # One whose id is its address needs no entry
    saved(live, "one-more")
    assert sessions.saved_session("code", str(live), "plain0") == {}


def test_a_save_that_comes_late_doesnt_take_the_address_back(live, monkeypatch):
    saved(live, address="s-aaaaaa")
    chat, late = chat_as(CONVERSATION), []

    async def _run():
        async with running(chat):
            record = sessions.record_session

            def while_new_runs(*args, **more):
                if not late:
                    late.append(True)
                    chat.handle("/new")
                record(*args, **more)
            monkeypatch.setattr(sessions, "record_session", while_new_runs)
            chat._save_session_tasks()
            assert late and chosen(live, "s-aaaaaa") == chat.conversation != CONVERSATION
            assert sessions.list_sessions("code", str(live))[0]["id"] == chat.conversation
    asyncio.run(_run())


def test_a_conversation_that_another_chat_opens_as_this_one_starts_stays_that_ones(live, monkeypatch):
    """Its /sessions comes between reading the saved address and claiming it."""
    saved(live, address="s-aaaaaa")
    chat, claim, late = chat_as(CONVERSATION), addresses.claim, []

    def after_the_other(address, *args):
        if not late:
            late.append(address)
            saved(live, address="s-bbbbbb")
            late.append(claim("s-bbbbbb"))
        return claim(address, *args)
    monkeypatch.setattr(addresses, "claim", after_the_other)

    async def _run():
        async with running(chat):
            assert late[0] == "s-aaaaaa" and chat.session_id not in ("s-aaaaaa", "s-bbbbbb")
            assert chosen(live, "s-bbbbbb") == CONVERSATION
    asyncio.run(_run())
    late[1].release()


def test_tasks_read_before_a_new_conversation_arent_saved_as_its_own(live, monkeypatch):
    chat, late = chat_as(CONVERSATION), []

    async def _run():
        async with running(chat):
            chat.tasks.tasks[1].title = "of the one before"
            remember = addressing.remember

            def after_new(*args, **more):
                if not late:
                    late.append(True)
                    chat.handle("/new")
                    chat.tasks.tasks[1].title = "of the new one"
                    chat._save_session_tasks()
                remember(*args, **more)
            monkeypatch.setattr(addressing, "remember", after_new)
            chat._save_session_tasks()
            [task] = sessions.session_tasks("code", str(live), chat.conversation)
            assert late and task["title"] == "of the new one"
    asyncio.run(_run())


def test_addresses_that_went_on_leave_room_for_the_others(live, monkeypatch):
    monkeypatch.setattr(sessions, "MAX_ADDRESSES", sessions.MAX_SESSIONS + 5)
    saved(live, "first", address="s-aaaaaa")
    saved(live, WORKER)
    for n in range(sessions.MAX_SESSIONS + 10):
        saved(live, f"new{n}", address="s-bbbbbb")
    assert chosen(live, "s-aaaaaa") == "first"
    # One whose id became another's address still says that it isn't its own
    saved(live, "next", address=WORKER)
    for n in range(sessions.MAX_SESSIONS + 1):
        saved(live, f"more{n}", address="s-bbbbbb")
    saved(live, WORKER, address="")
    for n in range(sessions.MAX_SESSIONS + 1):
        saved(live, f"last{n}", address="s-bbbbbb")
    assert sessions.saved_session("code", str(live), WORKER).get("address") == ""
    assert chosen(live, "s-aaaaaa") == "first"


def test_renaming_a_conversation_keeps_its_address(live):
    saved(live, address="s-aaaaaa")
    chat = chat_as(CONVERSATION)

    async def _run():
        async with running(chat):
            # Deleted from another chat meanwhile
            sessions.delete_session("code", str(live), CONVERSATION)
            chat.rename_command("the parser")
            assert chosen(live, "s-aaaaaa") == CONVERSATION
    asyncio.run(_run())


def test_a_persons_new_isnt_taken_for_the_one_another_task_runs(live):
    chat, seen = chat_as(WORKER), []
    messages.keep(WORKER, messages.Message("m1", "input", 2, "/new", {"session": BOSS}))
    with chat.sent.at_once("m1"):
        assert chat.sent.command_from("/new") == BOSS
        other = threading.Thread(target=lambda: seen.append(chat.sent.command_from("/new")))
        other.start()
        other.join()
    assert seen == [""] and chat.sent.command_from("/new") == ""


def test_deleting_a_conversation_keeps_the_messages_of_a_chat_that_starts_with_it(live):
    saved(live, address="s-aaaaaa")
    messages.keep("s-aaaaaa", messages.Message("m1", "input", 1, "waits"))
    starts = addresses.claim("s-aaaaaa")
    assert starts is not None and sessions.delete_session("code", str(live), CONVERSATION)
    assert state("m1", "s-aaaaaa") == "queued"
    starts.release()
    saved(live, address="s-aaaaaa")
    assert sessions.delete_session("code", str(live), CONVERSATION) and state("m1", "s-aaaaaa") == "unknown"


def test_a_conversation_of_an_older_version_keeps_its_id_as_its_address(live):
    """The first start after the update: what's saved, its messages and who wrote to it go by the old id."""
    (sessions.SESSIONS / "code.json").write_text(json.dumps({str(live): [
        {"id": WORKER, "updated": "2026-12-20 10:00", "reports_to": BOSS,
         "tasks": [{"id": 1, "title": "old", "session_id": WORKER}]}]}))
    messages.keep(WORKER, messages.Message("m1", "input", 1, "sent before", {"session": BOSS}))
    turns = []
    chat = chat_of(turns)
    chat.reports_to = None

    async def _run():
        async with running(chat):
            assert await soon(lambda: state("m1") == "done")
            entry = entry_of(WORKER)
            assert (entry["session_id"], entry["conversation"], entry["reports_to"]) == (WORKER, WORKER, BOSS)
    asyncio.run(_run())
    assert turns == ["sent before"]


def test_a_live_session_of_an_older_version_is_found_and_its_id_stays_taken(live):
    """An entry as 0.62 wrote it, of a process that's still there."""
    folder = live_dir()
    folder.mkdir(parents=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listens:
        listens.bind(str(folder / f"{WORKER}.sock"))
        listens.listen()
        (folder / f"{WORKER}.json").write_text(json.dumps({
            "session_id": WORKER, "pid": os.getpid(), "deployment": "code", "folder": str(live), "started_at": time.time(),
            "socket": str(folder / f"{WORKER}.sock"), "tasks": [], "protocol": 1, "capabilities": ["message"]}))
        assert session_at(WORKER[:4])["session_id"] == WORKER
        assert addresses.claim(WORKER) is None
    # Once it has closed, the conversation is opened under the id it had
    (folder / f"{WORKER}.sock").unlink()
    freed = addresses.claim(WORKER)
    assert freed is not None
    freed.release()


def test_sessions_moves_the_messages_of_the_chosen_conversation_here_and_holds_their_address_meanwhile(live, monkeypatch):
    """A chat that starts with the conversation at that moment can't get the address, and lose them."""
    saved(live, "bbbbbbbbbbbb", address="s-bbbbbb")
    messages.keep("s-bbbbbb", messages.Message("m1", "input", 1, "sent to the other", {"session": BOSS}))
    turns, free = [], []
    chat = chat_of(turns)

    async def _run():
        async with running(chat):
            adopt = chat.sent.adopt
            monkeypatch.setattr(chat.sent, "adopt", lambda own: (free.append(addresses.claim(own)), adopt(own)))
            chat.handle("/sessions bbbbbbbbbbbb")
            assert free == [None]
            assert (chat.session_id, chat.conversation) == (WORKER, "bbbbbbbbbbbb")
            # Then the conversation is this chat's, and the address nobody's
            assert sessions.address_of(sessions.saved_session("code", str(live), "bbbbbbbbbbbb")) == WORKER
            later = addresses.claim("s-bbbbbb")
            assert later is not None
            later.release()
            assert chat.reporting is not None
            assert entry_of(WORKER)["conversation"] == chat.reporting.jobs.conversation == "bbbbbbbbbbbb"
            assert await soon(lambda: turns == ["sent to the other"])
            assert await soon(lambda: state("m1", "s-bbbbbb") == "done")
    asyncio.run(_run())


def test_a_save_in_the_middle_of_sessions_doesnt_put_this_chats_tasks_in_the_chosen_conversation(live, monkeypatch):
    its = {"id": 1, "title": "the chosen one's", "session_id": "bbbbbbbbbbbb", "requests": [{"started": 1.0, "text": "its"}]}
    saved(live, "bbbbbbbbbbbb", address="s-bbbbbb", tasks=[its], reports_to=BOSS)
    chat = chat_as(WORKER)

    def in_the_list():
        [task] = sessions.session_tasks("code", str(live), "bbbbbbbbbbbb")
        return task["title"], [one["text"] for one in task["requests"]]

    async def _run():
        async with running(chat):
            chat.tasks.tasks[1].title = "this chat's"
            chat.tasks.tasks[1].requests = [{"started": 2.0, "text": "this chat's"}]
            restore, seen = chat._restore_tasks, []

            def restore_after_a_save():
                chat._save_session_tasks()
                seen.append(in_the_list())
                restore()
            monkeypatch.setattr(chat, "_restore_tasks", restore_after_a_save)
            chat.handle("/sessions bbbbbbbbbbbb")
            assert seen == [("the chosen one's", ["its"])] and chat.reports_to == BOSS
            # Nor does what the chat had before come back with a later save
            chat._save_session_tasks()
            assert in_the_list() == ("the chosen one's", ["its"])
    asyncio.run(_run())


@pytest.mark.parametrize("closes", [False, True])
def test_messages_a_full_disk_left_at_the_old_address_run_once_when_it_has_room(live, monkeypatch, closes):
    saved(live, "bbbbbbbbbbbb", address="s-bbbbbb")
    for name, text in (("m1", "one"), ("m2", "two")):
        messages.keep("s-bbbbbb", messages.Message(name, "input", 1, text, {"session": BOSS}))
    turns, full, keep = [], [True], messages.keep
    chat, again = chat_of(turns), chat_of(turns)
    again.session_id = "bbbbbbbbbbbb"

    def keep_if_there_is_room(session, message, home=None):
        if full and message.id == "m2":
            raise OSError(28, "No space left on device")
        return keep(session, message, home)
    monkeypatch.setattr(messages, "keep", keep_if_there_is_room)

    async def _run():
        async with running(chat):
            chat.handle("/sessions bbbbbbbbbbbb")
            assert await soon(lambda: turns == ["one"] and state("m1") == "done")
            await asyncio.sleep(0.3)
            assert turns == ["one"] and state("m2", "s-bbbbbb") == "queued"
            assert shown(chat).count("No space left") == 1
            # Nobody else takes the address with the message meanwhile
            assert addresses.claim("s-bbbbbb") is None
            # Chosen once more, as if it hadn't been saved with this chat's address: that's still this chat's own
            saved(live, "bbbbbbbbbbbb", address="s-bbbbbb")
            chat.handle("/sessions bbbbbbbbbbbb")
            assert chat.owns_address and shown(chat).count("No space left") == 1
            if not closes:
                full.clear()
                assert await soon(lambda: state("m2") == "done")
        if closes:
            full.clear()
            async with running(again):
                assert await soon(lambda: state("m2") == "done")
        assert await soon(lambda: "left_at" not in sessions.saved_session("code", str(live), "bbbbbbbbbbbb"))
        later = addresses.claim("s-bbbbbb")
        assert later is not None
        later.release()
    asyncio.run(_run())
    assert turns == ["one", "two"]


@pytest.mark.usefixtures("before_addresses")
@pytest.mark.parametrize("fails", ["the new file", "the old file"])
def test_queued_messages_a_full_disk_kept_from_a_new_address_run_once(live, monkeypatch, fails):
    """The chat has them in its queue: they're handled where their files are, and not taken up again after that."""
    turns, gate, full = [], Gate(), []
    keep, change = messages.keep, messages._change
    chat = chat_of(turns, gate, reports_to=BOSS)

    def full_disk(on, do):
        def write(*args, **more):
            if full and fails == on and (on == "the new file" or args[0] == WORKER and args[1] == "m2"):
                raise OSError(28, "No space left on device")
            return do(*args, **more)
        return write
    monkeypatch.setattr(messages, "keep", full_disk("the new file", keep))
    monkeypatch.setattr(messages, "_change", full_disk("the old file", change))

    async def _run():
        async with running(chat_as(BOSS)), running(chat):
            with with_session_context(BOSS, 1, str(live)):
                for text, id in (("slow one", "m1"), ("/new", "c1"), ("two", "m2")):
                    await asyncio.to_thread(send, text, id)
            assert await soon(gate.started.is_set)
            full.append(True)
            gate.go.set()
            assert await soon(lambda: turns == ["slow one", "two"] and chat.tasks.tasks[1].status == "done")
            assert chat.session_id != WORKER
            full.clear()
            assert await soon(lambda: not messages.unsettled(WORKER)) and state("m2") == "done"
        again = chat_of(turns, reports_to=BOSS)
        again.session_id = chat.conversation
        async with running(again):
            await asyncio.sleep(0.3)
            assert again.session_id == chat.session_id and not messages.unsettled(again.session_id)
    asyncio.run(_run())
    assert turns == ["slow one", "two"]


def test_a_message_that_comes_along_while_a_request_has_it_is_over_with_that_request(live):
    chat = chat_as(WORKER)
    task = chat.tasks.tasks[1]
    messages.keep("s-bbbbbb", messages.Message("m1", "message", 1, "look", {"session": BOSS}))
    chat.sent.behind["s-bbbbbb"] = None
    assert chat.sent.joins(task, with_id(SentText("look"), "m1"))
    assert state("m1", "s-bbbbbb") == "started"
    chat.sent.bring_rest()
    assert not chat.sent.behind
    chat.sent.ended(task)
    assert state("m1") == "done"


def test_sessions_leaves_a_conversation_whose_workers_report_elsewhere(live):
    saved(live, "bbbbbbbbbbbb", address="s-bbbbbb")
    chat = chat_as(WORKER)

    async def _run():
        async with running(chat), running(chat_as("worker-of-b1", "s-bbbbbb")):
            chat.handle("/sessions bbbbbbbbbbbb")
            assert chat.conversation == WORKER
    asyncio.run(_run())


# ---------- /new, seen from others ----------

def test_a_program_that_follows_stays_attached_through_new(live):
    chat = chat_as(WORKER)

    async def _run():
        async with running(chat):
            connection = await asyncio.to_thread(AttachConnection, WORKER)
            got = []

            def read():
                for one in connection.messages():
                    got.append(one)
                    if one.get("type") == "conversation":
                        return
            reading = asyncio.create_task(asyncio.to_thread(read))
            await asyncio.sleep(0.2)
            chat.handle("/new")
            await asyncio.wait_for(reading, 10)
            assert got[-1]["conversation"] == chat.conversation and "closed" not in {one.get("type") for one in got}
            assert (await asyncio.to_thread(connection.send_and_wait, 1, "still there"))["state"] in ("queued", "started", "done")
            connection.close()
    asyncio.run(_run())


def test_a_workers_question_is_given_again_after_the_coordinators_new_and_answered_once(live):
    turns, answers = [], []
    worker, boss = chat_as(WORKER, BOSS, asker(answers, "Go on?")), coordinator(turns)

    async def _run():
        async with running(boss), running(worker):
            ask(worker)
            assert await soon(lambda: len(turns) == 1)
            boss.handle("/new", task=boss.tasks.tasks[1])
            assert boss.session_id == BOSS != boss.conversation
            # The new conversation doesn't know of the question: it's asked again, and it's still the same one
            assert await soon(lambda: len(turns) == 2)
            question = the_question(worker)["id"]
            assert all(question in turn[0] for turn in turns)
            answer_here(worker, "yes")
            assert await soon(lambda: answers == ["yes"])
            assert await soon(lambda: reports.pending(BOSS) == [] or all(r.kind != "question" for r in reports.pending(BOSS)))
            await asyncio.sleep(0.4)
            assert sum(question in turn[0] for turn in turns) == 2 and answers == ["yes"]
    asyncio.run(_run())


def test_a_coordinators_new_conversation_is_told_of_its_workers_once(live):
    turns = []
    boss = coordinator(turns)

    async def _run():
        async with running(boss):
            named = chat_as(WORKER, BOSS)
            named.name = "worker-b"
            async with running(named):
                boss.handle("/new", task=boss.tasks.tasks[1])
                [line] = [one for one in boss.tasks.tasks[1].transcript if "Workers that report here" in str(one)]
                assert f"worker-b {WORKER}" in str(line) and f"--resume {BOSS}" in str(line)
                for text in ("go on", "and now?"):
                    boss._textual_app._dispatch_text(text)
                    assert await soon(lambda text=text: any(text in turn[0] for turn in turns))
    asyncio.run(_run())
    first, second = (next(t[0] for t in turns if text in t[0]) for text in ("go on", "and now?"))
    assert "worker-b" in first and "worker-b" not in second


def test_a_job_with_parts_left_is_told_as_left_and_never_as_done(live, monkeypatch):
    monkeypatch.setattr(jobs, "LOOK_SECONDS", 0.05)
    left = {CONVERSATION: "2 items of its plan not done"}
    saved(live, address=WORKER)
    chat = chat_as(CONVERSATION, BOSS)
    chat.tasks.tasks[1].session_id = CONVERSATION
    asked = []

    def job_left(session):
        from modulus.core.session_bus import current_conversation

        asked.append((session, current_conversation()))
        return left.get(session, "")
    hook = chat._hook
    monkeypatch.setattr(chat, "_hook", lambda name: job_left if name == "job_left" else hook(name))

    async def _run():
        async with running(chat):
            reports.note_job(WORKER, 1, {"since": 1.0, "told": "", "up": BOSS})
            chat.handle("/new", task=chat.tasks.tasks[1])
            await asyncio.sleep(0.5)
            told = [r.text for r in reports.pending(BOSS)]
            assert len([t for t in told if "2 items of its plan" in t and f"--resume {CONVERSATION}" in t]) >= 1, told
            assert not any("Job done" in t for t in told), told
    asyncio.run(_run())
    assert (CONVERSATION, CONVERSATION) in asked


@pytest.mark.usefixtures("before_addresses")
def test_new_from_a_coordinator_of_an_older_version_gives_the_worker_another_address(live):
    """It waits for a session with another id in the pane, and sends the next task there."""
    turns, gate = [], Gate()
    chat = chat_of(turns, gate, reports_to=BOSS)

    async def _run():
        async with running(chat_as(BOSS)), running(chat):
            with with_session_context(BOSS, 1, str(live)):
                for text, id in (("slow one", "m1"), ("/new", "c1"), ("three", "m3")):
                    await asyncio.to_thread(send, text, id)
            assert await soon(gate.started.is_set)
            gate.go.set()
            assert await soon(lambda: chat.session_id != WORKER and state("m3") == "done")
            assert state("c1") == "done" and entry_of(chat.session_id)["reports_to"] == BOSS
            assert addresses.claim(chat.session_id) is None and not addresses.is_live(WORKER)
    asyncio.run(_run())
    assert turns == ["slow one", "three"]


def test_a_fresh_task_reaches_a_busy_worker_after_the_new_that_came_with_it(live, monkeypatch):
    from code_tools import rex
    from code_tools.sessions import send_to_session

    monkeypatch.setattr(rex, "_rex_panes", set())
    turns, gate, held_in = [], Gate(), []
    chat = chat_of(turns, gate, reports_to=BOSS)
    push = chat.deployment.push
    chat.deployment.push = lambda node, text, session, *more: (held_in.append((text, session)), push(node, text, session, *more))[1]

    async def _run():
        async with running(chat_as(BOSS)), running(chat):
            with with_session_context(BOSS, 1, str(live)):
                await asyncio.to_thread(send_to_session, WORKER, "slow one")
                assert await soon(gate.started.is_set)
                said = await asyncio.to_thread(send_to_session, WORKER, "the next job", None, True, "next")
                assert f"Sent to session {WORKER[:8]}" in said and "in a new conversation" in said, said
            gate.go.set()
            assert await soon(lambda: turns == ["slow one", "the next job"])
    asyncio.run(_run())
    assert [text for text, _ in held_in] == ["slow one", "the next job"]
    assert held_in[0][1] != held_in[1][1] == chat.conversation and chat.session_id == WORKER


# ---------- names and lookups ----------

def entry(session, conversation="", name="", was=()):
    return {"session_id": session, "conversation": conversation, "name": name, "was": list(was)}


@pytest.mark.parametrize("wanted, found", [
    ("s-aaaaaa", ["s-aaaaaa"]), ("worker-b", ["s-bbbbbb"]), ("c0ffee000001", ["s-aaaaaa"]), ("c0ffee000000", ["s-aaaaaa"]),
    ("s-b", ["s-bbbbbb"]), ("c0ffee", ["s-aaaaaa", "s-bbbbbb"]), ("s-", ["s-aaaaaa", "s-bbbbbb"]), ("worker", []), ("", [])])
def test_a_session_is_found_by_what_names_it_and_never_guessed(wanted, found):
    live = [entry("s-aaaaaa", "c0ffee000001", was=["c0ffee000000"]), entry("s-bbbbbb", "c0ffee111111", "worker-b")]
    assert [e["session_id"] for e in addresses.match(live, wanted)] == found


@pytest.mark.parametrize("name", ["", "a b", "x" * 25, "s-abcdef", "S-x", "123", "0123456789ab", "naïve", "a/b", "../x"])
def test_a_name_that_could_be_an_id_or_a_path_is_refused(live, name):
    assert addresses.name_problem(name)


def test_a_name_goes_through_new_and_restart_and_belongs_to_one_live_chat(live):
    chat = chat_as(CONVERSATION)
    chat.name = "worker-b"
    saved(live)

    async def _run():
        async with running(chat):
            assert session_at("worker-b")["session_id"] == CONVERSATION
            chat.handle("/new")
            assert session_at("worker-b")["conversation"] == chat.conversation
            assert "has the name worker-b already" in addresses.name_problem("worker-b")
            result = CliRunner().invoke(cli, ["run", "code", "--name", "worker-b"])
            assert result.exit_code == 1 and "has the name worker-b already" in result.output
    asyncio.run(_run())
    again = chat_as(chat.conversation)

    async def _again():
        async with running(again):
            assert again.name == "worker-b" and entry_of(CONVERSATION)["name"] == "worker-b"
    asyncio.run(_again())


def test_a_question_can_be_answered_by_the_workers_name(live):
    from code_tools.sessions import answer_session, list_sessions

    turns, answers = [], []
    worker = chat_as(WORKER, BOSS, asker(answers, "Go on?"))
    worker.name = "worker-b"

    async def _run():
        async with running(coordinator(turns)), running(worker):
            ask(worker)
            assert await soon(lambda: turns)
            question = the_question(worker)["id"]
            with with_session_context(BOSS, 1, str(live)):
                assert f"- {WORKER[:8]} worker-b [" in list_sessions()
                wrong = await asyncio.to_thread(answer_session, "worker-c", question, "yes")
                assert wrong.startswith("Error") and answers == []
                assert (await asyncio.to_thread(answer_session, "worker-b", question, "yes")).startswith("Answered")
            assert await soon(lambda: answers == ["yes"])
    asyncio.run(_run())


# ---------- what goes by which id ----------

def test_files_and_hooks_go_by_conversation_and_mail_by_address(live, monkeypatch):
    from code_tools import rewind
    from code_tools import state as code_state

    monkeypatch.setattr(rewind, "_origin", lambda: live)
    with with_session_context("s-aaaaaa", 1, str(live), CONVERSATION):
        assert str(code_state.session_folder()).endswith(f"/{CONVERSATION}")
        assert rewind._store().parts[-2:] == (CONVERSATION, "1")
        assert session_env()["MODULUS_SESSION"] == "s-aaaaaa"
    # What an older caller gives has no conversation: its session id is one
    with with_session_context(WORKER, 1, str(live)):
        assert str(code_state.session_folder()).endswith(f"/{WORKER}")
