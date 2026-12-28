# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A terminal chat's address, which stays, and its conversation, which /new and /sessions change (modulus/core/addresses.py).

What is sent to the chat goes by the address, so it isn't touched when the conversation changes: queued messages, workers'
reports and questions, merges. What the conversation before knew of them is gone, though, so the new one is told.
"""

from __future__ import annotations

import os
from typing import Any

from rich.text import Text

from modulus.core import addresses, reports, sessions
from modulus.core.brief import UNREADABLE, Work, from_dict
from modulus.core.protocol import SESSION_ADDRESS
from modulus.core.resources.runtime.terminal.formatting import clip
from modulus.core.resources.runtime.terminal.task import Task
from modulus.core.session_bus import _registry_entry, workers_of
from modulus.core.sessions import address_of, saved_session, session_tasks


def _place(chat: Any) -> tuple[str, str]:
    return getattr(chat.deployment, "name", "") or "", os.environ.get("MODULUS_CWD") or os.getcwd()


def _say(chat: Any, text: str, style: str = "yellow") -> None:
    chat.console.print(Text(f"  {text}", style=style))


def was(chat: Any) -> list[str]:
    """The conversations held at the chat's address before."""
    name, folder = _place(chat)
    # Of a conversation that's open in another chat too, they were held there
    return list(saved_session(name, folder, chat.conversation).get("was") or []) if name and chat.owns_address else []


def _claim(chat: Any, address: str) -> addresses.Claim | None:
    try:
        return addresses.claim(address)
    except OSError as exc:
        _say(chat, f"The session's address couldn't be locked ({exc}): it's used all the same. Don't open this conversation "
                   "in two chats at once.")
        return addresses.claim_unlocked(address)


def _claim_new(chat: Any) -> addresses.Claim:
    while True:
        if (claimed := _claim(chat, addresses.new_address())) is not None:
            return claimed


def take(chat: Any) -> None:
    """Get the chat its address and its name, as it starts and before its messages are looked up."""
    if os.environ.get("MODULUS_DISABLE_SESSION_BUS"):
        return
    name, folder = _place(chat)
    conversation = chat.conversation
    while True:
        saved = saved_session(name, folder, conversation) if name else {}
        own = address_of(saved) if saved else chat.session_id
        claimed = _claim(chat, own) if own else None
        if claimed is None or not saved or address_of(saved_session(name, folder, conversation)) == own:
            break
        # Another chat turned to the conversation before the claim (switch): it has that one's address now
        claimed.release()
    owns = claimed is not None or not own
    if claimed is None:
        claimed = _claim_new(chat)
        _say(chat, f"This conversation is open in another chat (session {own}). This one has an address of its own, "
                   f"{claimed.address}: what's sent to {own} goes there." if own else
                   f"The address this conversation had went on to a later one. This chat's is {claimed.address}.",
             "yellow" if own else "dim")
    chat.claimed = claimed
    chat.hold(claimed.address, conversation, owns)
    given = chat.name or str(saved.get("chat_name") or "")
    if given and (why := addresses.name_problem(given)):
        _say(chat, f"This chat has no name now: {why}")
        given = ""
    chat.name = given
    if saved:
        remember(chat)


def release(chat: Any) -> None:
    claimed, chat.claimed = chat.claimed, None
    if claimed is not None:
        claimed.release()


def remember(chat: Any, of: str = "", **saved: Any) -> None:
    """
    Save the chat's conversation as the folder's last, with its address unless another chat has the conversation too.
    `of` is the conversation that `saved` was read in: it isn't put with a later one.
    """
    name, folder = _place(chat)
    while name:
        with chat._input_lock:
            now = conversation, address = chat.conversation, chat.session_id if chat.owns_address else None
        if of and conversation != of:
            saved = {}
        sessions.record_session(name, folder, conversation, address=address, chat_name=chat.name or None, **saved)
        with chat._input_lock:
            if now == (chat.conversation, chat.session_id if chat.owns_address else None):
                return
        # Another thread turned to a new conversation meanwhile: the address is that one's
        saved = {}


def saved_brief(chat: Any, item: dict[str, Any]) -> Work | None:
    """The brief of a task from the saved list."""
    work = from_dict(item.get("brief"))
    # One with limits was read: it follows one that couldn't be
    if work is not None and UNREADABLE in work.held and not work.brief.fields():
        _say(chat, f"The brief that task #{item.get('id')} had can't be read: its limits don't hold any more, and what's on "
                   "its branch isn't merged until a request says to merge it.")
    return work


def take_up_brief(chat: Any, task: Task, conversation: str) -> None:
    """A task goes on with a run of `conversation` (/resume): the brief is that one's."""
    if task.session_id == conversation:
        return
    name, folder = _place(chat)
    # The task list of a conversation that began in another task is saved with that chat's first one
    lists = [conversation, conversation.rpartition("-p")[0]]
    items = [item for one in lists if name and one for item in session_tasks(name, folder, one)]
    item = next((item for item in items if item.get("session_id") == conversation), None)
    if item is None and chat.reports_to:
        # /new in another task than the first replaces its saved entry, so whether it had a brief isn't known
        item = {"id": task.id, "brief": UNREADABLE}
    task.brief = saved_brief(chat, item) if item is not None else None


def _workers(chat: Any, task_id: int) -> str:
    """The workers of a task, by name and address, with what they're doing; "" without any."""
    said = []
    for entry in reports.workers_by_task(chat.session_id).get(task_id, []):
        doing = [f"{clip(str(t.get('title') or 'no title'), 60)}: {t.get('state') or 'state not known'}"
                 for t in entry.get("tasks") or [] if isinstance(t, dict)]
        who = " ".join(str(one) for one in (entry.get("name"), entry.get("session_id")) if one)
        said.append(f"{who} ({'; '.join(doing) or 'no task'})")
    return ", ".join(said)


def _left_behind(chat: Any, task: Task, deleted: bool = False) -> str:
    """
    What a task's next conversation has to know of the one it has now, in one line; "" for nothing. Ends the job that one
    leaves unfinished.
    """
    before, parts, workers, left = chat.conversation, [], "", ""
    try:
        if workers := _workers(chat, task.id):
            parts.append(f"Workers that report here, and go on: {workers}.")
    except (OSError, ValueError) as exc:
        parts.append(f"Which workers report here couldn't be read ({exc}): list_sessions shows them.")
    try:
        left = chat.reporting.jobs.left_behind(task, "" if deleted else before) if chat.reporting is not None else ""
    except Exception as exc:
        # The flow's own function, say: /new goes on
        parts.append(f"What's left of the job isn't known: {exc}.")
    if deleted and (workers or left):
        parts.append("The job's plan and decisions were deleted with the conversation before.")
    elif workers or left:
        parts.append(f"The job's plan and decisions stay with the conversation before (--resume {before})"
                     + (f", which has {left}." if left else "."))
    return " ".join(parts)


def _from_an_older_session(chat: Any) -> bool:
    """
    Whether the /new that runs came from a session before 0.63. That one waits for a session with another id to appear,
    and sends the next task there.
    """
    sender = chat.sent.command_from("/new")
    entry = _registry_entry(sender) if sender else {}
    return bool(entry) and SESSION_ADDRESS not in (entry.get("capabilities") or [])


def new_conversation(chat: Any, task: Task | None, conversation: str, deleted: bool = False) -> None:
    """
    The chat goes on with another conversation (/new in its first task), under the same address. `deleted`: the one
    before is gone.
    """
    if _from_an_older_session(chat):
        _change_address(chat, task, conversation)
        return
    note = _left_behind(chat, task, deleted) if task is not None else ""
    with chat._input_lock:
        # Without a session bus the chat has claimed no address
        chat.hold(chat.session_id, conversation, chat.claimed is not None)
        if task is not None:
            task.session_id = conversation
            task.brief = None
    # A worker's new conversation still reports to the session that started it
    remember(chat, reports_to=chat.reports_to)
    _tell_bus(chat)
    if task is not None:
        _tell_task(chat, task, note)


def new_task_conversation(chat: Any, task: Task, conversation: str) -> None:
    """The same for /new in another task, whose workers are its own."""
    note = _left_behind(chat, task)
    with chat._input_lock:
        task.session_id = conversation
        task.brief = None
    _tell_task(chat, task, note)


def resumed(chat: Any, conversation: str) -> None:
    """The chat goes on with a run of another conversation (/resume), which keeps an address of its own."""
    if conversation == chat.conversation:
        return
    name, folder = _place(chat)
    saved = saved_session(name, folder, conversation) if name else {}
    chat.hold(chat.session_id, conversation, chat.claimed is not None and address_of(saved) in ("", chat.session_id))
    _tell_bus(chat)
    if chat.reporting is not None:
        chat.reporting.jobs.conversation = conversation


def _tell_bus(chat: Any) -> None:
    """Tell other sessions, and the viewers of this one, which conversation it has now."""
    server = getattr(chat._textual_app, "_session_bus", None)
    if server is not None:
        server.turned_to(chat.conversation, was(chat))


def _tell_task(chat: Any, task: Task, note: str) -> None:
    task.left_behind = note
    if note:
        chat._task_console(task).print(Text(f"  {note}", style="yellow"))
        chat._save_session_tasks()
    if chat.reporting is not None:
        chat.reporting.new_conversation(task)
    if chat.listening is not None:
        chat.listening.wake()


def _change_address(chat: Any, task: Task | None, conversation: str) -> None:
    """What /new did before 0.63: the chat becomes another session, and takes its messages along."""
    claimed = _claim_new(chat)
    with chat._input_lock:
        chat.sent.move(chat.session_id, claimed.address)
        chat.hold(claimed.address, conversation, True)
        if task is not None:
            task.session_id = conversation
            task.brief = None
    before, chat.claimed = chat.claimed, claimed
    remember(chat, reports_to=chat.reports_to)
    if chat._textual_app is not None:
        chat._textual_app._restart_session_bus()
    if before is not None:
        before.release()


def cant_switch(chat: Any, saved: dict[str, Any]) -> str:
    """Why the chat can't turn to a saved conversation (/sessions), or ""."""
    own = address_of(saved)
    if not own or own == chat.session_id or addresses.is_live(own):
        return ""
    if workers_of(own) or any(not report.left for report in reports.pending(own)):
        return (f"Session {saved['id']} has workers that report to its own address, {own}: open it in a chat of its own, "
                f"with --resume {saved['id']}")
    return ""


def switch(chat: Any, saved: dict[str, Any]) -> None:
    """The chat turns to a saved conversation, which `cant_switch` has nothing against. It keeps its address."""
    own, task = address_of(saved), chat.tasks.tasks.get(1)
    # Held meanwhile, so no chat that starts takes it up while its messages go along
    taken = _claim(chat, own) if own and own != chat.session_id else None
    elsewhere = bool(own) and own != chat.session_id and taken is None
    note = _left_behind(chat, task) if task is not None and saved["id"] != chat.conversation else ""
    with chat._input_lock:
        if taken is not None:
            chat.sent.adopt(own)
        chat.hold(chat.session_id, saved["id"], chat.claimed is not None and not elsewhere)
    remember(chat)
    if taken is not None:
        taken.release()
    if task is not None:
        task.brief = None       # the chosen conversation's is restored with its tasks
        task.left_behind = note
        if note:
            chat._task_console(task).print(Text(f"  {note}", style="yellow"))
