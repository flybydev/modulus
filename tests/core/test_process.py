# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What is known of other processes (modulus/core/process.py)."""
import os

from modulus.core.process import is_pid_alive


def test_which_pids_are_alive(monkeypatch):
    def kill(pid, signal):
        assert signal == 0
        if pid in (2, 3, 4):
            raise {2: ProcessLookupError, 3: PermissionError, 4: OSError}[pid]
    monkeypatch.setattr(os, "kill", kill)
    # 3 is someone else's. No 0 or below: those are whole groups of processes for os.kill
    cases = {1: True, 2: False, 3: True, 4: False, 0: False, -1: False, None: False, "1": False}
    assert {pid: is_pid_alive(pid) for pid in cases} == cases
