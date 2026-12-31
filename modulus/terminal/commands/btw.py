# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import threading
import time

from rich.markdown import Markdown
from rich.text import Text

from modulus.core.resources.human import asking
from modulus.terminal.host import ChatHost
from modulus.terminal.screen.formatting import clip, duration


class BtwMixin(ChatHost):
    def btw_command(self, question: str) -> None:
        """Ask a side question in a background thread without interrupting or polluting this conversation."""
        question = question.strip()
        if not question:
            self.console.print(Text("  Usage: /btw <question> (ask a side question without interrupting this conversation)", style="dim"))
            return

        expanded = self._pastes.expand(question)
        deployment = self.deployment
        event = self._new_event(deployment)
        if not self._limit(event):
            return

        with self._input_lock:
            self._btw_seq += 1
            bid = self._btw_seq
            in_watch = self._in_watch
            self._view.open_btw(bid, question)

        btw_session = f"{self.conversation}-btw-{bid}"
        started = time.monotonic()

        def _worker():
            status = "error"
            try:
                with asking(None):
                    deployment.push(self.node, expanded, btw_session, None, event)
            except Exception as e:
                answer = str(e)
            else:
                if event.error:
                    answer = event.error.get("message", "failed")
                else:
                    status, answer = "done", (event.response or "").strip()
            elapsed = time.monotonic() - started
            with self._input_lock:
                self._view.update_btw(bid, status=status, answer=answer, elapsed=elapsed)
                watching = self._in_watch
            if watching:
                return
            if status == "error":
                self.console.print(Text(f"\n✕ [btw] failed ({duration(elapsed)}): {clip(answer, 120)}", style="red"))
                return
            self.console.print(Text(f"\n⏺ [btw] {clip(question, 80)} ({duration(elapsed)})", style="green"))
            if answer:
                self.console.print(Markdown(answer))

        thread = threading.Thread(target=_worker, name=f"modulus-btw-{bid}", daemon=True)
        thread.start()
        if not in_watch:
            self.console.print(Text(f"  ⏺ [btw] {clip(question, 100)}", style="cyan"))
