# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Keeping an agent from answering for the person through a terminal: what's typed into a chat counts as the person's, so nothing
goes into one while it has a question open that only they may say yes to, or that can save a rule for good.
"""

import os
import re

from code_tools.shell.parsing import after_options, inner_commands, read_by_shell
from modulus.core.resources.human import only_theirs
from modulus.core.sessions.bus import SESSION_ENV, AttachConnection, list_live_sessions

_STARTS_MODULUS = re.compile(r"modulus|uvx?|pipx|python[\d.]*")


def refuse_typing(pane: str, key: str = "") -> None:
    """
    Raise for input to a pane whose chat has such a question open, or can't say whether it has. Ctrl-c, which stops what
    runs there, always goes. A pane named by a label may be any chat's.
    """
    if key.lower() in ("ctrl-c", "ctrl+c"):
        return
    for entry in list_live_sessions():
        block = str(entry.get("rex_block") or "")
        if not block or ":" in pane and block.split(":")[-1] != pane.split(":")[-1]:
            continue
        try:
            connection = AttachConnection(str(entry["session_id"]), interactive=False)
            connection.close()
        except OSError as exc:
            raise ValueError(f"not sent: whether the chat in that pane has a question open for the person can't be read ({exc}). "
                             "Only ctrl-c can be sent there now") from exc
        for asked in connection.snapshot.get("questions") or []:
            if any(only_theirs(asked, choice) for choice in ("yes", *(asked.get("choices") or []))):
                raise ValueError("not sent: the chat in that pane has a question open that only the person may answer there. "
                                 "answer_session gives the answers that are yours to give, or passes it up; ctrl-c can be sent")


def refuse_as_the_person(command: str, pane: bool = False) -> None:
    """Raise for a command that would give an agent's answer as the person's, as far as its text tells."""
    hides = pane or SESSION_ENV in command or re.search(r"\benv\s+(-i|-\s|--ignore)", command)
    for words, host in [*inner_commands(command.lstrip("! ")), *inner_commands(read_by_shell(command))]:
        program, *args = words
        at = next((i for i, word in enumerate(words, 1) if os.path.basename(word).split(".")[0] == "modulus"), len(words))
        if hides and _STARTS_MODULUS.fullmatch(program) and any(
                rest[0] in ("answer", "attach") for rest in after_options(words[at:])):
            raise ValueError("not run: an answer given like this would count as the person's own. Use answer_session, or ask "
                             "the person to run it")
        if program == "rex" and args[:1] in (["send"], ["send-key"]) and not host:
            # Every pane its words may name: text that reads like the option doesn't hide the real one
            named = re.findall(r"(?<!\S)(?:--block[ =]|-b[ =]?)(\S+)", " ".join(args)) or [os.environ.get("REX_BLOCK", "")]
            for block in named:
                refuse_typing(block, args[-1] if args[0] == "send-key" else "")
            for text in args[1:] if args[0] == "send" else []:
                refuse_as_the_person(text, pane=True)
