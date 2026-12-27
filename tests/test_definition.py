# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The coder's definition tool where the index can't settle it: a stand-in language server is asked, and its limits."""
import subprocess
import time

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.human import asking
from tests.fake_language_server import sent, write

FILES = {
    "pkg/widget.py": "class Widget:\n    def render(self):\n        return 1\n",
    "pkg/other.py": "class Other:\n    def render(self):\n        return 2\n",
    "pkg/use.py": "from pkg.other import Other\n\nthing = Other()\nthing.render()\n",
    "pkg/limits.py": "MAX_SIZE = {\n    'a': 1,\n}\nNEXT = 2\n",
    "pkg/reader.py": "from pkg.limits import MAX_SIZE\n\nprint(MAX_SIZE)\n",
}


def definition(*args, **kwargs):
    return load_function(f"{HOME_TEMPLATE}/functions/code.definition")(*args, **kwargs)


@pytest.fixture(autouse=True)
def files(repo):
    write(repo, FILES)


@pytest.fixture
def dependency(tmp_path):
    """A file of an installed package, outside the workspace."""
    file = tmp_path / "site" / "lib.py"
    file.parent.mkdir()
    file.write_text('def fetch(url):\n    """Get a page."""\n    return url\n')
    return file


def test_a_name_the_index_has_needs_no_server(server):
    server()
    out = definition("Widget.render")
    assert out.startswith("pkg/widget.py:2\n") and "[by " not in out
    assert server.log() == []


@pytest.mark.parametrize("plan", [{}, {"links": True}, {"single": True}])
def test_a_use_picks_among_definitions_with_the_same_name(server, plan):
    assert definition("render").count("def render") == 2
    server(defined={"pkg/use.py:4:6": [["pkg/other.py", 2]]}, hover="(method) def render() -> int", **plan)
    out = definition("render", path="pkg/use.py", line=4)
    assert out == ("pkg/other.py:2\n     2\t    def render(self):\n     3\t        return 2\n"
                   "[by pyright-langserver] (method) def render() -> int")


def test_the_column_of_a_use_is_right_after_an_emoji_in_a_file_with_windows_line_endings(server, repo):
    (repo / "pkg/wide.py").write_bytes("x = 1\r\ns = '\U0001F600'; thing.render()\r\n".encode())
    server(defined={"pkg/wide.py:2:16": [["pkg/other.py", 2]]})
    assert definition("thing.render", path="pkg/wide.py", line=2).startswith("pkg/other.py:2\n")


def test_a_constant_is_found_with_its_type_and_whole_value(server):
    server(defined={"pkg/limits.py:1:0": [["pkg/limits.py", 1]], "pkg/reader.py:1:23": [["pkg/limits.py", 1]]},
           hover={"kind": "plaintext", "value": "(constant) MAX_SIZE: dict[str, int]"})
    out = definition("MAX_SIZE")
    assert out == ("pkg/limits.py:1\n     1\tMAX_SIZE = {\n     2\t    'a': 1,\n     3\t}\n"
                   "[by pyright-langserver] (constant) MAX_SIZE: dict[str, int]")


def test_of_a_functions_overloads_only_the_function_itself_is_shown(server, repo):
    write(repo, {"pkg/over.py": "@overload\ndef area(a: int) -> int: ...\n@overload\ndef area(a: str) -> str: ...\n"
                                "def area(a):\n    return a\n", "pkg/asks.py": "area(2)\n"})
    server(defined={"pkg/asks.py:1:0": [["pkg/over.py", 2], ["pkg/over.py", 4], ["pkg/over.py", 5]]})
    assert definition("area", path="pkg/asks.py", line=1) == (
        "pkg/over.py:5\n     5\tdef area(a):\n     6\t    return a\n[also defined at line 2, 4]\n[by pyright-langserver]")


def test_a_re_export_leads_to_what_it_names(server, repo):
    write(repo, {"pkg/__init__.py": "from pkg.widget import Widget as Gadget\n"})
    server(defined={"pkg/__init__.py:1:33": [["pkg/widget.py", 1]]})
    assert definition("Gadget").startswith("pkg/widget.py:1\n     1\tclass Widget:\n")


@pytest.mark.parametrize("hover", [None, "", [], {"kind": "plaintext", "value": ""}, "hang"])
def test_the_code_is_given_without_a_hover(server, servers, monkeypatch, hover):
    monkeypatch.setattr(servers, "HOVER_WAIT", 0.2)
    server(defined={"pkg/use.py:4:6": [["pkg/other.py", 2]]}, hover=hover)
    out = definition("render", path="pkg/use.py", line=4)
    assert "def render(self):" in out and out.endswith("\n[by pyright-langserver]")


def test_what_the_code_already_shows_is_not_said_again(server, repo):
    write(repo, {"pkg/doc.py": 'def area(side: int):\n    """How big it is."""\n    return side ** 2\n',
                 "pkg/asks.py": "area(2)\n"})
    server(defined={"pkg/asks.py:1:0": [["pkg/doc.py", 1]]},
           hover=["```python\n(function) def area(side: int) -> int\n```", "How big it is."])
    out = definition("area", path="pkg/asks.py", line=1)
    assert out.endswith("[by pyright-langserver] (function) def area(side: int) -> int") and out.count("How big") == 1


def test_code_outside_the_workspace_is_only_shown_once_the_person_allows_it(server, repo, dependency):
    write(repo, {"pkg/net.py": "import lib\n\nlib.fetch('x')\n"})
    server(defined={"pkg/net.py:3:4": [[dependency.resolve().as_uri(), 1]]}, hover="(function) fetch\n\nGet a page, whole.")
    # Nobody to ask: where it is, and nothing of what's in it, which the hover would quote
    out = definition("lib.fetch")
    assert f"{dependency.resolve()}:1" in out and "can't be shown" in out
    assert "def fetch" not in out and "Get a page" not in out
    questions = []

    def yes(question, choices):
        questions.append(question)
        return "yes"
    with asking(yes):
        out = definition("lib.fetch")
    assert len(questions) == 1 and "outside the workspace" in questions[0]
    assert out.startswith(f"{dependency.resolve()}:1\n     1\tdef fetch(url):\n") and "Get a page, whole." in out


def test_a_stub_that_can_be_read_spares_the_question_about_its_source(server, repo, dependency):
    write(repo, {"pkg/net.py": "import lib\n\nlib.fetch('x')\n", ".venv/lib.pyi": "def fetch(url: str) -> str: ...\n"})
    server(defined={"pkg/net.py:3:4": [[".venv/lib.pyi", 1], [dependency.resolve().as_uri(), 1]]},
           hover="Get a page.")
    questions = []
    with asking(lambda question, choices: questions.append(question) or "no"):
        out = definition("lib.fetch")
    assert questions == [] and out.startswith(".venv/lib.pyi:1\n     1\tdef fetch(url: str) -> str: ...\n")
    assert "Get a page." not in out      # the source's docstring, which nobody allowed


def test_a_value_in_a_file_that_may_hold_secrets_is_not_shown(server, repo):
    write(repo, {".secrets/keys.py": "API = 'supersecret'\n", "pkg/calls.py": "from keys import API\n"})
    server(defined={"pkg/calls.py:1:17": [[".secrets/keys.py", 1]]}, hover="(constant) API: Literal['supersecret']")
    out = definition("API", path="pkg/calls.py", line=1)
    assert ".secrets/keys.py:1" in out and "can't be shown" in out and "supersecret" not in out


def test_without_a_server_a_use_gets_every_definition_and_a_constant_the_advice_to_search(servers):
    out = definition("render", path="pkg/use.py", line=4)
    assert out.count("def render") == 2 and "not only the one used at line 4 (no language server is installed" in out
    out = definition("MAX_SIZE")
    assert "No definition found for 'MAX_SIZE'" in out and "Use search" in out


@pytest.mark.parametrize("plan, why", [({"dies": True}, "exited"), ({"hang": True}, "took too long"),
                                       ({"broken": True}, "didn't start"), ({"defined": {}}, "found none")])
def test_a_server_that_fails_leaves_the_index_in_time(server, servers, monkeypatch, plan, why):
    monkeypatch.setattr(servers, "TIMEOUT", 1.5 if "hang" in plan else 3.0)
    server(**plan)
    start = time.monotonic()
    out = definition("render", path="pkg/use.py", line=4)
    assert time.monotonic() - start < 8
    assert why in out and out.count("def render") == 2
    for _ in range(3):
        definition("render", path="pkg/use.py", line=4)
    assert len(sent(server.log(), "initialize")) == 1
    if "defined" not in plan:
        # Given up on after the second time it takes too long
        assert len(sent(server.log(), "textDocument/definition")) <= 2


@pytest.mark.parametrize("use, why", [({"path": "pkg/use.py", "line": 1}, "line 1 of pkg/use.py doesn't have render"),
                                      ({"path": "pkg/use.py", "line": 99}, "line 99 of pkg/use.py"),
                                      ({"path": "pkg", "line": 1}, "pkg isn't a file"),
                                      ({"path": "../site/lib.py", "line": 1}, "isn't a file in the workspace")])
def test_a_use_that_is_not_there_is_said(server, dependency, use, why):
    server()
    out = definition("render", **use)
    assert why in out and out.count("def render") == 2


def test_a_line_needs_its_file(server):
    assert definition("render", line=4) == "Pass path too: the file that line is in."


def test_a_method_defined_outside_its_class_in_cpp_is_found_by_either_spelling(servers, repo):
    write(repo, {"a.cpp": "int Widget::area() {\n  return 1;\n}\nint Other::area() {\n  return 2;\n}\n"})
    for name in ("Widget.area", "Widget::area"):
        out = definition(name)
        assert out.startswith("a.cpp:1\n") and "return 2" not in out


def test_clangd_is_shown_the_file_with_the_definition(server, repo):
    write(repo, {"a.cpp": "int area() {\n  return 1;\n}\n", "b.cpp": "int x = area();\n"})
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    server("clangd", push=True, defined={"b.cpp:1:8": [["a.cpp", 1]]})
    assert definition("area", path="b.cpp", line=1).endswith("}\n[by clangd]")
    opened = {params["textDocument"]["uri"].rsplit("/", 1)[-1] for params in sent(server.log(), "textDocument/didOpen")}
    assert opened == {"a.cpp", "b.cpp"}
