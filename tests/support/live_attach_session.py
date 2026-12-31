# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A live chat session in its own process, for the attach subprocess check.

Run as ``python -m tests.support.live_attach_session <dir> <the test's process id>`` with MODULUS_HOME set. The scripted
"model" asks one approval per request and records the answer in ``<dir>/answers``. The session
runs until ``<dir>/stop`` exists, or the test's process is gone: one ended as hung can't stop it.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

from modulus.core.resources.human import ask_user
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.core.sessions.test_bus import make_chat


def main(workdir: Path, parent: int) -> None:
    def responder(text: str) -> str:
        answer = ask_user(f"Approve {text}?", ["yes", "no"])
        with (workdir / "answers").open("a", encoding="utf-8") as f:
            f.write(f"{text}={answer}\n")
        return "done"

    chat = make_chat(responder=responder)
    chat.session_id = "live-attach-sub"

    async def run() -> None:
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            (workdir / "ready").write_text("1", encoding="utf-8")
            while not (workdir / "stop").exists() and os.getppid() == parent:
                await asyncio.sleep(0.05)

    asyncio.run(run())
    time.sleep(0.1)


if __name__ == "__main__":
    main(Path(sys.argv[1]), int(sys.argv[2]))
