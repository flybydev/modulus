# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The escape sequences the terminal chat sends to terminals that listen (Rex): OSC 7501 and OSC 7577."""
import base64
import io

from modulus.core.resources.runtime.terminal_protocols import (
    WINDOW_TITLE_CHARS,
    TerminalReports,
    restart_command,
    resume_sequence,
    status_sequence,
    title_sequence,
    window_title,
)


class Tty(io.StringIO):
    def isatty(self):
        return True


def test_status_reports_follow_the_spec():
    assert status_sequence("working", "coder is calling run_tests", "Coder") == (
        "\x1b]7501;state=working:app=modulus:title=Q29kZXI=:msg=Y29kZXIgaXMgY2FsbGluZyBydW5fdGVzdHM=\x1b\\")
    blocked = status_sequence("blocked", "Run this command? $ rm -rf build", kind="permission")
    assert blocked.startswith("\x1b]7501;state=blocked:kind=permission:app=modulus:msg=")
    # A kind only goes with blocked, and messages are one line without control characters
    assert "kind=" not in status_sequence("done", "x", kind="permission")
    msg = status_sequence("done", "line one\nline\ttwo").split("msg=")[1].removesuffix("\x1b\\")
    assert base64.b64decode(msg).decode() == "line one line two"


def test_resume_reports_are_signed_like_the_specs_examples():
    # The spec's clear example, with its dummy token
    assert resume_sequence("dummy-token-replace-me", pid=74877, now=1795543200) == (
        "\x1b]7577;pid=74877:time=1795543200:clear=1:"
        "mac=c30603369f98fef581a4098be889175b0c74f0641e49f8b25f4326cb38f97c93\x1b\\")
    report = resume_sequence("t", ["nvim", "-S", "/home/user/.local/state/nvim/sessions/8f2c1d.vim"],
                             pid=74877, now=1795543200)
    assert ("argv=bnZpbQ==,LVM=,L2hvbWUvdXNlci8ubG9jYWwvc3RhdGUvbnZpbS9zZXNzaW9ucy84ZjJjMWQudmlt:mac=") in report


def test_reports_go_only_to_a_terminal_and_repeats_are_dropped(monkeypatch):
    assert TerminalReports(io.StringIO()).on is False
    monkeypatch.setenv("OSC7577_TOKEN", "secret-token-1234567890")
    out = Tty()
    reports = TerminalReports(out, title="Coder")
    import os
    assert "OSC7577_TOKEN" not in os.environ     # programs the chat starts don't get it
    reports.status("working", "a")
    reports.status("working", "a")
    reports.status("working", "b")               # too soon after the last one, same state
    reports.status("blocked", "Approve?", kind="permission")
    assert out.getvalue().count("\x1b]7501;") == 2
    # A message held back goes out once the interval is over
    reports.status("blocked", "Approve this instead?", kind="permission")
    import time
    time.sleep(0.7)
    assert out.getvalue().count("\x1b]7501;") == 3
    reports.resume(restart_command("/proj", "coder"), "/repo")
    reports.clear_resume()
    assert out.getvalue().count("\x1b]7577;") == 2 and "secret-token" not in out.getvalue()

    monkeypatch.setenv("MODULUS_TERMINAL_STATUS", "0")
    assert TerminalReports(Tty()).on is False


def test_the_restart_command_runs_this_deployment_on_this_project():
    command = restart_command("/proj", "coder")
    assert command[-5:] == ["--project", "/proj", "run", "coder", "--no-open"]


def test_window_title_and_osc0_sequence():
    assert window_title("idle", "", "Coder") == "Coder"
    assert window_title("done", "All tests passed", "Coder") == "Coder"
    assert window_title("working", "coder is calling run_tests", "Coder") == "Coder: coder is calling run_tests"
    assert window_title("blocked", "Approve?", "Coder") == "Coder: Approve?"
    assert window_title("error", "Timed out", "Coder") == "Coder: Timed out"
    assert window_title("working", "Working") == "modulus: Working"

    # Control characters are stripped and long titles are truncated cleanly
    assert title_sequence("Coder:\x1b[31m line1\nline2\x07") == "\x1b]0;Coder: [31m line1 line2\x07"
    long_seq = title_sequence("a" * (WINDOW_TITLE_CHARS + 20))
    assert long_seq.startswith("\x1b]0;") and long_seq.endswith("...\x07")
    assert len(long_seq) - len("\x1b]0;\x07") == WINDOW_TITLE_CHARS
    assert title_sequence("") == "\x1b]0;\x07"


def test_reports_emit_osc0_window_titles_and_clear_on_exit():
    out = Tty()
    reports = TerminalReports(out, title="Coder")
    reports.status("idle")
    reports.status("working", "coder is calling run_tests")
    reports.status("done", "Fixed the bug")
    reports.clear_status()
    raw = out.getvalue()
    assert "\x1b]0;Coder\x07" in raw
    assert "\x1b]0;Coder: coder is calling run_tests\x07" in raw
    assert raw.endswith("\x1b]0;\x07")
