# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Background helper agent registry and lifecycle management."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from modulus.core.resources.inbox import TaskInbox

_MAX_WAIT = 300.0
_MAX_INBOX_REPLY = 4000


@dataclass
class HelperHandle:
    """State for one background AgentTool run."""

    id: str
    tool_name: str
    agent_name: str
    task: str
    isolation: str | None = None
    read_only: bool = False
    cancel: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    interjections: list[str] = field(default_factory=list)
    steer_now: threading.Event = field(default_factory=threading.Event)
    result: str | None = None
    error: str | None = None
    collected: bool = False
    delivered: bool = False
    caller_finished: bool = False
    inbox: TaskInbox | None = None
    inbox_gen: int | None = None
    unregister_watcher: Callable[[], None] | None = None
    thread: threading.Thread | None = None
    # Tells whoever follows the caller's request that this helper ended (set while that request can still hear it)
    emit_done: Callable[[dict[str, Any]], None] | None = None
    # Passes on what it does until then
    emit: Callable[[dict[str, Any]], None] | None = None
    emit_lock: threading.Lock = field(default_factory=threading.Lock)

    def report(self, event: dict[str, Any]) -> None:
        """Pass on one of this helper's own events, until its `step_done` is out."""
        with self.emit_lock:
            if self.emit is not None and self.emit_done is not None:
                try:
                    self.emit(event)
                except Exception:
                    pass        # as in report_done

    def report_done(self, **how: Any) -> None:
        """Emit this helper's `step_done`, once: when it ends, or when its caller finishes before it."""
        # Emitted under the lock, so a caller that finishes meanwhile doesn't end its request before the event is out
        with self.emit_lock:
            emit, self.emit_done = self.emit_done, None
            if emit is not None:
                try:
                    emit(how)
                except Exception:
                    pass        # whoever is watching must not keep the helper from finishing

    def drain_interjections(self) -> list[str]:
        with self.lock:
            if not self.interjections:
                return []
            msgs = list(self.interjections)
            self.interjections.clear()
            self.steer_now.clear()
            return msgs

    def steer_requested(self) -> bool:
        return self.steer_now.is_set()

    def unregister(self) -> None:
        unreg = self.unregister_watcher
        self.unregister_watcher = None
        if unreg is not None:
            try:
                unreg()
            except Exception:
                pass

    def stop(self) -> None:
        """Cancel this helper, mark it collected, and unregister its inbox watcher."""
        with self.lock:
            self.collected = True
        self.cancel.set()
        self.unregister()

    def format_inbox_message(self) -> str:
        from modulus.core.resources.agent.records import _clip

        if self.error:
            body = f"failed: {_clip(self.error.strip(), _MAX_INBOX_REPLY)}"
        else:
            body = _clip((self.result or "").strip(), _MAX_INBOX_REPLY)
        return f"[automatic] helper {self.id} ({self.tool_name}) finished: {body}"

    def deliver_if_needed(self) -> bool:
        """Deliver the finished result to the task inbox if it outlived the caller and wasn't collected."""
        with self.lock:
            if self.delivered or self.collected or self.cancel.is_set():
                return False
            if not self.done.is_set() or not self.caller_finished:
                return False
            if self.inbox is None or self.isolation == "worktree":
                return False
            if self.error:
                # The request that wanted this is over: its failure would wake the task as a request of its own,
                # with nothing to do but report it (and carry on whatever that task left unfinished)
                self.delivered = True
                return False
            self.delivered = True
            inbox = self.inbox
            gen = self.inbox_gen
            msg = self.format_inbox_message()
        self.unregister()
        return inbox.deliver(msg, generation=gen)


_helpers_lock = threading.Lock()
_helpers: dict[str, HelperHandle] = {}
_helper_seq = 0


def next_helper_id() -> str:
    global _helper_seq
    with _helpers_lock:
        _helper_seq += 1
        return f"h{_helper_seq}"


def register_helper(handle: HelperHandle) -> None:
    with _helpers_lock:
        _helpers[handle.id] = handle


def get_helper(helper_id: str) -> HelperHandle | None:
    with _helpers_lock:
        return _helpers.get(helper_id)


def helper_result(id: str, wait: float = 0) -> str:
    """Collect a finished background helper's answer, or report that it is still running."""
    handle = get_helper(id)
    if handle is None:
        raise ValueError(f"no helper '{id}'")
    wait_s = max(0.0, min(float(wait), _MAX_WAIT))
    if wait_s > 0 and not handle.done.is_set():
        handle.done.wait(timeout=wait_s)
    if not handle.done.is_set():
        return f"helper {id} ({handle.tool_name}) is still running"
    with handle.lock:
        handle.collected = True
    handle.unregister()
    if handle.error:
        return f"helper {id} ({handle.tool_name}) failed: {handle.error}"
    return handle.result or ""


def stop_helper(id: str) -> str:
    """Stop a running background helper."""
    handle = get_helper(id)
    if handle is None:
        raise ValueError(f"no helper '{id}'")
    if handle.done.is_set():
        handle.stop()
        return f"helper {id} ({handle.tool_name}) already finished"
    handle.stop()
    handle.done.wait(timeout=2.0)
    return f"stopped helper {id} ({handle.tool_name})"


def message_helper(id: str, text: str) -> str:
    """Send a follow-up message into a running background helper (steered in on its next turn)."""
    handle = get_helper(id)
    if handle is None:
        raise ValueError(f"no helper '{id}'")
    if not text or not text.strip():
        raise ValueError("text is required")
    if handle.done.is_set():
        return f"helper {id} ({handle.tool_name}) has already finished"
    with handle.lock:
        handle.interjections.append(text.strip())
        handle.steer_now.set()
    return f"sent message to helper {id} ({handle.tool_name})"


def on_caller_done(
    handles: list[HelperHandle],
    emit: Callable[[dict[str, Any]], None] | None = None,
    cancel: threading.Event | None = None,
) -> None:
    """
    Called when the agent that spawned background helpers finishes its turn:
    - Wait for outstanding worktree helpers so their edits are applied before the step ends.
    - Mark non-worktree helpers as having outlived the caller so their answer is delivered via inbox.
    - Close the step of one that's still running: nothing follows the request once it's over.
    """
    if not handles:
        return
    for h in list(handles):
        if h.isolation == "worktree":
            if not h.done.is_set():
                if emit is not None:
                    emit({"event": "tool", "tool": h.tool_name, "summary": f"waiting for helper {h.id}"})
                while not h.done.wait(timeout=0.2):
                    if cancel is not None and cancel.is_set():
                        h.cancel.set()
                        break
                h.done.wait(timeout=5.0)
            h.report_done(still_running=True)
            with h.lock:
                h.collected = True
            h.unregister()
        else:
            h.report_done(still_running=True)
            with h.lock:
                h.caller_finished = True
            h.deliver_if_needed()
