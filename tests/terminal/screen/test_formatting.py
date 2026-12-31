# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for how the terminal writes times (modulus/terminal/screen/formatting.py)."""

from modulus.terminal.screen.formatting import duration


def test_times_read_as_minutes_and_seconds():
    assert [duration(s) for s in (0, 59, 65, 3725)] == ["0s", "59s", "1m 5s", "1h 2m"]
    # To the nearest second, and a clock that went back is no time at all
    assert [duration(s) for s in (59.4, 59.6, -3)] == ["59s", "1m 0s", "0s"]
