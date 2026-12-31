# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Helper agents: what keeps them running when their own calls fail."""




def test_a_retry_inside_a_helper_waits_on_its_combined_stop_signal():
    """A helper's stop signal joins its own and its caller's: a model retry's pause has to be able to wait on it."""
    import threading
    import time

    from modulus.core.resources.agent.loop import _CombinedEvent, _wait_to_retry

    own, caller = threading.Event(), threading.Event()
    combined = _CombinedEvent(own, caller)
    started = time.monotonic()
    assert _wait_to_retry(0.1, combined) is False                    # nobody stopped it: it waited, then retries
    assert time.monotonic() - started >= 0.09
    threading.Timer(0.05, caller.set).start()
    assert _wait_to_retry(5, combined) is True                        # the caller stopped: it ends early
