# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The comment reply: posts what reaches it on the pull request that a github.pull_requests trigger started the run for. It
has no setting for another one.

Each comment starts with a hidden marker made of the flow, the node and the event. It's looked for before anything is
posted, so a run that is resumed, or a post that timed out, changes its own comment and doesn't add a second.
"""
from __future__ import annotations

import hashlib
import importlib.util
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from modulus.core.nodes import NodeError, SinkContext

_SPEC = importlib.util.spec_from_file_location("github_pack_gh", Path(__file__).resolve().parents[2] / "_gh.py")
assert _SPEC is not None and _SPEC.loader is not None
_gh = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_gh)


def check_flow(config: dict[str, Any], flow: Any, project: Any) -> Iterator[str]:
    if not isinstance(config.get("post"), bool):
        yield "needs post = true, which allows it to comment without asking, or post = false, which only shows the comment"


def send(reply_to: Any, message: str, config: dict[str, Any], ctx: SinkContext) -> None:
    text = _gh.clean(message)
    pull = _gh.target(reply_to)

    def say(what: str) -> None:
        ctx.log(what)
        ctx.answer(what)       # kept in the run's record: nobody watches it

    if pull is None:
        say("Not posted: a github.pull_requests trigger didn't start this run.")
    elif not text:
        say("Not posted: there was nothing to say.")
    elif config.get("post") is not True:
        say(f"Not posted (post = false):\n\n{text}")
    else:
        try:
            say(_post(pull, text, ctx.node))
        except _gh.GitHubError as e:
            raise NodeError(str(e)) from None


def _post(pull: Any, text: str, node: str) -> str:
    where = f"{pull.repo}#{pull.number}"
    marker = f"<!-- modulus:github:{hashlib.sha256(f'{node}|{pull.key}'.encode()).hexdigest()[:32]} -->"
    body = f"{marker}\n{text}"
    me = _gh.login()
    for attempt in range(2):
        now = _gh.gh_json("api", pull.path)
        if str(((now.get("base") or {}).get("repo") or {}).get("full_name")).lower() != pull.repo.lower():
            return f"Not posted: {where} is in another repository now."
        if now.get("state") != "open":
            return f"Not posted: {where} is closed."
        if (now.get("head") or {}).get("sha") != pull.head:
            return f"Not posted: {where} has a newer commit than {pull.head[:7]}."
        comments = f"repos/{pull.repo}/issues/{pull.number}/comments"
        # Only its own: anyone can copy a marker into a comment of theirs
        mine = next((c for c in _gh.gh_json("api", f"{comments}?per_page=100", "--paginate") or []
                     if str((c.get("user") or {}).get("login")).lower() == me.lower()
                     and str(c.get("body") or "").startswith(marker)), None)
        if mine is not None and str(mine["body"]).replace("\r\n", "\n").strip() == body.strip():
            return f"Commented on {where}."
        try:
            if mine is not None:
                _gh.gh("api", "--method", "PATCH", f"repos/{pull.repo}/issues/comments/{int(mine['id'])}", "--input", "-",
                       body={"body": body})
                return f"Updated the comment on {where}."
            _gh.gh("api", "--method", "POST", comments, "--input", "-", body={"body": body})
            return f"Commented on {where}."
        except _gh.TimedOut:
            # It may have been posted: look again before the second try
            if attempt:
                raise
    raise AssertionError("unreachable")
