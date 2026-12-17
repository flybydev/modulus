# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tools for managing background helper agents (`helper_result`, `stop_helper`, `message_helper`)."""

from typing import Annotated

from modulus.core.resources.agent.helpers import (
    helper_result as collect_helper_result,
)
from modulus.core.resources.agent.helpers import (
    message_helper as message_background_helper,
)
from modulus.core.resources.agent.helpers import (
    stop_helper as stop_background_helper,
)
from modulus.core.resources.tool import function


@function(
    description=(
        "Collect the answer from a background helper agent started with background=true (e.g. 'h1'). "
        "Pass wait (seconds, up to 300) to wait for it to finish; returns 'still running' if it hasn't finished yet."
    )
)
def helper_result(
    id: Annotated[str, "The helper ID returned when starting a background helper, like h1"],
    wait: Annotated[float, "Seconds to wait for the helper to finish (0 to check immediately, at most 300)"] = 0,
) -> str:
    return collect_helper_result(id, wait=wait)


@function(description="Stop a running background helper agent (e.g. 'h1').")
def stop_helper(
    id: Annotated[str, "The helper ID to stop, like h1"],
) -> str:
    return stop_background_helper(id)


@function(
    description=(
        "Send a follow-up message to a running background helper agent (e.g. 'h1'). "
        "It is steered into the helper like an interjection on its next turn."
    )
)
def message_helper(
    id: Annotated[str, "The helper ID to message, like h1"],
    text: Annotated[str, "The follow-up instruction or context to send to the running helper"],
) -> str:
    return message_background_helper(id, text)
