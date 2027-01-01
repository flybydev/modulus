# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the coder is told of the errors an edit causes, in the edited file and in others, by a stand-in language server
or type checker (tests/support/language_server.py): a call with the wrong number of arguments, or a line that says BAD.
"""
import shutil
import sys
import time
from pathlib import Path

import pytest
from code_tools.editing import diagnostics as module
from code_tools.editing.diagnostics import _new_problems
from code_tools.editing.language_server import Problem
from hypothesis import given
from hypothesis import strategies as st

from tests.support.language_server import CHECKER, sent, write
from tests.support.tool_parts import code as tool

PYRIGHT = {"pyproject.toml": "[tool.pyright]\n"}
SHOP = {"shop/price.py": "def total(amount):\n    return amount\n", "shop/order.py": "old = 'BAD'\ntotal(1)\n"}
CAUSED = "caused these errors, by pyright-langserver (fix them now):"

# The type checkers' commands. mypy takes the old text of a file as another file; both are asked about files by name
COMMAND = '''#!{python}
import json, pathlib, sys
{checker}
here, root, texts, names = pathlib.Path({folder!r}), pathlib.Path.cwd(), {{}}, []
arguments = sys.argv[1:]
with open(here / "commands.jsonl", "a") as log:
    log.write(json.dumps(arguments) + "\\n")
while arguments:
    argument = arguments.pop(0)
    if argument == "--shadow-file":
        name, shadow = arguments.pop(0), arguments.pop(0)
        texts[name] = pathlib.Path(shadow).read_text()
    elif not argument.startswith("-"):
        names.append(argument)
if {refuses} and len(names) > 1:
    print("shop/order.py: error: Duplicate module named 'order'")
    sys.exit(2)
for name in names:
    for line, message in problems(root, name, texts):
        print({line})
sys.exit(1)
'''


def edit(path, old, new):
    return str(tool("edit_file")(path, old, new))


@pytest.fixture
def diagnostics(servers, monkeypatch):
    """The module, where an edit waits for as long as its check takes: how long that is depends on the machine."""
    monkeypatch.setattr(module, "WAIT", 60.0)
    module._jobs.clear()
    module._found.clear()
    monkeypatch.setattr(module, "_logged", set())
    yield module
    finish(module)
    module._jobs.clear()
    module._found.clear()


def finish(diagnostics):
    for job in list(diagnostics._jobs.values()):
        assert not job.running or job.idle.wait(30)


@pytest.fixture
def pyright(server, diagnostics, repo):
    """A repository that uses pyright, whose language server is installed next to it."""
    write(repo, {**PYRIGHT, **SHOP})
    command(server.folder, "pyright")

    def install(**plan):
        server(**plan)
    install.log = server.log
    install.folder = server.folder
    return install


def command(folder, name, refuses=False):
    line = {"pyright": 'f"  {root / name}:{line}:1 - error: {message} (rule)"', "mypy": 'f"{name}:{line}: error: {message}  [x]"'}
    (folder / name).write_text(COMMAND.format(python=sys.executable, checker=CHECKER, folder=str(folder), line=line[name],
                                              refuses=refuses))
    (folder / name).chmod(0o755)


def test_a_changed_signature_names_the_caller_it_breaks_in_another_file(pyright):
    pyright()
    out = edit("shop/price.py", "total(amount)", "total(amount, tax)")
    assert out.endswith(f"\n\nYour edit of shop/price.py {CAUSED}\nshop/order.py (not edited)\n"
                        "  line 2: total takes 2 argument(s)")
    assert "that is bad" not in out and "only a warning" not in out     # the caller's old error
    # Told once, and the next edit doesn't cause it again
    assert "caused" not in str(tool("read_file")("shop/order.py"))
    assert "caused" not in edit("shop/price.py", "return amount", "return amount + tax")
    assert "caused" not in edit("shop/order.py", "total(1)", "total(1, 2)")


REAL_PYRIGHT = Path(sys.executable).with_name("pyright")
NODE = shutil.which("node")


@pytest.mark.skipif(not (REAL_PYRIGHT.exists() and NODE), reason="needs pyright and node")
@pytest.mark.parametrize("settings", ["", 'include = ["lspdemo"]\n', 'include = ["modulus", "tests"]\n'])
def test_the_real_pyright_names_the_broken_caller_in_another_file(servers, diagnostics, repo, tmp_path, settings):
    for program in (REAL_PYRIGHT, REAL_PYRIGHT.with_name("pyright-langserver"), Path(NODE or "")):
        (tmp_path / "bin" / program.name).symlink_to(program)
    write(repo, {"pyproject.toml": f"[tool.pyright]\n{settings}", "modulus/__init__.py": "", "lspdemo/__init__.py": "",
                 "lspdemo/lib.py": 'def greet(name: str) -> str:\n    return "hi " + name\n',
                 "lspdemo/app.py": 'from lspdemo.lib import greet\nprint(greet("bob"))\n'})
    out = edit("lspdemo/lib.py", "(name: str)", "(name: str, punctuation: str)")
    assert "lspdemo/app.py (not edited)\n  line 2: Argument missing for parameter \"punctuation\"" in out


def test_every_document_opened_is_closed_again_so_the_server_reads_the_disk(pyright):
    pyright()
    edit("shop/price.py", "total(amount)", "total(amount, tax)")
    deadline = time.monotonic() + 20       # nothing answers the last message
    while len(sent(pyright.log(), "textDocument/didClose")) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    messages = pyright.log()
    opened = [d["textDocument"]["uri"] for d in sent(messages, "textDocument/didOpen")]
    assert len(opened) == 2
    assert sorted(opened) == sorted(d["textDocument"]["uri"] for d in sent(messages, "textDocument/didClose"))
    assert sent(messages, "textDocument/didOpen")[0]["textDocument"]["languageId"] == "python"


def test_a_new_error_on_a_line_the_edit_left_alone_is_told_and_an_old_one_that_moved_is_not(pyright, repo):
    write(repo, {"shop/price.py": "def total(amount):\n    return amount\n\n\ntotal(1)\nx = 'BAD'\n"})
    pyright()
    out = edit("shop/price.py", "def total(amount):", "# more\n# lines\ndef total(amount, tax):")
    assert "shop/price.py\n  line 7: total takes 2 argument(s)" in out and "that is bad" not in out


LANGUAGES = {
    "typescript-language-server": ("ts", "export function total(a) {", "export function total(a, b) {", "tsconfig.json",
                                   "typescript", {}),
    "gopls": ("go", "func total(a) {", "func total(a, b) {", "go.mod", "go",
              {"section": "gopls", "settings": {"pullDiagnostics": True}}),
    "rust-analyzer": ("rs", "fn total(a) {", "fn total(a, b) {", "Cargo.toml", "rust",
                      {"section": "rust-analyzer", "settings": {
                          "cargo": {"buildScripts": {"enable": False}}, "procMacro": {"enable": False},
                          "checkOnSave": False, "cachePriming": {"enable": False}}}),
    "clangd": ("cpp", "int total(a) {", "int total(a, b) {", "compile_flags.txt", "cpp", {"push": True}),
}


@pytest.mark.parametrize("name", LANGUAGES)
def test_other_languages_name_the_broken_caller_and_need_a_project(server, diagnostics, repo, name):
    suffix, before, after, project, language, plan = LANGUAGES[name]
    write(repo, {f"web/price.{suffix}": f"{before}\n}}\n", f"web/order.{suffix}": "BAD\ntotal(1)\n"})
    server(name, **plan)
    assert "caused" not in edit(f"web/price.{suffix}", before, after)
    assert not server.log()     # how to read the file isn't known, so its errors would be guesses
    edit(f"web/price.{suffix}", after, before)
    write(repo, {f"web/{project}": ""})
    out = edit(f"web/price.{suffix}", before, after)
    assert f"by {name} (fix them now):\nweb/order.{suffix} (not edited)\n  line 2: total takes 2" in out
    assert "that is bad" not in out
    assert {d["textDocument"]["languageId"] for d in sent(server.log(), "textDocument/didOpen")} == {language}
    [started] = sent(server.log(), "initialize")
    if name == "typescript-language-server":
        assert started["initializationOptions"]["disableAutomaticTypingAcquisition"] is True
    # The settings that keep it from running the project's code are given both ways a server may read them
    assert plan.get("settings") in (None, started["initializationOptions"])


def test_a_header_and_the_files_including_it_share_a_server(server, diagnostics, repo):
    write(repo, {"price.h": "#pragma once\nint total(int a);\n", "a.c": "int one() {}\n", "compile_flags.txt": ""})
    server("clangd", push=True)
    edit("price.h", "int a", "int b")
    edit("a.c", "one", "two")
    assert len(sent(server.log(), "initialize")) == 1


def test_a_file_no_tsconfig_includes_is_not_judged(server, diagnostics, repo):
    write(repo, {"tsconfig.json": "{}", "a.ts": "let x = 1\n", "b.ts": "let y = 1\n"})
    server("typescript-language-server", not_included=["b.ts"])
    assert "that is bad" in edit("a.ts", "1", "BAD")
    assert "that is bad" not in edit("b.ts", "1", "BAD")


@pytest.mark.parametrize("plan", [{"push": True, "stale": True}, {"push": True, "unversioned": True}])
def test_pushed_errors_about_an_older_text_are_not_used(pyright, servers, monkeypatch, plan):
    monkeypatch.setattr(servers, "QUIET", 0.3)
    pyright(**plan)
    out = edit("shop/price.py", "total(amount)", "total(amount, tax)")
    assert "shop/order.py (not edited)\n  line 2: total takes 2" in out and "that is bad" not in out
    assert "caused" not in edit("shop/order.py", "total(1)", "total(1, 2)")


def test_an_error_a_server_only_finds_while_it_loads_the_project_is_not_told(pyright):
    pyright(wrong_first=1)
    assert "isn't loaded" not in edit("shop/price.py", "return amount", "return amount + 1")


def test_a_new_files_errors_are_all_new(pyright):
    pyright()
    out = str(tool("write_file")("shop/more.py", "x = 'BAD'\ntotal()\n"))
    assert "shop/more.py\n  line 1: that is bad\n  line 2: total takes 1" in out


def test_files_with_one_base_name_are_not_mixed_up(diagnostics, server, repo):
    write(repo, {**PYRIGHT, "a/__init__.py": "x = 1\n", "b/__init__.py": "x = 'BAD'\n"})
    command(server.folder, "pyright")       # no server: the command prints errors of both, matched by path
    (server.folder / "pyright").write_text((server.folder / "pyright").read_text().replace(
        "for name in names:", 'for name in ["a/__init__.py", "b/__init__.py"]:'))
    assert "Type errors" not in edit("a/__init__.py", "x = 1", "x = 2")
    out = edit("b/__init__.py", "x = 'BAD'", "x = 'BAD!'")
    assert "pyright on b/__init__.py, after your edit:\n  line 1: that is bad" in out


def test_two_workspaces_at_once_each_get_their_own_errors(pyright, diagnostics, repo, tmp_path, monkeypatch):
    pyright()
    second = tmp_path / "second"
    shutil.copytree(repo, second)
    monkeypatch.setattr(diagnostics, "WAIT", 0)
    edit("shop/price.py", "total(amount)", "total(amount, tax)")
    monkeypatch.setenv("CODE_WORKSPACE", str(second))
    edit("shop/price.py", "return amount", "return 'BAD'")
    finish(diagnostics)
    theirs = str(tool("list_files")("*.py"))
    assert "that is bad" in theirs and "total takes" not in theirs
    monkeypatch.setenv("CODE_WORKSPACE", str(repo))
    ours = str(tool("list_files")("*.py"))
    assert "total takes" in ours and "that is bad" not in ours


def test_only_the_agent_that_edited_is_told(pyright, diagnostics, monkeypatch):
    from modulus.core.resources.agent.request import RUNNING_AGENT

    class Agent:
        cancel = None

        def report(self, *args, **kwargs):
            pass
    editor, reader = Agent(), Agent()
    pyright()
    monkeypatch.setattr(diagnostics, "WAIT", 0)
    token = RUNNING_AGENT.set(editor)
    try:
        edit("shop/price.py", "total(amount)", "total(amount, tax)")
        finish(diagnostics)
        RUNNING_AGENT.set(reader)
        assert "caused" not in str(tool("list_files")("*.py"))
        RUNNING_AGENT.set(editor)
        assert "caused" in str(tool("list_files")("*.py"))
    finally:
        RUNNING_AGENT.reset(token)


@pytest.mark.parametrize("name, arguments", [
    ("search", ["amount"]), ("list_files", []), ("outline", ["shop/price.py"]), ("read_file", ["shop/price.py"]),
    ("run_command", ["git status"]), ("definition", ["total"]), ("references", ["total"]),
    ("todo_write", [["[ ] Fix it"]])])
def test_errors_found_after_the_edits_result_come_with_the_next_one(pyright, diagnostics, monkeypatch, name, arguments):
    pyright(found=[["shop/order.py", 2]])
    monkeypatch.setattr(diagnostics, "WAIT", 0.05)
    (pyright.folder / "wait").touch()       # the server doesn't answer while this file is there
    began = time.monotonic()
    assert "caused" not in edit("shop/price.py", "total(amount)", "total(amount, tax)")
    assert time.monotonic() - began < 5
    (pyright.folder / "wait").unlink()
    finish(diagnostics)
    assert "shop/order.py (not edited)\n  line 2: total takes 2" in str(tool(name)(*arguments))
    assert "caused" not in str(tool(name)(*arguments))


@pytest.mark.parametrize("failure", [(1, "Command '['git']' timed out after 20 seconds"), (128, "fatal: broken\n")])
def test_files_that_mention_a_name_are_found_when_git_grep_fails(diagnostics, repo, monkeypatch, failure):
    (repo / "uses.py").write_text("from calc import wanted\n")
    language = diagnostics.language_server.PYTHON
    assert diagnostics._others(repo, language, {"calc.py"}, {"wanted"}) == ["uses.py"]
    monkeypatch.setattr(diagnostics, "run_program", lambda *args: failure)
    assert diagnostics._others(repo, language, {"calc.py"}, {"wanted"}) == ["uses.py"]


def test_the_tools_that_carry_errors_look_the_same_to_a_model():
    from modulus.core.resources.tool import function_spec

    spec = function_spec(tool("search"))
    assert spec.name == "search" and spec.parameters["required"] == ["pattern"]
    assert spec.parameters["properties"]["context"]["type"] == "integer" and tool("search")._tool_read_only


def test_an_edit_does_not_wait_when_the_last_check_took_longer(pyright, diagnostics, monkeypatch):
    pyright()
    edit("shop/price.py", "return amount", "return amount + 1")
    [job] = diagnostics._jobs.values()
    monkeypatch.setattr(diagnostics, "WAIT", 20)
    job.took = 21.0
    (pyright.folder / "wait").touch()
    began = time.monotonic()
    edit("shop/price.py", "return amount + 1", "return amount")
    assert time.monotonic() - began < 15
    (pyright.folder / "wait").unlink()


def test_a_caller_fixed_while_the_check_runs_is_not_reported(pyright, diagnostics, monkeypatch):
    pyright()
    monkeypatch.setattr(diagnostics, "WAIT", 0)
    (pyright.folder / "wait").touch()
    edit("shop/price.py", "total(amount)", "total(amount, tax)")
    edit("shop/order.py", "total(1)", "total(1, 2)")
    (pyright.folder / "wait").unlink()
    finish(diagnostics)
    assert "caused" not in str(tool("list_files")("*.py"))


def test_errors_not_told_yet_are_checked_again_when_the_file_has_changed(pyright, diagnostics, repo, monkeypatch):
    pyright()
    monkeypatch.setattr(diagnostics, "WAIT", 0)
    edit("shop/price.py", "total(amount)", "total(amount, tax)")
    finish(diagnostics)
    write(repo, {"shop/order.py": "old = 'BAD'\n\n\ntotal(1)\n"})     # not by an edit tool
    assert "caused" not in str(tool("list_files")("*.py"))
    finish(diagnostics)
    assert "line 4: total takes 2" in str(tool("list_files")("*.py"))


def test_a_file_that_did_not_parse_in_between_is_compared_with_its_text_before_that(pyright):
    pyright()
    assert "syntax error" in edit("shop/price.py", "total(amount):", "total(amount, tax:")
    out = edit("shop/price.py", "total(amount, tax:", "total(amount, tax):")
    assert "shop/order.py (not edited)\n  line 2: total takes 2" in out


def test_other_files_the_projects_settings_leave_out_are_not_judged(pyright, repo):
    write(repo, {"pyproject.toml": '[tool.pyright]\ninclude = ["shop"]\n', "tests/test_price.py": "total(1)\n"})
    pyright()
    out = edit("shop/price.py", "total(amount)", "total(amount, tax)")
    assert "shop/order.py" in out and "test_price" not in out


@pytest.mark.parametrize("checker, settings", [
    ("pyright", '[tool.pyright]\ninclude = ["shop"]\n'), ("mypy", '[tool.mypy]\nexclude = ["^(demo|tools)/"]\n')])
def test_files_the_settings_leave_out_are_judged_for_an_edit_of_one_of_them(server, diagnostics, repo, checker, settings):
    write(repo, {**SHOP, "pyproject.toml": settings, "demo/lib.py": "def greet(name):\n    return name\n",
                 "demo/app.py": "old = 'BAD'\ngreet(1)\ntotal(1)\n", "shop/hello.py": "greet(1)\n"})
    server()
    command(server.folder, checker)
    out = edit("demo/lib.py", "greet(name)", "greet(name, mark)")
    assert "demo/app.py (not edited)\n  line 2: greet takes 2" in out and "shop/hello.py (not edited)" in out
    assert "that is bad" not in out
    # Its use of what the settings do cover stays unjudged
    assert "demo" not in edit("shop/price.py", "total(amount)", "total(amount, tax)")


def test_edits_checked_together_judge_only_the_left_out_files_that_use_a_left_out_one(pyright, diagnostics, repo,
                                                                                    monkeypatch):
    write(repo, {"pyproject.toml": '[tool.pyright]\ninclude = ["shop"]\n', "demo/lib.py": "def greet(name):\n    pass\n",
                 "demo/app.py": "greet(1)\n", "demo/uses.py": "total(1)\n"})
    pyright()
    monkeypatch.setattr(diagnostics, "WAIT", 0)
    (pyright.folder / "wait").touch()
    edit("shop/price.py", "total(amount)", "total(amount, tax)")
    edit("demo/lib.py", "greet(name)", "greet(name, mark)")
    (pyright.folder / "wait").unlink()
    finish(diagnostics)
    out = str(tool("list_files")("*.toml"))
    assert "demo/app.py (not edited)" in out and "shop/order.py (not edited)" in out and "demo/uses.py" not in out


def test_a_check_that_fails_is_logged_once_and_the_next_edit_is_checked(pyright, diagnostics, monkeypatch):
    pyright()
    check = diagnostics._check

    def fail(*args):
        raise RuntimeError("no such thing")
    monkeypatch.setattr(diagnostics, "_check", fail)
    for number in range(2):
        out = edit("shop/price.py", f"return amount{' #' * number}", f"return amount{' #' * (number + 1)}")
        assert "Edited shop/price.py" in out and "no such thing" not in out
    log = diagnostics.failures_file().read_text()
    assert log.count("RuntimeError: no such thing") == 1 and "in _work" in log and "/repo " in log
    monkeypatch.setattr(diagnostics, "_check", check)
    assert "caused" in edit("shop/price.py", "total(amount)", "total(amount, tax)")


def test_a_server_or_checker_that_fails_is_logged(pyright, diagnostics):
    pyright(dies=True)
    (pyright.folder / "pyright").write_text(
        f"#!{sys.executable}\nimport sys\nprint('bad settings', file=sys.stderr)\nsys.exit(3)\n")
    edit("shop/price.py", "return amount", "return amount + 1")
    log = diagnostics.failures_file().read_text()
    assert "exited (the pyright command checks the edited files only)" in log and "pyright: exit code 3: bad settings" in log


def test_long_lists_are_cut_with_a_count_and_the_closest_files_come_first(pyright, repo):
    write(repo, {f"many/m{i}.py": "total(1)\n" * 10 for i in range(7)})
    pyright()
    out = edit("shop/price.py", "def total(amount):", "x = 'BAD'\ndef total(amount, tax):")
    told = out.split(CAUSED)[1]
    # The edited file, the one next to it, and three of the others with 8 of their 10 errors
    assert [line for line in told.splitlines() if line.startswith(("shop", "many"))] == [
        "shop/price.py", *(f"{name} (not edited)" for name in ("shop/order.py", "many/m0.py", "many/m1.py", "many/m2.py"))]
    assert told.count("  and 2 more") == 3 and "and 40 more in 4 other file(s)" in told


@pytest.mark.parametrize("plan", [{"hang": True}, {"dies": True}, {"broken": True}])
def test_a_server_that_hangs_or_dies_is_given_up_on_and_the_command_is_used(pyright, diagnostics, monkeypatch, plan):
    monkeypatch.setattr(diagnostics, "SERVER_TIMEOUT", 1.0)
    pyright(**plan)
    for number in range(3):
        out = edit("shop/price.py", f"return amount{' #' * number}", f"return amount{' #' * (number + 1)}")
        assert "caused" not in out and "Edited shop/price.py" in out
    out = edit("shop/price.py", "return amount", "return 'BAD'")
    # Without the text before it can't say which are new
    assert "Type errors on lines you changed (fix them now):\npyright on shop/price.py, after your edit:\n  line 2: " in out
    assert len(sent(pyright.log(), "initialize")) == 1
    assert len(sent(pyright.log(), "textDocument/diagnostic")) <= 2


@pytest.mark.parametrize("name, plan", [("pyright-langserver", {}), ("clangd", {"push": True})])
def test_a_caller_the_server_hangs_on_does_not_lose_the_other_errors(pyright, server, diagnostics, repo, monkeypatch,
                                                                    name, plan):
    monkeypatch.setattr(diagnostics, "OTHERS_TIME", 0.5)
    slow = "slow.py"
    if name == "clangd":
        slow = "slow.c"
        write(repo, {"compile_flags.txt": "", "price.c": "int total(a) {}\n"})
    write(repo, {slow: "total(1)\n"})
    server(name, hang_on=slow, **plan)
    for number in range(3):       # and it isn't given up on for that
        old, new = (("int total(a) {}", f"int total(a) {{}}\nint x{number} = BAD;") if name == "clangd" else
                    ("def total(amount):", f"x{number} = 'BAD'\ndef total(amount):"))
        out = edit("price.c" if name == "clangd" else "shop/price.py", old, new)
        assert f"by {name}" in out and "that is bad" in out and "1 more file(s) that mention what changed" in out


def test_a_check_makes_way_for_references(pyright, diagnostics, servers, monkeypatch):
    pyright(found=[["shop/order.py", 2]], hang_on="shop/order.py")
    monkeypatch.setattr(diagnostics, "WAIT", 0)
    monkeypatch.setattr(diagnostics, "OTHERS_TIME", 1.0)
    edit("shop/price.py", "return amount", "return amount + 1")
    assert "by pyright-langserver" in str(tool("references")("total"))


def test_checks_that_are_too_slow_do_not_take_the_server_from_references(pyright, diagnostics, monkeypatch):
    monkeypatch.setattr(diagnostics, "SERVER_TIMEOUT", 1.0)
    pyright(found=[["shop/order.py", 2]], hang_on="shop/price.py")
    for number in range(3):
        edit("shop/price.py", "return amount", "return amount ")
    assert len(sent(pyright.log(), "textDocument/diagnostic")) == 2
    assert "by pyright-langserver" in str(tool("references")("total"))


def test_a_file_left_broken_waits_while_another_ones_edit_is_checked(pyright):
    pyright()
    edit("shop/price.py", "total(amount):", "total(amount, tax:")
    out = edit("shop/order.py", "old = 'BAD'", "old = 'BAD'\nnew = 'BAD'")
    assert "  line 2: that is bad" in out and "price.py" not in out
    out = edit("shop/price.py", "total(amount, tax:", "total(amount, tax):")
    assert "shop/order.py (not edited)\n  line 3: total takes 2" in out


def test_a_message_that_names_another_line_is_still_the_old_one(diagnostics):
    had, has = Problem(2, 'Name "f" already defined on line 1'), Problem(3, 'Name "f" already defined on line 2')
    assert diagnostics._new_problems([had], [has], "f\nf", "x\nf\nf") == []


def test_the_server_is_only_used_with_the_python_the_command_is_given(diagnostics, server, repo, monkeypatch):
    server()
    write(repo, {".venv/bin/python": ""})
    for name in ("pyright", "pyright-langserver"):
        write(repo, {f".venv/bin/{name}": ""})
        (repo / ".venv/bin" / name).chmod(0o755)
    pyright, python = str(repo.resolve() / ".venv/bin/pyright"), str(repo.resolve() / ".venv/bin/python")
    root = repo.resolve()
    assert diagnostics._servers_pyright([pyright, "--pythonpath", python], root)
    assert diagnostics._servers_pyright([pyright], root)
    assert not diagnostics._servers_pyright([pyright, "--pythonpath", "/other/bin/python"], root)


def test_a_server_from_another_pyright_than_the_repositorys_is_not_used(pyright, repo):
    pyright()
    write(repo, {".venv/bin/python": ""})
    command(repo / ".venv/bin", "pyright")
    edit("shop/price.py", "total(amount)", "total(amount, tax)")
    assert not pyright.log() and (repo / ".venv/bin/pyright").exists()


def test_a_mypy_repository_gets_mypys_errors_only(server, diagnostics, repo):
    write(repo, {"pyproject.toml": '[tool.mypy]\nexclude = ["^skipped/"]\n', "skipped/a.py": "total(1)\n", **SHOP})
    server()        # pyright's server is installed too, and has other opinions
    command(server.folder, "mypy")
    out = edit("shop/price.py", "total(amount)", "total(amount, tax)")
    assert "caused these errors, by mypy (fix them now):\nshop/order.py (not edited)\n  line 2: total takes 2" in out
    assert "that is bad" not in out and "skipped" not in out and not server.log()


def test_files_mypy_refuses_together_leave_the_edited_one(server, diagnostics, repo):
    write(repo, {"pyproject.toml": "[tool.mypy]\n", **SHOP})
    command(server.folder, "mypy", refuses=True)
    out = edit("shop/price.py", "def total(amount):", "x = 'BAD'\ndef total(amount, tax):")
    assert "by mypy (fix them now):\nshop/price.py\n  line 1: that is bad" in out


@pytest.mark.parametrize("configured, options", [
    ("pyright --project strict.json src", ["--project", "strict.json"]),
    ("mypy --strict --config-file ci.ini -p shop src", ["--strict", "--config-file", "ci.ini"])])
def test_options_of_the_configured_checker_are_kept_and_its_files_are_not(server, diagnostics, repo, monkeypatch,
                                                                          configured, options):
    write(repo, SHOP)
    server()
    command(server.folder, configured.split()[0])
    monkeypatch.setenv("CODE_CHECK_COMMANDS", configured)
    [_, *kept] = diagnostics._type_checker()
    assert kept == options
    edit("shop/price.py", "return amount", "return amount + 1")
    assert not server.log()     # the server takes no such options


def test_a_repository_without_a_checker_or_a_server_gets_nothing(server, diagnostics, repo):
    write(repo, {**SHOP, "go.mod": "", "a.go": "func total(a) {\n}\n"})
    server()
    assert "caused" not in edit("shop/price.py", "total(amount)", "total(amount, tax)")
    assert "caused" not in edit("a.go", "total(a)", "total(a, b)")
    assert not server.log() and not diagnostics._jobs


def test_edit_diagnostics_off_starts_nothing(pyright, diagnostics, monkeypatch):
    pyright()
    monkeypatch.setattr(diagnostics, "project_var", lambda name: "off" if name == "EDIT_DIAGNOSTICS" else None)
    assert "caused" not in edit("shop/price.py", "total(amount)", "total(amount, tax)")
    assert not pyright.log() and not diagnostics._jobs


def test_an_unused_server_is_stopped_and_started_again_when_needed(pyright, servers, monkeypatch):
    monkeypatch.setattr(servers, "IDLE_LIMIT", 0.2)
    pyright()
    edit("shop/price.py", "return amount", "return amount + 1")
    started = [s for s in servers._servers.values() if not isinstance(s, str)]
    deadline = time.monotonic() + 20
    while servers._servers and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not servers._servers and all(s.process.poll() is not None or s.closed for s in started)
    monkeypatch.setattr(servers, "IDLE_LIMIT", 300)
    assert "line 2: total takes 2" in edit("shop/price.py", "total(amount)", "total(amount, tax)")
    assert len(sent(pyright.log(), "initialize")) == 2


def test_past_the_limit_the_server_unused_for_longest_is_stopped_not_one_at_work(pyright, servers, repo, tmp_path,
                                                                                 monkeypatch):
    monkeypatch.setattr(servers, "MAX_SERVERS", 2)
    pyright()
    edit("shop/price.py", "return amount", "return amount + 1")
    [first] = servers._servers.values()
    with first._lock:       # answering a question
        for name in ("second", "third"):
            shutil.copytree(repo, tmp_path / name)
            monkeypatch.setenv("CODE_WORKSPACE", str(tmp_path / name))
            edit("shop/price.py", "return amount", "return amount + 1")
        assert [root.name for root, _ in servers._servers] == ["repo", "third"] and not first.closed


@given(st.lists(st.sampled_from(["a", "b", "BAD", ""]), max_size=8), st.lists(st.tuples(st.integers(0, 8), st.sampled_from(
    ["c", ""])), max_size=4))
def test_lines_added_anywhere_make_no_old_error_new(lines, added):
    after = list(lines)
    for at, line in added:
        after.insert(min(at, len(after)), line)

    def bad(text):
        return [Problem(n, "that is bad") for n, line in enumerate(text, 1) if line == "BAD"]
    assert _new_problems(bad(lines), bad(after), "\n".join(lines), "\n".join(after)) == []
    more = [*after, "BAD"]
    assert _new_problems(bad(lines), bad(more), "\n".join(lines), "\n".join(more)) != []


def test_an_edit_that_breaks_the_file_says_so_in_its_result(repo):
    """Syntax errors (and ruff's findings, where the repository uses ruff) come back with the edit itself."""
    out = str(tool("edit_file")("pkg/calc.py", "return a - b", "return (a - b"))
    assert "This edit introduced problems in pkg/calc.py" in out and "syntax error" in out
    tool("edit_file")("pkg/calc.py", "return (a - b", "return a - b")
    (repo / "config.json").write_text('{"a": 1}\n')
    assert "invalid JSON" in str(tool("edit_file")("config.json", '"a": 1', '"a": 1,'))


def test_only_problems_an_edit_introduces_are_reported(repo, monkeypatch):
    findings = {"before": [(3, "F401", "`os` imported but unused")],
                "after": [(3, "F401", "`os` imported but unused"), (9, "F821", "Undefined name `nope`")]}
    monkeypatch.setattr(module, "_ruff_command", lambda: "ruff")
    monkeypatch.setattr(module, "_ruff", lambda ruff, path, text: findings["after" if "nope" in text else "before"])
    out = module.after_edit("pkg/a.py", "import os\n", "import os\nnope\n")
    assert "line 9: F821 Undefined name `nope`" in out and "F401" not in out
    assert module.after_edit("pkg/a.py", "import os\n", "import os\n") == ""
    monkeypatch.setattr(module, "project_var", lambda name: "off")
    assert module.after_edit("pkg/a.py", "import os\n", "import os\nnope\n") == ""


def test_a_type_checker_runs_after_an_edit_and_its_errors_on_changed_lines_come_with_the_next_result(repo, monkeypatch,
                                                                                                       tmp_path):
    """pyright without its language server, in the background: only errors on the lines the edit changed."""
    checker = tmp_path / "pyright"
    checker.write_text("import os, sys\nf = os.path.abspath(sys.argv[1])\n"
                       "print(f'  {f}:1:1 - error: an old problem on a line the edit left alone')\n"
                       "print(f'  {f}:2:12 - error: Operator \"-\" not supported for types')\n")
    monkeypatch.setattr(module, "_type_checker", lambda: [sys.executable, str(checker)])
    monkeypatch.setattr(module, "WAIT", 0)
    out = str(tool("edit_file")("pkg/calc.py", "return a - b", "return a - b  # changed"))
    assert "Type errors" not in out    # still running
    deadline = time.monotonic() + 20
    while not module._found and time.monotonic() < deadline:
        time.sleep(0.05)
    told = str(tool("read_file")("pkg/calc.py"))
    assert "Type errors on lines you changed" in told and "line 2: Operator" in told
    assert "an old problem" not in told
    # Told once
    assert "Type errors" not in str(tool("read_file")("pkg/calc.py"))
