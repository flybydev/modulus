# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import asyncio
import inspect
import ipaddress
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from collections import Counter

import pytest
from hypothesis import settings

from tests.support.paths import FUNCTIONS, ROOT
from tests.support.suite_lock import pytest_sessionfinish, pytest_sessionstart  # noqa: F401  (hooks)
from tests.support.time_limit import pytest_configure, pytest_runtest_protocol, pytest_unconfigure  # noqa: F401  (hooks)
from tests.support.tool_parts import code

# Tests import the code agent's code_tools by that name, as its function files do. Last, as a function file is called
# code.py, like a module of Python's own
sys.path.append(str(FUNCTIONS))

# The modules of tests/support with fixtures that tests in several folders ask for. One that a single folder uses is in
# that folder's conftest.py
pytest_plugins = [f"tests.support.{module}" for module in (
    "approvals", "background", "briefs", "claude_code", "coding_flow", "language_server", "merge_queue", "sessions")]

# Without a time limit per example in every profile: a loaded machine goes past one, whatever the code does
settings.register_profile("default", deadline=None)
settings.register_profile("dev", max_examples=200, deadline=None)
settings.register_profile("ci", derandomize=True, deadline=None)
if _profile := os.environ.get("HYPOTHESIS_PROFILE"):
    settings.load_profile(_profile)

# For the pytest runs that tests start (inner_test_runs_start_fast)
INNER_ADDOPTS = "-p no:hypothesispytest -p no:anyio -p no:langsmith_plugin"


def _without_apples_git_stub() -> None:
    """
    On a Mac, /usr/bin/git is a stub that looks up the developer tools' git each time it's called, which costs more than
    most git commands do, and the suite makes tens of thousands of them. Git's own folder of programs has the real one
    (and nothing but git), so it goes first on PATH, for the processes tests start too.
    """
    if sys.platform != "darwin" or shutil.which("git") != "/usr/bin/git":
        return
    found = subprocess.run(["git", "--exec-path"], capture_output=True, text=True)
    folder = found.stdout.strip()
    if found.returncode == 0 and os.access(os.path.join(folder, "git"), os.X_OK):
        os.environ["PATH"] = os.pathsep.join([folder, os.environ["PATH"]])


_without_apples_git_stub()


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem):
    """A test written as `async def` runs in an event loop of its own. Without this hook, pytest fails it."""
    if not inspect.iscoroutinefunction(pyfuncitem.obj):
        return None
    asyncio.run(pyfuncitem.obj(**{name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames}))
    return True


@pytest.hookimpl(optionalhook=True)     # without pytest-xdist there is no such hook
def pytest_xdist_make_scheduler(config, log):
    """
    Workers that run out of tests take some from the others. By default each gets big blocks of neighbouring tests, and
    as the slow ones sit together (the coding flow's), one worker still ran them for minutes after the rest were done.
    """
    if config.getvalue("dist") == "load":       # what -n sets; another --dist was asked for
        from xdist.scheduler import WorkStealingScheduling

        return WorkStealingScheduling(config, log)
    return None


# The most cases one test function may have
CASE_LIMIT = 40
# The tests that had more when the limit came, with their number then. The list may only get shorter: once a test loops
# over its cases, its entry goes
CASES_OVER_LIMIT = {
    # Stays a table: each case runs its command, which changes a checkout of its own
    "tests/code_agent/shell/test_git_reach.py::test_what_counts_as_staying_really_leaves_the_rest_of_the_repository_alone": 82,
}


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector):
    """
    A test function with more than CASE_LIMIT cases is an error of its file. A file (or class) is always collected
    whole, and only then narrowed down to the case or -k that was asked for, so the count is the same in every run.
    """
    report = yield
    if not report.passed or not isinstance(collector, (pytest.Module, pytest.Class)):
        return report

    cases = Counter(f"{collector.nodeid}::{getattr(item, 'originalname', None) or item.name}"
                    for item in report.result if isinstance(item, pytest.Function))
    wrong = []
    for test, count in cases.items():
        if count > max(CASE_LIMIT, CASES_OVER_LIMIT.get(test, 0)):
            listed = f" and its entry in CASES_OVER_LIMIT says {CASES_OVER_LIMIT[test]}" if test in CASES_OVER_LIMIT else ""
            wrong.append(f"{test} has {count} cases: the limit is {CASE_LIMIT}{listed}. Make it one test that loops over "
                         "the cases and reports every one that's wrong, or keep only those that fail for different reasons.")
    for test in CASES_OVER_LIMIT:
        if test.rpartition("::")[0] == collector.nodeid and cases[test] <= CASE_LIMIT:
            now = f"has {cases[test]} cases now" if cases[test] else "is gone"
            wrong.append(f"{test} {now}: remove its entry from CASES_OVER_LIMIT in tests/conftest.py.")
    if wrong:
        report.outcome, report.longrepr, report.result = "failed", "\n".join(wrong), []
    return report


def _is_local_address(sock, address) -> bool:
    """Allow Unix domain sockets and loopback IPv4/IPv6 addresses (for local test servers)."""
    if sock.family == getattr(socket, "AF_UNIX", -1):
        return True
    if isinstance(address, tuple) and address:
        host = address[0]
        if host in ("localhost", ""):
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False
    return False


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Tests must not open outbound network connections; loopback and Unix sockets are allowed."""
    def guarded(connect):
        def local_only(self, address):
            if not _is_local_address(self, address):
                raise RuntimeError(
                    f"Tests must not make network connections (attempted {address!r}); "
                    "use a fake or a local loopback server."
                )
            return connect(self, address)
        return local_only

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, guarded(getattr(socket.socket, name)))


@pytest.fixture(autouse=True)
def runs_in_a_temporary_folder(tmp_path_factory, monkeypatch):
    """Run and session files go to a temporary folder, not the folder the tests run in."""
    from modulus.core import runs
    from modulus.core.sessions import store as session_store
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path_factory.mktemp("runs"))
    monkeypatch.setattr(session_store, "SESSIONS", tmp_path_factory.mktemp("sessions"))


@pytest.fixture(autouse=True)
def a_google_cloud_project(monkeypatch, tmp_path_factory):
    """The home template uses Vertex AI, which needs a project; tests don't depend on this machine's gcloud setup."""
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path_factory.mktemp("gcloud")))


@pytest.fixture(autouse=True)
def no_setup_probe(monkeypatch):
    """Setup doesn't look for a running Ollama in tests: a developer's own server would change what it finds."""
    monkeypatch.setenv("MODULUS_SETUP_PROBE", "off")


@pytest.fixture(autouse=True)
def no_session_settings(monkeypatch):
    """What a test changes or allows for the chat (/set, approvals) is forgotten after it, and updates aren't checked."""
    from modulus.core import settings
    from modulus.core.approvals import session_grants

    monkeypatch.setenv("MODULUS_UPDATE_CHECK", "off")
    settings.clear()
    session_grants.granted.clear()
    yield
    settings.clear()
    session_grants.granted.clear()


@pytest.fixture(autouse=True)
def no_claude_listening(monkeypatch):
    """Chats don't listen for Claude Code sessions in tests unless a test asks: each would open a socket."""
    monkeypatch.setenv("MODULUS_CLAUDE_LISTEN", "off")


@pytest.fixture(autouse=True)
def no_model_retry_waits(monkeypatch):
    """Model errors aren't retried in tests unless a test asks for it: a retry waits seconds, and most tests that
    raise a provider error check what happens next (the fallback, the question, the failure)."""
    from modulus.core.resources.agent import model_errors
    monkeypatch.setattr(model_errors, "MODEL_RETRY_DELAYS", ())


@pytest.fixture(autouse=True)
def clean_modulus_cwd(monkeypatch):
    """
    Tests must not inherit settings from a parent `modulus` process: the folder it started in, and the code
    agent's settings an eval or a session puts in the environment (CODE_APPROVALS=allow would let commands the
    tests expect to ask run without asking).
    """
    for name in ("MODULUS_CWD", "CODE_APPROVALS", "CODE_CHECK_COMMANDS", "CODE_TEST_COMMAND", "CODE_WORKSPACE",
                 "UNATTENDED_APPROVAL_POLICY"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def isolated_modulus_home(tmp_path_factory, monkeypatch):
    """Isolate MODULUS_HOME so tests never read or write the developer's real ~/.modulus."""
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path_factory.mktemp("modulus_home")))


@pytest.fixture(autouse=True)
def no_crash_logs_in_the_checkout(tmp_path_factory, monkeypatch):
    """
    A crash log that would go to the checkout's own .modulus, as the tests run there, goes to a folder of the test's own:
    other tests and runs would read it as theirs, and it pushes out the person's. Elsewhere, the real rule holds.
    It goes by the current folder, which the CLI changes for good: monkeypatch puts back the one from its first chdir.
    """
    monkeypatch.chdir(os.getcwd())
    from modulus.core import crash

    real, own = crash.crashes_dir, tmp_path_factory.mktemp("crashes")
    checkout = (ROOT / crash.CRASHES_SUBDIR).resolve()

    def crashes_dir(project_root=None):
        folder = real(project_root)
        return own if folder.resolve() == checkout else folder
    monkeypatch.setattr(crash, "crashes_dir", crashes_dir)


@pytest.fixture(autouse=True)
def temporary_files_go_with_the_test_run(tmp_path_factory, monkeypatch):
    """
    What Modulus puts in the temporary folder (the worktrees that stopped and queued requests keep) goes in pytest's own,
    also from the processes a test starts: pytest removes that after a few runs, and nothing else would.
    """
    folder = str(tmp_path_factory.getbasetemp())
    monkeypatch.setenv("TMPDIR", folder)
    monkeypatch.setattr(tempfile, "tempdir", folder)


@pytest.fixture(autouse=True)
def strict_invariants(monkeypatch):
    """Every test runs with runtime invariants in strict mode."""
    from modulus.core.invariants import reset_warnings

    monkeypatch.setenv("MODULUS_STRICT", "1")
    reset_warnings()


@pytest.fixture(autouse=True)
def inner_test_runs_start_fast(monkeypatch):
    """
    The code agent runs a whole suite with `-n auto`. For the sample repositories here, of a test or two, that started
    a worker per core, in every test running the coding flow, on cores this run's own workers are using. pytest-xdist
    reads the first setting instead of counting cores; with 0 the command stays the same and the tests run in its own
    process. A test of what parallel runs print sets another number. The second leaves out the plugins that happen to
    be installed and that no sample repository uses: importing them took longer than the rest of the run.
    """
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "0")
    monkeypatch.setenv("PYTEST_ADDOPTS", INNER_ADDOPTS)


@pytest.fixture(autouse=True)
def no_os_notifications(monkeypatch):
    """Tests must never invoke osascript or rex to send real desktop notifications."""
    from modulus.core.resources import notify

    def _noop_deliver(title, subtitle, text, urgency="normal", *, reports=None):
        if reports is not None:
            state = "blocked" if urgency == "high" else "done"
            kind = "question" if urgency == "high" else None
            try:
                reports.status(state, text, kind=kind, force=True)
            except Exception:
                pass
            return "osc"
        return "fake"

    monkeypatch.setattr(notify, "deliver_notification", _noop_deliver)


@pytest.fixture(autouse=True)
def no_sweeper_left_running():
    """A test stops the sweepers it starts: one left behind fires its schedules for as long as the worker lives."""
    before = set(threading.enumerate())
    yield
    left = [t for t in threading.enumerate() if t.name.startswith("modulus-sweep-") and t not in before]
    for thread in left:
        thread.join(timeout=5)   # one that was told to stop may still be finishing
    assert not [t.name for t in left if t.is_alive()], "the test left a deployment's sweeper running"


@pytest.fixture(autouse=True)
def no_tidying_left_running(monkeypatch, isolated_modulus_home):
    """A flow tidies up after earlier ones in the background: it ends with the test, while the test's settings hold."""
    yield
    from modulus.core.git.tidying import wait_for_tidying

    wait_for_tidying(timeout=30)


@pytest.fixture(autouse=True)
def no_session_watch_left_running(monkeypatch, isolated_modulus_home):
    """
    A watch on a session (watch_session) looks for the session's next conversation for up to 5 seconds after it closed,
    also when the watching chat has closed too. It ends with the test, while the test's home is still set: in the next
    one's it would remove the registry entries of sessions that have no socket, as tests write them.
    """
    before = set(threading.enumerate())
    yield
    left = [t for t in threading.enumerate() if t.name.startswith("watch-session-") and t not in before]
    for thread in left:
        thread.join(timeout=15)
    assert not [t.name for t in left if t.is_alive()], "the test left a watch on a session running"


@pytest.fixture(autouse=True)
def no_cheap_model(monkeypatch):
    """
    The code agent's own questions to the cheap model (whether to merge, whether to allow an action) find none unless a
    test scripts one. no_network doesn't stop a model that's reached through a program, such as Claude Code.
    """
    # By its path: code_tools can't be imported at the top of this file, which is what puts its folder on sys.path
    monkeypatch.setattr("code_tools.approvals.classifier.get_classifier_llm", lambda: None)


@pytest.fixture(autouse=True)
def no_panes_remembered(no_cheap_model):
    """What the terminal tools remember of the panes a test typed in or opened is forgotten after it."""
    from code_tools.coordination import rex

    remembered = (rex._typed, rex._agreed, rex._allowed_in, rex._worker_panes, rex._rex_labels)    # a test may put others in their place
    yield
    for panes in remembered:
        panes.clear()


@pytest.fixture(scope="session")
def _template_repo(tmp_path_factory):
    """Build the sample git repository once per session and copy it per test."""
    root = tmp_path_factory.mktemp("coder_repo_template") / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pkg/__init__.py").write_text("")
    (root / "pkg/calc.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "tests/test_calc.py").write_text("from pkg.calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    (root / "pyproject.toml").write_text('[tool.pytest.ini_options]\npythonpath = ["."]\n')
    for args in (
        ["init", "-q"],
        ["config", "user.name", "t"],
        ["config", "user.email", "t@t"],
        ["add", "-A"],
        ["commit", "-qm", "init"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True)
    return root


@pytest.fixture
def repo(tmp_path, monkeypatch, _template_repo):
    """A git repository with a bug its test catches, as the coder's workspace."""
    root = tmp_path / "repo"
    shutil.copytree(_template_repo, root)
    monkeypatch.setenv("CODE_WORKSPACE", str(root))
    # What the coder remembers for a session (approvals, reads, baselines) starts empty for each test
    code("stop_all")()
    # stop_all leaves the last process ID as it was, because a session never gives an ID twice
    monkeypatch.setattr("code_tools.shell.commands._process_seq", 0)
    for state in ("approved_keys", "files_read", "baselines", "suite_results", "static_results", "targeted_results",
                  "passed_related", "_todos", "edits_allowed", "plans", "_step_stopped"):
        code(state).clear()
    monkeypatch.setenv("CODE_TEST_COMMAND", f"{sys.executable} -m pytest -q -p no:cacheprovider")
    yield root
    code("stop_all")()
