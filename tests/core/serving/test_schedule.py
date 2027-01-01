# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Scheduled triggers (schedule.cron): when they're due, and the sweeper that starts their runs."""

import datetime
from pathlib import Path

import pytest

from modulus.core.project import load_project
from modulus.core.serving import schedule
from modulus.core.serving.live import LiveDeployment
from modulus.core.verify import verify_project
from tests.support.projects import write_files

UTC = datetime.UTC


def at(text: str) -> float:
    return datetime.datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()


def test_intervals_and_cron_fields_parse_like_cron():
    assert schedule.parse_every("30m") == 1800 and schedule.parse_every("1.5h") == 5400
    for bad in ("30", "10s", "soon"):
        with pytest.raises(ValueError):
            schedule.parse_every(bad)
    weekdays = schedule.Cron("0 9 * * mon-fri")
    assert weekdays.matches(datetime.datetime(2026, 12, 23, 9, 0))         # a Wednesday
    assert not weekdays.matches(datetime.datetime(2026, 12, 26, 9, 0))     # a Saturday
    assert not weekdays.matches(datetime.datetime(2026, 12, 23, 9, 1))
    quarter = schedule.Cron("*/15 8-17 * * *")
    assert quarter.minutes == {0, 15, 30, 45} and quarter.hours == set(range(8, 18))
    # Both day fields set: either one matching is enough, as in cron
    either = schedule.Cron("0 0 1 * 0")
    assert either.matches(datetime.datetime(2026, 12, 1, 0, 0)) and either.matches(datetime.datetime(2026, 12, 6))
    assert schedule.Cron("0 0 * * 7").matches(datetime.datetime(2026, 12, 27))   # 7 is Sunday too
    for bad in ("0 9 * *", "61 * * * *", "0 9-8 * * *", "0 9 * * */0"):
        with pytest.raises(ValueError):
            schedule.Cron(bad)
    for no_number in ("² * * * *", "*/² * * * *"):       # Python calls it a digit
        with pytest.raises(ValueError, match="the minute field has"):
            schedule.Cron(no_number)


def test_a_schedule_is_due_once_its_time_comes_and_skips_missed_times_unless_catching_up():
    hourly = {"every": "1h"}
    assert not schedule.due(hourly, at("2026-12-23T09:00"), at("2026-12-23T09:59"))
    assert schedule.due(hourly, at("2026-12-23T09:00"), at("2026-12-23T10:00"))
    nine = {"cron": "0 9 * * *", "timezone": "UTC"}
    assert schedule.due(nine, at("2026-12-23T08:59:30"), at("2026-12-23T09:00:10"))
    assert not schedule.due(nine, at("2026-12-23T09:00:10"), at("2026-12-23T09:00:40"))
    # Down from Monday to Wednesday at noon: Tuesday's 9:00 was missed
    assert not schedule.due(nine, at("2026-12-21T10:00"), at("2026-12-23T12:00"))
    assert schedule.due({**nine, "catch_up": True}, at("2026-12-21T10:00"), at("2026-12-23T12:00"))
    assert schedule.check({"every": "1h", "cron": "0 9 * * *"}) and schedule.check({})
    assert schedule.check({"cron": "0 9 * * *", "timezone": "Mars/Base"}) == [
        "timezone = 'Mars/Base' isn't a time zone name, like \"America/New_York\""]


AGENT = """[agent]
llm = "m"
prompt = "Report."

[provider.p]
type = "ollama"

[llm.m]
provider = "p"
model = "qwen3:8b"
"""


def project(root: Path, trigger: str) -> Path:
    write_files(root, {"modulus.toml": "", "agents/reporter.toml": AGENT,
                       "flows/nightly.toml": f'[node.tick]\ntype = "schedule.cron"\n{trigger}\nnext = ["report"]\n\n'
                                             f'[node.report]\nagent = "reporter"\n'})
    return root


def started_runs(live: LiveDeployment, monkeypatch) -> list[tuple[str, str | None]]:
    """Runs the deployment starts, recorded instead of run (they would call a model)."""
    runs: list[tuple[str, str | None]] = []

    class Context:
        def start_run(self, text, reply_to=None, session_id=None, max_cost=None):
            runs.append((text, session_id))
            return f"run{len(runs)}"

    monkeypatch.setattr(live.deployment, "_source_context", lambda node: Context())
    return runs


def test_a_flow_with_only_a_schedule_is_valid_and_needs_no_port(tmp_path):
    root = project(tmp_path, 'every = "1h"\nmessage = "Write the nightly report"')
    assert verify_project(load_project(root)) == []
    live = LiveDeployment("nightly", root)
    deployment = live.start()
    assert [n.name for n in deployment.scheduled_nodes()] == ["tick"]
    assert not deployment.serves_http and deployment.ports() == {}
    bad = project(tmp_path / "bad", 'cron = "0 25 * * *"\nmessage = "x"')
    assert any("hour field has '25'" in p for p in verify_project(load_project(bad)))


def test_the_sweeper_fires_a_due_schedule_once_even_from_two_processes(tmp_path, monkeypatch):
    root = project(tmp_path, 'every = "1h"\nmessage = "Write the nightly report"\nsession = "nightly"')
    first, second = LiveDeployment("nightly", root), LiveDeployment("nightly", root)
    first.start(), second.start()
    runs = started_runs(first, monkeypatch)
    runs_elsewhere = started_runs(second, monkeypatch)
    now = at("2026-12-23T09:00")
    # The first look only remembers the time
    assert first.deployment.sweeper.fire_schedules(now) == [] and second.deployment.sweeper.fire_schedules(now) == []
    assert first.deployment.sweeper.fire_schedules(now + 1800) == []
    # Due: whichever process looks first fires it, and the other sees it claimed (same state on disk)
    assert first.deployment.sweeper.fire_schedules(now + 3600) == ["run1"]
    assert second.deployment.sweeper.fire_schedules(now + 3601) == []
    assert runs == [("Write the nightly report", "nightly")] and runs_elsewhere == []
    # A restart (a new deployment over the same state) doesn't fire it again early
    third = LiveDeployment("nightly", root)
    third.start()
    started_runs(third, monkeypatch)
    assert third.deployment.sweeper.fire_schedules(now + 3700) == []


def test_at_start_fires_on_the_first_look(tmp_path, monkeypatch):
    live = LiveDeployment("nightly", project(tmp_path, 'every = "1d"\nmessage = "Go"\nat_start = true'))
    live.start()
    runs = started_runs(live, monkeypatch)
    assert live.deployment.sweeper.fire_schedules(at("2026-12-23T09:00")) == ["run1"] and runs == [("Go", None)]


def test_a_schedule_that_cant_be_read_doesnt_hold_up_the_others(tmp_path, monkeypatch, capsys):
    root = project(tmp_path, 'every = "1d"\nmessage = "First"\nnext = ["report"]\n\n'
                             '[node.tock]\ntype = "schedule.cron"\nevery = "1d"\nmessage = "Second"\nat_start = true')
    live = LiveDeployment("nightly", root)
    live.start()
    runs = started_runs(live, monkeypatch)
    live.deployment.state.put("schedules/nightly/tick.json", b"cut off")
    assert live.deployment.sweeper.fire_schedules(at("2026-12-23T09:00")) == ["run1"] and runs == [("Second", None)]
    assert "warning: schedule tick:" in capsys.readouterr().err


@pytest.mark.parametrize("change", ["reload", "apply_settings", "set_profile"])
def test_a_change_moves_the_sweeper_to_the_new_version(tmp_path, change):
    root = project(tmp_path, 'every = "1h"\nmessage = "Go"')
    (root / "modulus.toml").write_text('[profile.other]\nX = "1"\n')
    live = LiveDeployment("nightly", root)
    old = live.start()
    old.sweeper.start()
    try:
        if change == "reload":
            (root / "flows/nightly.toml").write_text((root / "flows/nightly.toml").read_text().replace("1h", "2h"))
        assert getattr(live, change)(*["other"] * (change == "set_profile"))["ok"]
        assert live.deployment is not old
        assert not old.sweeper.running and live.deployment.sweeper.running
    finally:
        old.sweeper.stop()
        live.deployment.sweeper.stop()


def test_modulus_run_stays_up_for_a_schedule_and_picks_up_edits(tmp_path, monkeypatch):
    from modulus.cli.serve import Runner

    root = project(tmp_path, 'every = "1h"\nmessage = "Go"')
    monkeypatch.chdir(root)
    runner = Runner(pull=False)
    assert runner.start("nightly")["ok"]
    live = runner.lives["nightly"]
    try:
        assert runner.scheduled() == ["nightly"]
        (root / "flows/nightly.toml").write_text((root / "flows/nightly.toml").read_text().replace("1h", "2h"))
        # wait() returns once there's nothing left to wait for: drop the schedule after one reload
        reloads = []
        real = live.reload

        def reload():
            reloads.append(real())
            runner.lives.clear()
            return reloads[-1]

        monkeypatch.setattr(live, "reload", reload)
        runner.wait(reload_every=0)
        assert reloads and reloads[0]["changed"] == ["flows/nightly.toml"]
    finally:
        runner.lives["nightly"] = live   # dropped above, and stop() stops only the sweepers of flows it still has
        runner.stop()
