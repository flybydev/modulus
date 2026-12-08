# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import queue
import threading
import time
from typing import Any, Dict

from rich.markdown import Markdown
from rich.rule import Rule
from rich.text import Text

from modulus.core.resources.human import asking
from modulus.core.resources.runtime.terminal.formatting import ACCENT, clip, duration


class BtwMixin:
    def btw_command(self, question: str) -> None:
        """Ask a side question in a background thread without interrupting or polluting this conversation."""
        question = question.strip()
        if not question:
            self.console.print(Text("  Usage: /btw <question> (ask a side question without interrupting this conversation)", style="dim"))
            return

        expanded = self._pastes.expand(question)
        deployment = self.deployment
        if hasattr(deployment, "new_event"):
            event = deployment.new_event(self.node)
        else:
            from modulus.core.resources.deployment import Event
            event = Event(origin=self.node, cancel=threading.Event())
        if not self._limit(event):
            return

        with self._input_lock:
            self._btw_seq += 1
            bid = self._btw_seq
            in_watch = self._in_watch
            self._btw_panel = {
                "id": bid,
                "question": question,
                "status": "running",
                "answer": "",
                "elapsed": 0.0,
            }

        btw_session = f"{self.session_id}-btw-{bid}"
        started = time.monotonic()

        def _worker():
            try:
                with asking(None):
                    deployment.push(self.node, expanded, btw_session, None, event)
            except Exception as e:
                elapsed = time.monotonic() - started
                with self._input_lock:
                    if self._btw_panel and self._btw_panel.get("id") == bid:
                        self._btw_panel["status"] = "error"
                        self._btw_panel["answer"] = str(e)
                        self._btw_panel["elapsed"] = elapsed
                    watching = self._in_watch
                if not watching:
                    self.console.print(Text(f"\n✕ [btw] failed ({duration(elapsed)}): {clip(str(e), 120)}", style="red"))
                return
            elapsed = time.monotonic() - started
            if event.error:
                msg = event.error.get("message", "failed")
                with self._input_lock:
                    if self._btw_panel and self._btw_panel.get("id") == bid:
                        self._btw_panel["status"] = "error"
                        self._btw_panel["answer"] = msg
                        self._btw_panel["elapsed"] = elapsed
                    watching = self._in_watch
                if not watching:
                    self.console.print(Text(f"\n✕ [btw] failed ({duration(elapsed)}): {clip(msg, 120)}", style="red"))
            else:
                reply = (event.response or "").strip()
                with self._input_lock:
                    if self._btw_panel and self._btw_panel.get("id") == bid:
                        self._btw_panel["status"] = "done"
                        self._btw_panel["answer"] = reply
                        self._btw_panel["elapsed"] = elapsed
                    watching = self._in_watch
                if not watching:
                    self.console.print(Text(f"\n⏺ [btw] {clip(question, 80)} ({duration(elapsed)})", style="green"))
                    if reply:
                        self.console.print(Markdown(reply))

        thread = threading.Thread(target=_worker, name=f"modulus-btw-{bid}", daemon=True)
        thread.start()
        if not in_watch:
            self.console.print(Text(f"  ⏺ [btw] {clip(question, 100)}", style="cyan"))
