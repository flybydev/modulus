# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a run leaves: the trace the chat has of the coding flow, and the line a subagent's result ends with."""
import json
import time

RUN = [{"node": "code", "flow": "code", "steps": []}]


def hangs(_trace):
    time.sleep(30)


def raises(_trace):
    raise KeyError("no such step")


def nested(trace):
    """A run's trace as the chat has it: the coding flow is a step of the chat's own flow."""
    return [{"node": "code", "flow": "code", "output": "x", "steps": [
        {"step": "coding", "flow": "coding", "trace": trace}, {"step": "answer", "output": "x"}]}]


def step(name, output="", **data):
    return {"step": name, "output": json.dumps(data) if data else output}


def delegate_result(text: str) -> dict:
    """The structured line a worktree delegate's result ends with."""
    import json

    from modulus.core.resources.agent.subagent import RESULT_TAG
    line = next(ln for ln in text.splitlines() if ln.startswith(RESULT_TAG))
    return json.loads(line[len(RESULT_TAG):])
