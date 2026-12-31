# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus run <flow> -p "..."`: one request through a flow, without its chats. The answer (or JSON) is all that goes to
stdout, for a script to read; what's printed on the way goes to stderr.
"""
import contextlib
import json
import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from modulus.core.project import CHAT_TRIGGERS, Project, load_project, relative_path
from modulus.core.resources.attachments import ImageError, load_image, with_images
from modulus.core.serving.live import LiveDeployment, ReloadError


@dataclass
class _Answer:
    """What a request came to."""
    response: Any = None
    error: dict[str, Any] | None = None
    cost: float = 0.0
    trace: list[dict[str, Any]] = field(default_factory=list)
    run_id: str | None = None       # a flow without triggers keeps no run


def headless_flow(name: str, prompt: str, session: str, output_format: str, max_cost: float | None,
                  profile: str | None = None, images: list[str] | None = None) -> bool:
    """
    One request through a flow without its chats: it comes in through the flow's first chat trigger
    (or its first trigger), reply nodes pass what reaches them on instead of sending it, and that
    answer (or, with no reply reached, the flow's own answer) is printed, or JSON. The run is
    recorded like any other, so `modulus resume` can carry it on. A flow without triggers answers
    the request directly. True when it worked.
    """
    from modulus.core.sessions.bus import agent_session

    asked = prompt
    prompt, scope = _headless_scope(asked)
    # What an agent's command sends isn't the person's word
    said = [] if agent_session() else [prompt]
    if asked and not prompt:
        return False    # only a @scope, which was refused
    with contextlib.redirect_stdout(sys.stderr):
        try:
            project = load_project(".", profile=profile)
        except ValueError as e:
            print(e)
            return False
        as_asked = _as_asked(scope, said, session)
        if project.flow_triggers(name):
            answer = _ask_through_trigger(project, name, prompt, session, max_cost, profile, images, as_asked)
        else:
            with as_asked:
                answer = _ask_flow(project, name, prompt, session, max_cost, images)
    if answer is None:
        return False
    if output_format == "json":
        print(json.dumps({"response": answer.response, "error": answer.error, "cost": round(answer.cost, 6),
                          "session_id": session, **({"run_id": answer.run_id} if answer.run_id else {}),
                          "trace": answer.trace}, default=str))
    elif answer.error:
        print(answer.error.get("message", "failed"), file=sys.stderr)
    else:
        print(answer.response or "")
    return not answer.error


def _ask_through_trigger(project: Project, name: str, prompt: str, session: str, max_cost: float | None,
                         profile: str | None, images: list[str] | None,
                         as_asked: contextlib.AbstractContextManager[None]) -> _Answer | None:
    """The request as one of the flow's triggers would bring it in. None, and says why, when it can't be sent."""
    from modulus.core.reply import without_replies

    try:
        deployment = LiveDeployment(name, Path("."), profile=profile).start()
    except (ReloadError, ValueError) as e:
        return _cant_run(name, getattr(e, "problems", None) or [str(e)])
    try:
        attached = _load_images(images)
    except ImageError as e:
        print(e)
        return None
    triggers, steps = project.flow_triggers(name), project.flows[name].steps
    origin = next((t for t in triggers if steps[t].type in CHAT_TRIGGERS), triggers[0])
    event = deployment.new_event(origin)
    event.max_cost = max_cost
    with with_images(attached), without_replies(), as_asked:
        deployment.push(origin, prompt, session, None, event)
    return _Answer(event.response if event.responded else event.output, event.error, event.cost, event.trace, event.id)


def _ask_flow(project: Project, name: str, prompt: str, session: str, max_cost: float | None,
              images: list[str] | None) -> _Answer | None:
    """The request straight into a flow that has no triggers. None, and says why, when it can't be sent."""
    from modulus.core.build import build_flows
    from modulus.core.resources.flow import FlowError
    from modulus.core.serving.live import flow_files
    from modulus.core.verify import verify_project

    used = {relative_path("flow", n) for n in project.with_subflows([name])}
    used |= {relative_path("agent", a) for a in project.flow_agents([name])}
    used |= {file for file in flow_files(project, name) if file.endswith(".py")}     # its node types' code
    if problems := [p for p in verify_project(project) if p.split(": ", 1)[0] in used]:
        return _cant_run(name, problems)
    try:
        flow = build_flows(project, [name])[0][name]
        attached = _load_images(images)
    except (ValueError, ImageError) as e:
        print(e)
        return None
    with with_images(attached):
        try:
            result = flow.run(prompt, session_id=session, max_cost=max_cost)
            answer = _Answer(result.output, trace=result.trace)
        except FlowError as e:
            answer = _Answer(error={"message": str(e), "flow": e.flow, "step": e.step}, trace=e.trace)
    spent = getattr(flow, "last_budget", None)
    answer.cost = spent.spent if spent is not None else 0.0
    return answer


def _cant_run(name: str, problems: list[str]) -> None:
    print(f"Flow {name} can't run:\n" + "\n".join(f"  {problem}" for problem in problems))


def _asked_from() -> Path:
    """The folder the command was typed in: the paths in a request are relative to it, not to the project."""
    return Path(os.environ.get("MODULUS_CWD") or os.getcwd())


def _load_images(paths: list[str] | None) -> list[Any]:
    return [load_image(_asked_from() / Path(path).expanduser()) for path in paths or []]


def _headless_scope(prompt: str) -> tuple[str, Any]:
    """A -p request without its @scope, and the scope: none when an agent's command sends it (see core/approvals/scope.py)."""
    from modulus.core.approvals.scope import split, take
    from modulus.core.sessions.bus import agent_session

    named, rest = split(prompt)
    if named and agent_session():
        print("@scope isn't granted: an agent sent this request, and only the person can give it", file=sys.stderr)
        return rest, None
    prompt, scope, problems = take(prompt, _asked_from())
    for problem in problems:
        print(f"@scope: not granted: {problem}", file=sys.stderr)
    return prompt, scope


@contextlib.contextmanager
def _as_asked(scope: Any, said: list[str], session: str) -> Iterator[None]:
    """
    With the @scope the person gave and what they said, and what this process sends or starts marked as an agent's
    (agent_session): a -p request has no chat that would, and its agent's `modulus send` isn't the person's. One an
    agent started itself keeps that agent's session.
    """
    from modulus.core.approvals.scope import with_scope
    from modulus.core.sessions.bus import SESSION_ENV

    with with_scope(scope, said):
        if os.environ.get(SESSION_ENV):
            yield
            return
        os.environ[SESSION_ENV] = session
        try:
            yield
        finally:
            os.environ.pop(SESSION_ENV, None)


def piped_input(wait: float = 0.5) -> str:
    """
    Text piped in (`git diff | modulus run reviewer -p ...`), or "" when there's none. Standard input that isn't
    a terminal isn't always a pipe with something in it (cron, CI, a parent process holding it open), so
    it's only read when something arrives within `wait` seconds or it's already at its end.
    """
    if sys.stdin is None or sys.stdin.closed or sys.stdin.isatty():
        return ""
    try:
        sys.stdin.fileno()
    except (OSError, ValueError, AttributeError):
        try:
            return sys.stdin.read()      # text held in memory (no file to wait on): all there already
        except OSError:
            return ""                    # standard input that can't be read has nothing piped in
    try:
        import select
        ready, _, _ = select.select([sys.stdin], [], [], wait)
    except (ValueError, OSError):
        return ""
    return sys.stdin.read() if ready else ""
