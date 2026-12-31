# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""How a flow's run ends: with a result, or with an error in words a person can use."""

from dataclasses import dataclass, field
from typing import Any

from modulus.core.nodes import NodeError, TemplateError


@dataclass
class FlowResult:
    output: str
    trace: list[dict[str, Any]] = field(default_factory=list)


class FlowError(Exception):
    """A step failed and nothing handles its error (it has no `on_error`)."""

    def __init__(self, message: str, flow: str, step: str | None, trace: list[dict[str, Any]],
                 stopped: bool = False):
        super().__init__(message)
        self.flow = flow
        self.step = step
        self.trace = trace
        self.stopped = stopped   # it didn't fail: someone stopped it


# Errors that explain themselves: shown as their message, without a traceback
EXPECTED_ERRORS = (NodeError, TemplateError, TimeoutError)


def error_text(error: BaseException) -> str:
    if isinstance(error, EXPECTED_ERRORS):
        return str(error)
    return f"{type(error).__name__}: {error}"
