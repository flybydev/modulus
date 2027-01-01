# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for what this machine is and how busy it is (modulus/core/machine.py)."""

from modulus.core import machine


def test_this_machine_can_be_read():
    info = machine.collect_machine_info()
    assert info["host"] and info["cpus"] >= 1 and "ip" in info


def test_a_mac_on_its_adapter_that_isnt_charging_doesnt_say_it_charges(monkeypatch):
    monkeypatch.setattr(machine.sys, "platform", "darwin")
    monkeypatch.setattr(machine.subprocess, "check_output", lambda *a, **kw: (
        b"Now drawing from 'AC Power'\n"
        b" -InternalBattery-0 (id=123)\t80%; AC attached; not charging present: true\n"))
    assert machine._battery_stats() == {"pct": 80.0, "charging": False, "status": "ac"}
