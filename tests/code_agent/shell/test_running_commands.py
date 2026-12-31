# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Running commands and Python: stopping, the background, long output, the sandbox, and what is refused for a better tool."""
import os
import re
import sys
import time
from pathlib import Path

import pytest
from code_tools import state
from code_tools.state import StillRunning, project_env

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.resources.human import asking
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.tool_parts import code, shell


def test_stopping_the_request_kills_a_running_command(repo):
    import threading
    import time

    from modulus.core.resources.agent import Agent, Stopped, _running

    agent = Agent("a", None)
    agent.cancel = threading.Event()
    token = _running.set(agent)           # as while one of its tool calls runs
    threading.Timer(0.3, agent.cancel.set).start()
    started = time.monotonic()
    try:
        with asking(lambda q, c: "yes"), pytest.raises(Stopped):
            code("run_command")(f"{sys.executable} -c 'import time; time.sleep(30)'", timeout=60)
    finally:
        _running.reset(token)
    assert time.monotonic() - started < 3


def test_a_background_command_keeps_running_until_stopped(repo):
    with asking(lambda question, choices: "yes"):
        started = code("run_command")(f"{sys.executable} -u -c \"import time\ntime.sleep(1)\nprint('ready')\n"
                                      f"while True:\n    time.sleep(0.1)\"", background=True)
    assert started.startswith("Started p1 in the background (running)") and "(no output yet)" in started
    seen = code("read_process")("p1", wait=10)
    assert "running" in seen and "ready" in seen
    assert "(no new output)" in code("read_process")("p1")
    stopped = code("stop_process")("p1")
    assert stopped.startswith("Stopped p1")
    with pytest.raises(ValueError, match="no background command 'p1'"):
        code("read_process")("p1")


@pytest.mark.skipif(sys.platform != "darwin" or not __import__("shutil").which("sandbox-exec"),
                    reason="sandbox-exec is macOS's")
def test_with_the_sandbox_on_commands_write_only_in_the_workspace(repo, tmp_path, monkeypatch):
    run = code("run_command")
    sandbox = lambda name, **kw: "on" if name == "SANDBOX" else None  # noqa: E731
    monkeypatch.setitem(run.__globals__, "_var", sandbox)
    monkeypatch.setattr(state, "_var", sandbox)
    outside = Path.home() / f".modulus-sandbox-test-{os.getpid()}"
    try:
        with asking(lambda question, choices: "yes"):
            assert run("touch inside.txt").startswith("exit code 0")
            blocked = run(f"touch {outside}")
        assert (repo / "inside.txt").exists()
        assert not blocked.startswith("exit code 0") and not outside.exists()
    finally:
        # A sandbox that didn't hold must not leave a file in the person's home
        outside.unlink(missing_ok=True)


def _agent_running(command, **settings):
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.tool import Function

    run = code("run_command")
    results = []

    def tool() -> str:
        results.append(run(command, timeout=20))
        return results[-1]
    tools = {"run": Function("run", tool), "read_process": Function("read_process", code("read_process"))}
    agent = Agent("a", ScriptedLLM(tool_call("run"), "ok"),
                  tools=tools, **settings)
    return agent, results


def test_a_silent_command_moves_to_the_background_instead_of_ending_the_request(repo, monkeypatch):
    monkeypatch.setattr(shell, "command_is_safe", lambda command, **_: True)
    agent, results = _agent_running("sleep 1.5; echo built", stall_timeout=0.4)
    assert agent.message("go") == "ok"
    pid = re.search(r"moved to the background as (p\d+)", results[0]).group(1)
    assert "built" in code("read_process")(pid, wait=5)
    code("stop_process")(pid)


def test_a_command_using_the_cpu_is_left_to_finish(repo, monkeypatch):
    monkeypatch.setattr(shell, "command_is_safe", lambda command, **_: True)
    busy = f"{sys.executable} -c 'import time; end = time.time() + 5\nwhile time.time() < end: pass'; echo built"
    agent, results = _agent_running(busy, stall_timeout=2.2)
    assert agent.message("go") == "ok"
    assert results[0].startswith("exit code 0") and "built" in results[0]


def test_without_read_process_a_silent_command_runs_to_its_own_timeout(repo, monkeypatch):
    monkeypatch.setattr(shell, "command_is_safe", lambda command, **_: True)
    agent, results = _agent_running("sleep 2; echo built", stall_timeout=0.3)
    del agent.tools["read_process"]
    assert agent.message("go") == "ok"
    assert "built" in results[0]


# Workarounds the agent reaches for instead of the tools made for them: detaching with nohup or &, and
# waiting with sleep. run_command refuses them and says which tool does the job.
@pytest.mark.parametrize("command, background, refused", [
    ("nohup python train.py > train.log 2>&1 &", False, "detach"),
    ("python train.py &", False, "detach"),
    ("(./server &)", False, "detach"),
    ("setsid ./server", False, "detach"),
    ("python a.py & python b.py & wait", False, None),
    ("make build && sleep 30 && cat out.txt", False, "sleep"),
    ("while ! curl -s localhost:8000; do sleep 60; done", False, "sleep"),
    ("sleep 1m; ls", False, "sleep"),
    ("sleep 2; echo hi", False, None),
    ("ssh h 'nohup ./train.sh > log 2>&1 &'", False, None),
    ("echo 'a & b; sleep 99'", False, None),
    ("pytest -q 2>&1 | tee out.txt", False, None),
    ("ls &> out.txt", False, None),
    ("sleep 30; ./check.sh", True, None),
    ("./server &", True, "detach"),
])
def test_workarounds_for_background_jobs_and_waiting_are_refused_with_the_right_tool(repo, command, background,
                                                                                      refused):
    reason = code("workaround_reason")(command, background)
    if refused is None:
        assert reason is None
        return
    assert refused in reason
    assert "background=true" in reason
    with asking(lambda q, c: pytest.fail("asked")), pytest.raises(ValueError, match="not run"):
        code("run_command")(command, background=background)


def test_long_output_is_saved_whole_to_a_file_the_agent_can_read_and_search(repo):
    printer = f"{sys.executable} -c \"[print(f'line {{n}}') for n in range(5000)]\""
    with asking(lambda q, c: "yes"):
        result = code("run_command")(printer)
    assert "characters cut" in result
    path = re.search(r"whole output \(5000 lines\) is in (\S+?):", result).group(1)
    assert Path(path).read_text().count("\n") == 5000
    assert "line 2500" in code("read_file")(path, offset=2500, limit=3)
    assert "line 4321" in code("search")("line 4321$", path=path)
    with pytest.raises(ValueError, match="outside the workspace"):
        code("write_file")(path, "x")


def test_short_output_is_not_saved(repo):
    assert "whole output" not in code("run_command")("git status")


def test_background_output_goes_to_a_log_and_processes_are_listed(repo):
    printer = (f"{sys.executable} -u -c \"import time\nfor n in range(3): print(f'step {{n}}', flush=True)\n"
               f"time.sleep(30)\"")
    with asking(lambda q, c: "yes"):
        started = code("run_command")(printer, background=True)
    pid = re.search(r"Started (p\d+)", started).group(1)
    log = re.search(r"logged to (\S+\.log)", started).group(1)
    # From its log: read_process only waits for output that run_command hasn't shown yet, and it may have shown it all
    deadline = time.monotonic() + 10
    while "step 2" not in Path(log).read_text():
        assert time.monotonic() < deadline, "the output never reached the log"
        time.sleep(0.02)
    listed = code("list_processes")()
    assert f"{pid} running" in listed and log in listed and "step 0" not in listed
    code("stop_process")(pid)
    assert "step 0\nstep 1\nstep 2" in Path(log).read_text()
    assert pid not in code("list_processes")()


def test_every_agent_that_runs_commands_can_read_and_stop_them(repo):
    import tomllib
    for file in sorted(Path(HOME_TEMPLATE, "agents").glob("code*.toml")):
        tools = tomllib.loads(file.read_text())["agent"].get("tools", [])
        if "run_command" not in tools:
            continue
        for needed in ("read_process", "stop_process", "list_processes"):
            assert needed in tools, f"{file.name} runs commands without {needed}"


@pytest.mark.parametrize("command, refused", [
    ("cat > pkg/new.py <<'EOF'\nx = 1\nEOF", True),
    ("cat <<EOF > pkg/new.py\nx = 1\nEOF", True),
    ("tee pkg/new.py > /dev/null <<'EOF'\nx = 1\nEOF", True),
    ("python3 - <<'EOF'\nfrom pathlib import Path\np = Path('pkg/calc.py')\np.write_text(p.read_text().replace('a', 'b'))\nEOF", True),
    ("python - <<'PY'\ns = open('pkg/calc.py').read()\nopen('pkg/calc.py', 'w').write(s)\nPY", True),
    ("cat > /tmp/notes.txt <<'EOF'\nx\nEOF", False),
    ("python3 - <<'EOF'\nimport json\nprint(json.dumps({'a': 1}))\nEOF", False),
    ("cat pkg/calc.py", False),
    ("git commit -F - <<'EOF'\nmessage\nEOF", False),
    ("ssh gpu \"cat > run.sh\" <<'EOF'\npython train.py\nEOF", False),
])
def test_writing_workspace_files_through_shell_scripts_is_refused_for_the_edit_tools(repo, command, refused):
    reason = code("workaround_reason")(command)
    assert bool(reason) is refused, reason
    if refused:
        assert "edit_file" in reason and "write_file" in reason


def test_starting_a_background_job_on_a_busy_machine_says_so(repo, monkeypatch):
    from modulus.terminal.dashboard import telemetry

    printer = f"{sys.executable} -c \"import time; time.sleep(5)\""
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    monkeypatch.setattr(os, "getloadavg", lambda: (1.0, 1.0, 1.0))
    monkeypatch.setattr(telemetry, "_memory_stats", lambda: (4_000_000_000, 16_000_000_000))
    with asking(lambda q, c: "yes"):
        calm = code("run_command")(printer, background=True)
        assert "busy" not in calm
        monkeypatch.setattr(os, "getloadavg", lambda: (7.5, 6.0, 5.0))
        monkeypatch.setattr(telemetry, "_memory_stats", lambda: (15_200_000_000, 16_000_000_000))
        busy = code("run_command")(printer, background=True)
    assert "this machine is busy" in busy and "load 7.5 on 4 cores" in busy and "0.8 GB of 16 GB memory free" in busy
    assert "2 of your background commands are running" in busy
    for pid in re.findall(r"Started (p\d+)", calm + busy):
        code("stop_process")(pid)


@pytest.mark.parametrize("command, network, asks", [
    ("mkdir build && touch build/x", "on", False),
    ("make -j8", "on", False),
    ("rm -rf build", "on", True),                       # destructive: still asks
    ("ssh gpu 'ls'", "on", True),                       # runs on another machine
    ("curl -X POST https://example.com/hook", "on", True),
    ("curl -s https://example.com/data.json", "off", False),   # no network in the sandbox: harmless
    ("git push origin main", "off", True),
])
def test_with_the_sandbox_on_only_commands_it_cant_contain_ask(repo, monkeypatch, command, network, asks):
    settings = {"SANDBOX": "on", "SANDBOX_NETWORK": network}
    monkeypatch.setattr(state, "_var", lambda name: settings.get(name))
    asked = []
    with asking(lambda q, c: asked.append(q) or "no"):
        shell._sandbox_or_approve(command)
    assert bool(asked) is asks


def test_the_sandbox_can_cut_the_network_but_keeps_localhost(repo, monkeypatch):
    monkeypatch.setattr(state.shutil, "which", lambda name: "/usr/bin/" + name)
    for platform, needle in (("darwin", "(deny network-outbound"), ("linux", "--unshare-net")):
        monkeypatch.setattr(state.sys, "platform", platform)
        cut = " ".join(state.sandboxed("ls", repo, sandbox=True, network=False))
        assert needle in cut
        assert needle not in " ".join(state.sandboxed("ls", repo, sandbox=True, network=True))
    monkeypatch.setattr(state.sys, "platform", "darwin")
    assert 'localhost' in " ".join(state.sandboxed("ls", repo, sandbox=True, network=False))


def test_commands_run_with_the_repositorys_own_virtualenv(repo):
    """`python` in a command is the project's (.venv), as if activated, not whatever the system has first."""
    import sys

    bin_dir = repo / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "python").symlink_to(sys.executable)
    assert str(bin_dir / "python") in code("run_command")("which python")
    assert project_env(repo)["VIRTUAL_ENV"] == str(repo / ".venv")
    assert project_env(repo / "pkg") == {}               # nothing to activate there


def test_run_python_uses_workspace_pythonpath_and_project_venv(repo, tmp_path, monkeypatch):
    from modulus.core.resources.agent import ORIGIN_WORKSPACE

    (repo / "mymod.py").write_text("VALUE = 42\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "srcmod.py").write_text("SRC_VALUE = 99\n", encoding="utf-8")
    monkeypatch.setattr(shell, "_sandbox_or_approve", lambda _cmd: None)
    monkeypatch.setattr(shell, "sandbox_on", lambda: False)

    out = code("run_python")("import mymod, srcmod; print(mymod.VALUE + srcmod.SRC_VALUE)")
    assert out.startswith("exit code 0\n")
    assert "141" in out

    with pytest.raises(ValueError, match="empty"):
        code("run_python")("   ")

    # Local .venv/bin/python is preferred when present
    venv_py = repo / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    venv_py.symlink_to(sys.executable)
    assert shell._project_python(repo) == str(venv_py)

    # In a worktree without .venv, ORIGIN_WORKSPACE's .venv/bin/python is used
    wt = tmp_path / "worktree"
    wt.mkdir()
    tok = ORIGIN_WORKSPACE.set(str(repo))
    try:
        assert shell._project_python(wt) == str(venv_py)
    finally:
        ORIGIN_WORKSPACE.reset(tok)


def test_run_python_guards_secrets_file_writes_and_still_running(repo, monkeypatch):
    monkeypatch.setattr(shell, "_sandbox_or_approve", lambda _cmd: None)
    monkeypatch.setattr(shell, "sandbox_on", lambda: False)

    # Secret file access triggers _secrets_allowed
    seen: list[str] = []
    monkeypatch.setattr(shell, "_secrets_allowed", lambda path: seen.append(path))
    monkeypatch.setattr(shell, "run_process", lambda *a, **kw: (0, "ok"))
    code("run_python")("print(open('.env').read())")
    assert seen == [".env"]

    # An attribute isn't a file
    seen.clear()
    code("run_python")("import re\nprint([grant.key for grant in []], re.escape('a').key if 0 else 1)")
    assert seen == []

    # Workspace file writes are refused
    with pytest.raises(ValueError, match="Write files in the workspace"):
        code("run_python")("from pathlib import Path; Path('x.txt').write_text('hi')")

    # StillRunning is caught and handed off to background tracking
    def _raise_still(*a, **kw):
        raise StillRunning(None, ["waiting\n"], None, 10.0, 5.0)  # type: ignore[arg-type]

    monkeypatch.setattr(shell, "run_process", _raise_still)
    monkeypatch.setattr(shell, "_keep_in_background", lambda _cmd, _e: "p99")
    handoff = code("run_python")("import time; time.sleep(10)")
    assert "moved to the background as p99" in handoff
    assert "waiting" in handoff
