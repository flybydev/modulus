# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The coder's references tool, with a stand-in language server speaking the protocol over stdio, and its search."""
import importlib
import json
import os
import shutil
import sys
import threading
import time

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function

# Finds what plan.json lists, and logs every message it gets to log.jsonl. The plan can also make it slow or broken
SERVER = '''#!{python}
import json, pathlib, sys, time
here = pathlib.Path({folder!r})
plan = json.loads((here / "plan.json").read_text())
root = None

def receive():
    length = 0
    while line := sys.stdin.buffer.readline():
        if not line.strip():
            return json.loads(sys.stdin.buffer.read(length))
        name, value = line.split(b":", 1)
        if name.lower() == b"content-length":
            length = int(value)
    sys.exit()

def send(**message):
    body = json.dumps({{"jsonrpc": "2.0", **message}}).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
    sys.stdout.buffer.flush()

while True:
    message = receive()
    with open(here / "log.jsonl", "a") as log:
        log.write(json.dumps(message) + "\\n")
    method = message.get("method")
    if method == "initialize":
        if plan.get("broken"):
            sys.exit("no")
        root = message["params"]["rootUri"]
        if plan.get("hangs_in") and root.endswith(plan["hangs_in"]):
            continue
        # A server that gets no answer to its own request goes no further
        send(id="settings", method="workspace/configuration", params={{"items": [{{"section": "python"}}, {{}}]}})
        while (answer := receive()).get("id") != "settings":
            pass
        assert answer["result"] == [None, None]
        send(id=message["id"], result={{"capabilities": {{}}}})
    elif method == "initialized":
        send(method="window/logMessage", params={{"type": 3, "message": "Found 3 source files"}})
    elif method == "textDocument/references":
        if plan.get("hang"):
            continue
        if plan.get("dies"):
            sys.exit("no")
        if plan.get("empty", 0) > 0:
            plan["empty"] -= 1
            send(id=message["id"], result=[])
            continue
        send(id=message["id"], result=[
            {{"uri": uri if uri.startswith("file:") else root + "/" + uri,
              "range": {{"start": {{"line": line - 1, "character": 0}}, "end": {{"line": line - 1, "character": 1}}}}}}
            for uri, line in json.loads((here / "plan.json").read_text())["found"]])
    elif "id" in message:
        send(id=message["id"], result=None)
'''

FILES = {
    "pkg/widget.py": "class Widget:\n    def render(self):\n        return helper('x')\n\n\ndef helper(name):\n    return name\n",
    "pkg/other.py": "class Other:\n    def render(self):\n        return 1\n",
    "pkg/use my.py": "from pkg.widget import Widget, helper\n\n# helper is great\nTEXT = 'helper'\nWidget().render()\n",
    "tests/test_widget.py": "from pkg.widget import helper\n\n\ndef test_it():\n    assert f'{helper(1)}' == '1'\n",
}


def references(*args, **kwargs):
    return load_function(f"{HOME_TEMPLATE}/functions/code.references")(*args, **kwargs)


def write(repo, files):
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)


@pytest.fixture
def servers(repo, tmp_path, monkeypatch):
    """The repository with FILES, and a PATH without any language server of this machine."""
    load_function(f"{HOME_TEMPLATE}/functions/code.definition")     # puts the functions folder on sys.path
    module = importlib.import_module("code_tools.language_server")
    folder = tmp_path / "bin"
    folder.mkdir()
    for program in ("git", "bash"):
        found = shutil.which(program)
        assert found
        (folder / program).symlink_to(found)
    monkeypatch.setenv("PATH", str(folder))
    write(repo, FILES)
    module.stop_servers()
    yield module
    module.stop_servers()


@pytest.fixture
def server(servers, tmp_path):
    """Install the stand-in with a plan; returns the messages it has got so far."""
    folder = tmp_path / "bin"

    def install(name="pyright-langserver", **plan):
        (folder / "plan.json").write_text(json.dumps(plan))
        (folder / name).write_text(SERVER.format(python=sys.executable, folder=str(folder)))
        (folder / name).chmod(0o755)

    def log():
        file = folder / "log.jsonl"
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []
    install.log = log
    return install


def uses(out):
    return [line.split(": ", 1)[0] for line in out.splitlines()[1:] if ": " in line and not line.startswith("[")]


def sent(messages, method):
    return [m["params"] for m in messages if m.get("method") == method]


@pytest.mark.parametrize("name", ["pyright-langserver", "pylsp"])
def test_references_come_from_the_language_server_at_the_definition(server, repo, name):
    server(name, found=[["tests/test_widget.py", 5], ["pkg/use%20my.py", 5], ["pkg/use%20my.py", 5],
                        ["file:///usr/lib/python3/elsewhere.py", 1]])
    out = references("Widget.render")
    assert out.splitlines()[0] == f"2 line(s) in 2 file(s) use Widget.render, by {name}, defined at pkg/widget.py:2"
    # Grouped by file, tests last, and nothing from outside the workspace
    assert "\n\npkg/use my.py:5: Widget().render()\n\ntests/test_widget.py:5: assert f'{helper(1)}' == '1'" in out
    assert len(uses(out)) == 2
    [asked] = sent(server.log(), "textDocument/references")
    assert asked["textDocument"]["uri"] == (repo.resolve() / "pkg/widget.py").as_uri()
    assert asked["position"] == {"line": 1, "character": 8} and asked["context"] == {"includeDeclaration": False}


def test_columns_are_counted_in_utf16_units(servers):
    column = importlib.import_module("code_tools.repomap")._utf16_column
    assert column("/* \U0001F600 é */ function go() {}", "go") == 20       # 19 characters, 23 bytes in UTF-8
    assert column("function gone() {}", "go") is None


def test_a_symbol_with_a_non_ascii_name_is_found(server, repo):
    write(repo, {"pkg/wide.py": "x = 1\n\n\nclass Größe: pass\n"})
    server(found=[["pkg/wide.py", 1]])
    references("Größe")
    [asked] = sent(server.log(), "textDocument/references")
    assert asked["position"] == {"line": 3, "character": 6}


def test_the_server_is_started_once_and_told_what_changed_on_disk(server, repo):
    server(found=[["pkg/use%20my.py", 5]])
    references("helper")
    write(repo, {"pkg/new.py": "x = 1\n", "pkg/other.py": "changed = True\n"})
    (repo / "tests/test_widget.py").unlink()
    references("helper")
    # The last message, closing the file, has no answer to wait for: the server may still be about to read it
    deadline = time.monotonic() + 10
    while len(sent(server.log(), "textDocument/didClose")) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    messages = server.log()
    assert len(sent(messages, "initialize")) == 1 and len(sent(messages, "textDocument/references")) == 2
    [told] = sent(messages, "workspace/didChangeWatchedFiles")
    kinds = {change["uri"].rsplit("/", 1)[-1]: change["type"] for change in told["changes"]}
    assert kinds == {"new.py": 1, "other.py": 2, "test_widget.py": 3}
    assert len(sent(messages, "textDocument/didOpen")) == len(sent(messages, "textDocument/didClose"))


def test_a_use_in_a_file_the_server_has_not_read_yet_is_found_by_search(server, repo, servers, monkeypatch):
    old = ["pkg/use%20my.py", 5]
    server(found=[old])
    assert "[by search]" not in references("Widget.render")
    write(repo, {"pkg/new.py": "from pkg.widget import Widget\n\nWidget().render()\n"})
    out = references("Widget.render")       # the server still answers with the old use only
    assert uses(out) == ["pkg/use my.py:5", "pkg/new.py:3"]
    assert "1 by pyright-langserver, 1 more in files changed moments ago, by search" in out.splitlines()[0]
    assert "pkg/new.py:3: Widget().render()  [by search]" in out
    assert "[by search]" in references("Widget.render")       # nor on the next question
    server(found=[old, ["pkg/new.py", 3]])
    out = references("Widget.render")
    assert uses(out) == ["pkg/new.py:3", "pkg/use my.py:5"] and "[by search]" not in out
    # After a while its answer stands alone
    server(found=[old])
    monkeypatch.setattr(servers, "REREAD_WAIT", 0)
    assert uses(references("Widget.render")) == ["pkg/use my.py:5"]


def test_old_line_numbers_in_a_file_that_just_changed_are_left_out(server, repo):
    server(found=[["pkg/use%20my.py", 5]])
    references("Widget.render")
    write(repo, {"pkg/use my.py": "from pkg.widget import Widget\n\n\n\n\nWidget().render()\n"})
    assert uses(references("Widget.render")) == ["pkg/use my.py:6"]


def test_a_server_that_hangs_while_starting_is_given_up_on_in_time(server, servers, monkeypatch):
    monkeypatch.setattr(servers, "TIMEOUT", 1.0)
    server("pyright-langserver", hangs_in="/repo")
    server("pylsp", hangs_in="/repo")
    start = time.monotonic()
    out = references("helper")
    assert time.monotonic() - start < 5       # one deadline for both servers
    assert "didn't start" in out and uses(out) == SEARCHED
    assert not servers._starting
    started = len(sent(server.log(), "initialize"))
    references("helper")
    assert len(sent(server.log(), "initialize")) == started


def test_a_server_starting_in_one_workspace_does_not_block_another_and_can_be_stopped(server, servers, repo, tmp_path):
    from modulus.core.resources.agent import Stopped

    server(hangs_in="/repo", found=[["pkg/use%20my.py", 5]])
    second = tmp_path / "second"
    shutil.copytree(repo, second)
    places, stop, ended = [("pkg/widget.py", 5, 4)], threading.Event(), []

    def ask():
        try:
            servers.find_references(repo.resolve(), ".py", places, {}, stop.is_set)
        except Stopped:
            ended.append("stopped")
    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not servers._starting and time.monotonic() < deadline:
        time.sleep(0.01)
    [hanging] = servers._starting
    name, found, _ = servers.find_references(second.resolve(), ".py", places, {})
    assert name == "pyright-langserver" and found == {("pkg/use my.py", 5)}
    assert thread.is_alive()       # the first is still waiting for its server
    stop.set()
    thread.join(5)
    assert ended == ["stopped"] and hanging.process.poll() is not None


MORE = {"pkg/noise.py": "window.render()\n", "tests/test_render.py": "Widget().render()\n# render\nrender = 1\n",
        "tools/gen.py": "Widget().render()\n"}


@pytest.mark.parametrize("config", [
    {"pyproject.toml": '[tool.pyright]\ninclude = ["pkg"]\n'},
    {"pyproject.toml": '[tool.pyright]\ninclude = ["tests"]\n', "pyrightconfig.json": '{"include": ["./pkg/**/*.py"]}'},
    {"pyrightconfig.json": '{"exclude": ["**/test_*", "tool?"]}'},
])
def test_files_the_server_does_not_analyze_are_searched_too(server, repo, config):
    write(repo, {**MORE, **config})
    server(found=[["pkg/use%20my.py", 5]])
    out = references("Widget.render")
    assert out.splitlines()[0] == ("4 line(s) in 3 file(s) use Widget.render, 1 by pyright-langserver, 3 more in files "
                                   "it doesn't analyze, by search, defined at pkg/widget.py:2")
    # Not pkg/noise.py, which the server did read: that's another render
    assert uses(out) == ["pkg/use my.py:5", "tools/gen.py:1", "tests/test_render.py:1", "tests/test_render.py:3"]
    assert out.count("  [by search]\n") == 3 and "pkg/use my.py:5: Widget().render()\n" in out
    assert out.endswith("[by search]: a whole-word match, maybe of another render")


@pytest.mark.parametrize("name, config", [("pylsp", "{}"), ("pyright-langserver", '{// notes\n"include": ["pkg"]}'),
                                          ("pyright-langserver", '{"extends": "base.json"}')])
def test_every_file_without_an_answer_is_searched_when_what_the_server_reads_is_unknown(server, repo, name, config):
    write(repo, {**MORE, "pyrightconfig.json": config})
    server(name, found=[["pkg/use%20my.py", 5]])
    out = references("Widget.render")
    assert f"1 by {name}, 4 more in files it may not analyze, by search" in out
    assert "pkg/noise.py:1: window.render()  [by search]" in out


def test_the_servers_uses_come_before_a_long_list_from_the_search(server, repo):
    write(repo, {"a.py": "Widget().render()\n" * 100, "pyrightconfig.json": '{"include": ["pkg"]}'})
    server(found=[["pkg/use%20my.py", 5]])
    out = references("Widget.render")
    assert uses(out)[:2] == ["pkg/use my.py:5", "a.py:1"] and "[41 more in 1 file(s) not shown]" in out


def test_an_empty_answer_right_after_the_start_is_asked_again(server):
    server(found=[["pkg/use%20my.py", 5]], empty=2)
    out = references("Widget.render")
    assert "by pyright-langserver" in out and uses(out) == ["pkg/use my.py:5"]
    assert len(sent(server.log(), "textDocument/references")) == 3


def test_a_server_that_keeps_finding_nothing_is_checked_with_the_search(server, servers, monkeypatch):
    monkeypatch.setattr(servers, "INDEX_WAIT", 0.5)
    server(found=[])
    out = references("helper")
    assert "whole-word search" in out and "pyright-langserver found none" in out
    assert "pkg/widget.py:3" in uses(out)


SEARCHED = ["pkg/use my.py:1", "pkg/widget.py:3", "tests/test_widget.py:1", "tests/test_widget.py:5"]


def test_without_a_server_it_searches_for_the_word_outside_comments_and_strings(servers):
    out = references("helper")
    assert "by whole-word search for helper (no language server is installed for .py files)" in out
    assert uses(out) == SEARCHED      # not the definition, the comment or the string


@pytest.mark.parametrize("plan, why", [({"broken": True}, "pyright-langserver didn't start"),
                                       ({"dies": True}, "exited"), ({"hang": True}, "took too long")])
def test_a_server_that_fails_or_hangs_falls_back_to_the_search(server, servers, monkeypatch, plan, why):
    # The one that hangs is waited for twice; the others need time to start on a busy machine
    monkeypatch.setattr(servers, "TIMEOUT", 1.5 if "hang" in plan else 3.0)
    server(**plan)
    start = time.monotonic()
    out = references("helper")
    assert time.monotonic() - start < 8
    assert why in out and "whole-word search" in out and uses(out) == SEARCHED
    for _ in range(3):
        assert uses(references("helper")) == SEARCHED
    messages = server.log()
    # Not started again, and given up on after the second time it takes too long
    assert len(sent(messages, "initialize")) == 1 and len(sent(messages, "textDocument/references")) <= 2


def test_path_picks_the_definition(server):
    server(found=[["pkg/use%20my.py", 5]])
    out = references("render", path="pkg/other.py")
    assert "defined at pkg/other.py:2" in out and "widget.py" not in out
    [asked] = sent(server.log(), "textDocument/references")
    assert asked["textDocument"]["uri"].endswith("/pkg/other.py")
    assert "No definition found for 'render' under 'tests'" in references("render", path="tests")


def test_other_languages_are_searched_without_other_languages_comments_or_strings(servers, repo):
    write(repo, {"web/a.js": "function greet() {\n}\n// greet\nlog('greet')\ngreet() // hi\n",
                 "web/b.ts": "import { greet } from './a'\n", "pkg/greeting.py": "greet = 1\n"})
    out = references("greet")
    assert uses(out) == ["web/a.js:5", "web/b.ts:1"]


def test_long_lists_are_capped_with_a_count_of_the_rest(servers, repo):
    write(repo, {f"many/m{i:02}.py": "helper()\n" * 10 for i in range(8)})
    out = references("helper")
    assert len(uses(out)) == 60 and "[24 more in 5 file(s) not shown]" in out


def test_uses_in_files_that_may_hold_secrets_are_not_shown(servers, repo):
    write(repo, {".secrets/keys.py": "helper('supersecret')\n"})
    out = references("helper")
    assert "supersecret" not in out and "[uses in .secrets/keys.py not shown" in out


def test_a_removed_worktrees_server_is_stopped_when_another_starts(server, servers, repo, tmp_path, monkeypatch):
    server(found=[["pkg/use%20my.py", 5]])
    references("helper")
    [first] = servers._servers.values()
    second = tmp_path / "second"
    shutil.copytree(repo, second)
    shutil.rmtree(repo)
    monkeypatch.setenv("CODE_WORKSPACE", str(second))
    assert "by pyright-langserver" in references("helper")
    assert first.process.poll() is not None and list(servers._servers) == [(second.resolve(), ".py")]


def test_the_agents_with_definition_have_references():
    folder = os.path.join(HOME_TEMPLATE, "agents")
    import tomllib
    for name in os.listdir(folder):
        with open(os.path.join(folder, name), "rb") as f:
            agent = tomllib.load(f)
        tools = agent["agent"].get("tools", [])
        assert ("definition" in tools) == ("references" in tools), name
        assert ("references" in tools) == ("references" in agent.get("tool", {})), name
