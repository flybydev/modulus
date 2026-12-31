# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The coder's index of symbols: extraction per language, the cache, and which files are left out."""
import importlib
import json
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pytest

from modulus.core.resources.agent import ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from tests.support.tool_parts import code


@pytest.fixture
def rm(repo):
    code("definition")    # loads the functions folder onto sys.path
    return importlib.import_module("code_tools.editing.symbols")


def listed():
    """The index of the workspace: each file with its symbols' lines."""
    module = importlib.import_module("code_tools.editing.symbols")
    root = module.workspace()
    return "\n".join(f"{path}: {[signature for _, signature, *_ in info['defs']]}"
                     for path, info in module.analyze(root, module.candidate_files(root)).items())


def names(found):
    return [(d, n) for d, _, n in found]


@pytest.mark.parametrize("path, source, expected", [
    ("a.py", "class A:\n    def m(self, x): pass\n\nasync def run(a, b=1):\n    pass\n",
     [(0, "A"), (1, "m"), (0, "run")]),
    ("a.js", "export async function load(a) {\n}\nclass Box {\n  render(x) {\n  }\n}\nconst go = (a) => a\nif (x) {\n",
     [(0, "load"), (0, "Box"), (1, "render"), (0, "go")]),
    ("a.ts", "export interface Opts { a: number }\nexport type Id = string\nexport const f = async (a: number): Promise<void> => {}\n",
     [(0, "Opts"), (0, "Id"), (0, "f")]),
    ("a.go", "package a\nfunc Add(a int) int {\n}\nfunc (s *S) Get() {\n}\ntype S struct {\n}\n",
     [(0, "Add"), (0, "Get"), (0, "S")]),
    ("a.rs", "pub struct P;\nimpl P {\n    pub fn new() -> P { P }\n}\npub(crate) async fn go() {}\ntrait T {}\n",
     [(0, "P"), (0, "P"), (1, "new"), (0, "go"), (0, "T")]),
    ("A.java", "public class A {\n    public static int f(int x) {\n    }\n    private void g() {}\n}\ninterface I {}\n",
     [(0, "A"), (1, "f"), (1, "g"), (0, "I")]),
    ("a.c", "#define MAX 3\nstruct node {\n};\nstatic int add(int a, int b) {\n    if (a) {\n    }\n}\nint x = foo(3);\n",
     [(0, "MAX"), (0, "node"), (0, "add")]),
    ("a.rb", "module M\n  class K\n    def go?(a)\n    end\n  end\nend\n", [(0, "M"), (1, "K"), (1, "go?")]),
    ("a.sh", "build() {\n  echo hi\n}\nfunction deploy {\n}\nfunction ship() {\n}\n", [(0, "build"), (0, "deploy"), (0, "ship")]),
])
def test_symbols_per_language(rm, path, source, expected):
    got = names(rm.extract(path, source))
    assert got == expected


def located(rm, source):
    """Every definition in a Java file as (name, line): one too many or too few shows."""
    return [(name, line) for _, _, name, line, _ in rm._extract_located("Demo.java", source)]


def test_java_fields_are_not_taken_for_methods_and_abstract_methods_are_found(rm):
    source = ("public abstract class Box {\n    private final int size = count(3);\n"
              "    private Runnable job = () -> { run(); };\n"
              "    private final Runnable task = new Runnable() { public void run() {} };\n"
              "    public abstract int area(int scale);\n}\n")
    assert located(rm, source) == [("Box", 1), ("area", 5)]


# What stands in a class (or, with "interface", in an interface) from line 2 on, and the line `target` is defined at
JAVA_METHODS = {
    "one line": ("public int target(int a) { return a; }", 2),
    "one line, two statements": ("public int target(int a) { a++; return a; }", 2),
    "one line, empty": ("private void target() {}", 2),
    "one line, throws": ("public void target() throws IOException { close(); }", 2),
    "one line, braces inside": ("public void target() { if (a) { b(); } }", 2),
    "one line, no modifier": ("int target(int a) { return a; }", 2),
    "brace on the line": ("public int target(int a) {\n        return a;\n    }", 2),
    "brace on the line, no modifier": ("int target(int a) {\n        return a;\n    }", 2),
    "brace on the next line": ("public int target(int a)\n    {\n        return a;\n    }", 2),
    "brace on the next line, no modifier": ("int target(int a)\n    {\n        return a;\n    }", 2),
    "parameters over lines, no modifier": ("int target(int a,\n               int b) {\n        return a;\n    }", 2),
    "semicolon in a comment": ("public int target(int a) { // a; b\n    }", 2),
    "semicolon in a comment, brace below": ("public int target(int a) // a; b\n    {\n    }", 2),
    "annotation above": ("@Override\n    public int target(int a) { return a; }", 3),
    "annotation above, no modifier": ("@Size(max = 3)\n    int target(int a) { return a; }", 3),
    "annotation on the line": ("@Override public int target(int a) { return a; }", 2),
    "annotation with arguments": ('@SuppressWarnings("x") public int target(int a) {\n    }', 2),
    "annotated parameter": ('public int target(@Named("x") int a) { return a; }', 2),
    "array in a parameter's annotation": ("public int target(@In({1, 2}) int a) { return a; }", 2),
    "generic result": ("public Map<String, List<Integer>> target(int a) { return m; }", 2),
    "generic method": ("public <T> List<T> target(T a) { return m; }", 2),
    "generic method, bound": ("public static <T extends Comparable<T>> T target(T a) { return a; }", 2),
    "generic method, two bounds": ("public <T extends A & B> T target(T a) { return a; }", 2),
    "generic method, no modifier": ("<T> T target(T a) { return a; }", 2),
    "abstract": ("protected abstract int target(int a);", 2),
    "interface: no body": ("int target(int a);", 2),
    "interface: no body, public": ("public int target(int a) throws IOException;", 2),
    "interface: default": ("default int target(int a) { return a; }", 2),
    "interface: default of an annotation": ("int target() default 3;", 2),
    "interface: empty array as a default": ("String[] target() default {};", 2),
    "interface: empty array as a default, generic": ("Class<? extends Payload>[] target() default { };", 2),
    "interface: array as a default": ('String[] target() default {"a", "b"};', 2),
    "interface: array as a default, over lines": ('String[] target() default {\n        "a"\n    };', 2),
}
JAVA_OTHERS = {
    "call": ("void run() {\n        target(1);\n    }", [("run", 2)]),
    "return": ("int run() {\n        return target(1);\n    }", [("run", 2)]),
    "return over lines": ("int run() {\n        return target(\n            1);\n    }", [("run", 2)]),
    "return with a brace": ("Box run() {\n        return target(1) {\n        };\n    }", [("run", 2)]),
    "return new with a brace": ("Box run() {\n        return new target(1) { };\n    }", [("run", 2)]),
    "return with a brace, out of place": ("return target(1) { }", []),
    "assignment": ("void run() {\n        int x = target(1);\n    }", [("run", 2)]),
    "field": ("private final int x = target(1);", []),
    "field, no modifier": ("int x = target(1);", []),
    "field, annotated": ("@Size(max = 3) int x = target(1);", []),
    "field, array and call": ("int[] x = {1, 2}, y = target(1);", []),
    "field, new with a body": ("private final Box x = new target(1) { };", []),
    "new with a body": ("void run() {\n        new target(1) { };\n    }", [("run", 2)]),
    "lambda": ("void run() {\n        target(1, () -> { go(); });\n    }", [("run", 2)]),
    "if": ("void run() {\n        if (target(1)) { go(); }\n    }", [("run", 2)]),
    "else": ("void run() {\n        if (a) go();\n        else target(1);\n    }", [("run", 2)]),
    "throw": ("void run() {\n        throw target(1);\n    }", [("run", 2)]),
    "case": ("int run(int x) {\n        return switch (x) {\n            case 1 -> target(1);\n"
             "            default -> target(2);\n        };\n    }", [("run", 2)]),
    "no body in a class": ("int target(int a);", []),
    "comment and text": ('/* int target(int a) { } */\n    String s = "}"; char c = \'{\';\n'
                         '    String t = """\n        int target(int a) { "\n        """;', []),
    "interface: call over lines": ("default int run() {\n        return go() + target(\n            1,\n"
                                   "            2);\n    }", [("run", 2)]),
    "interface: field": ("int SIZE = target(1);\n    Box BOX = new target(1) { };", []),
    "enum constants": ("enum Kind {\n        A, target(1) { }, B(2);\n    }", [("Kind", 2)]),
}


def java_file(shape, body):
    return f"{'interface' if shape.startswith('interface') else 'class'} Demo {{\n    {body}\n}}\n"


@pytest.mark.parametrize("shape", JAVA_METHODS)
def test_a_java_method_is_found_at_its_line(rm, shape):
    body, line = JAVA_METHODS[shape]
    assert located(rm, java_file(shape, body)) == [("Demo", 1), ("target", line)]


@pytest.mark.parametrize("shape", JAVA_OTHERS)
def test_what_only_looks_like_a_java_method_is_not_found(rm, shape):
    body, found = JAVA_OTHERS[shape]
    assert located(rm, java_file(shape, body)) == [("Demo", 1), *found]


@pytest.mark.parametrize("constructor", ["public Demo(int a) { this.a = a; }", "Demo(int a) { }",
                                         "public Demo(int a)\n    {\n    }"])
def test_a_java_constructor_is_found_at_its_line(rm, constructor):
    assert located(rm, java_file("class", constructor)) == [("Demo", 1), ("Demo", 2)]


def outlined(repo, source):
    """The lines outline lists of a Java file, as (line, its text)."""
    make(repo, {"Demo.java": source})
    return [(int(entry[:6]), entry[8:]) for entry in code("outline")("Demo.java").splitlines()[1:]]


@pytest.mark.parametrize("shape", JAVA_METHODS)
def test_outline_lists_a_java_method_at_its_line(rm, repo, shape):
    body, line = JAVA_METHODS[shape]
    source = java_file(shape, body)
    assert outlined(repo, source) == [(n, source.splitlines()[n - 1]) for n in (1, line)]


def test_outline_lists_java_constructors_and_a_line_with_two_definitions_once(rm, repo):
    source = ("class Demo {\n    Demo() { }\n    public Demo(int a)\n    {\n    }\n    int last() { return 1; }\n}\n"
              "@interface Size { int max(); }\n")
    assert outlined(repo, source) == [(1, "class Demo {"), (2, "    Demo() { }"), (3, "    public Demo(int a)"),
                                      (6, "    int last() { return 1; }"), (8, "@interface Size { int max(); }")]


def test_java_types_with_an_annotation_on_the_line_and_types_inside_types(rm):
    source = ("@Entity(name = \"x\") public class Demo<T> {\n    Demo() { }\n    interface Shape {\n        int area();\n    }\n"
              "    record Point(int x, int y) {\n        int sum() { return x + y; }\n    }\n    int last() { return 1; }\n}\n"
              "@interface Size { int max(); }\n")
    assert located(rm, source) == [("Demo", 1), ("Demo", 2), ("Shape", 3), ("area", 4), ("Point", 6), ("sum", 7),
                                   ("last", 9), ("Size", 11), ("max", 11)]


def test_java_braces_that_do_not_add_up_leave_what_a_line_alone_tells(rm):
    source = "class Demo {\n    void broken() {\n        if (a) {\n    }\n    int plain() { return 1; }\n    public int sure() { return 1; }\n}\n"
    assert located(rm, source) == [("Demo", 1), ("sure", 6)]


@pytest.mark.parametrize("text", ["/*", "(", "{", '"', '"""', '"""\\', "'\\", "@a", "@a(", "@a()", "a<", "a ", "abstract ", " \n", "A(1), "])
def test_reading_java_takes_no_longer_than_its_length(rm, text):
    source = "interface Demo {\n" + text * (200_000 // len(text)) + "\n}\n"
    start = time.process_time()     # not the clock: other work on the machine doesn't count
    rm._java_members(source)
    assert time.process_time() - start < 3      # well under a second; one that reads back over it takes minutes


def test_definition_and_references_know_a_java_method_without_a_modifier(rm, repo):
    make(repo, {"Demo.java": "class Demo {\n    @Override int target(int a) { return a; }\n}\n",
                "Use.java": "class Use {\n    int x = new Demo().target(1);\n}\n"})
    assert code("definition")("target").startswith("Demo.java:2\n")
    out = code("references")("target")
    assert "defined at Demo.java:2" in out and "\nUse.java:2:" in out and "\nDemo.java:2:" not in out


def test_an_index_saved_before_java_methods_without_a_modifier_were_read_is_not_reused(rm, repo):
    make(repo, {"Demo.java": "class Demo {\n    int target(int a) { return a; }\n}\n"})
    code("definition")("target")
    cache = repo / ".modulus" / "repo_map.json"
    saved = json.loads(cache.read_text())
    saved["files"]["Demo.java"]["defs"] = [[0, "class Demo", "Demo", 1, None]]
    cache.write_text(json.dumps({**saved, "version": 5}))
    assert code("definition")("target").startswith("Demo.java:2\n")


@pytest.mark.parametrize("constructor", [
    "public Box(int size) {",
    "private Box() { this(1); }",
    "Box(int size) {",
    "@Inject protected Box(@Named(\"size\") int size) throws IOException {",
    "public <T extends Item> Box(List<T> items) {",
    "public Box(int size,\n               int depth) {",
    "Box(\n            int size) {",
    "public Box(int size)\n    {",
])
def test_a_java_constructor_is_found_once(rm, constructor):
    source = f"public class Box {{\n    private int size;\n\n    {constructor}\n        fill();\n    }}\n}}\n"
    assert names(rm.extract("Box.java", source)) == [(0, "Box"), (1, "Box")]


def test_java_calls_and_enum_constants_are_not_taken_for_constructors(rm):
    source = ("public enum Box {\n    SMALL(1) {\n        int area() { return 1; }\n    },\n    LARGE(2);\n"
              "    @SuppressWarnings(\"x\")\n    @Size(max = 3)\n    private Box other = new Box(1);\n"
              "    static {\n        new Box(1) {\n        };\n        Box box = new Box(\n            1);\n"
              "        if (box.full()) {\n        }\n        return Box(1);\n        return foo(1) + bar(\n            2);\n"
              "        fill(box, () -> {\n        });\n        this(1);\n        super(\n            1);\n    }\n}\n")
    assert names(rm.extract("Box.java", source)) == [(0, "Box")]


def test_a_java_call_of_a_method_defined_above_is_not_taken_for_a_constructor(rm):
    source = ("public class Box {\n    public void fill(int a) {\n    }\n    public void run() {\n        fill(\n"
              "            1);\n    }\n}\n")
    assert names(rm.extract("Box.java", source)) == [(0, "Box"), (1, "fill"), (1, "run")]


def test_uses_in_kotlin_of_a_java_class_are_found(rm, repo):
    make(repo, {"Box.java": "public class Box {\n    public Box(int size) {\n    }\n}\n", "use.kt": "val box = Box(1)\n"})
    assert "use.kt" in code("references")("Box")


@pytest.mark.parametrize("path, source", [
    ("Box.kt", "class Box(val size: Int) {\n    fun show() {\n        Box(size) {\n        }\n        Box(\n            size)\n    }\n}\n"),
    ("Box.scala", "class Box(size: Int) {\n  def copy = {\n    Box(size) {\n    }\n    Box(\n      size)\n  }\n}\n"),
])
def test_a_kotlin_or_scala_call_is_not_taken_for_a_constructor(rm, path, source):
    assert names(rm.extract(path, source)) == [(0, "Box")]


def test_unknown_files_and_bad_python_have_no_symbols(rm):
    assert rm.extract("notes.txt", "def x(): pass") == []
    assert rm.extract("bad.py", "def (:\n") == []


def test_signatures_come_from_the_source_line(rm):
    [(depth, signature, name)] = rm.extract("a.py", "def add(a: int, b: int) -> int:\n    return a + b\n")
    assert signature == "def add(a: int, b: int) -> int:" and name == "add"


def make(repo, files):
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def test_ignore_rules(rm, repo):
    make(repo, {"keep.py": "def keep_me():\n    pass\n", "secret_ignored.py": "def hidden():\n    pass\n",
                "vendor/lib.py": "def vendored():\n    pass\n", "node_modules/x/i.js": "function dep() {}\n",
                "app.min.js": "function mini() {}\n", "api_pb2.py": "def generated():\n    pass\n",
                "logo.png": "not really", "huge.py": "x = 1\n" + "# pad\n" * 100_000,
                "docs/readme.txt": "text"})
    (repo / ".gitignore").write_text("secret_ignored.py\n")
    out = listed()
    assert "keep.py" in out and "docs/readme.txt" in out
    for gone in ("secret_ignored", "vendor/", "node_modules", "app.min.js", "api_pb2", "logo.png", "huge.py"):
        assert gone not in out


def test_cache_is_used_and_invalidated_by_mtime_and_size(rm, repo):
    make(repo, {"x.py": "def first_name():\n    pass\n"})
    assert "first_name" in listed()
    assert (repo / ".modulus" / "repo_map.json").is_file()
    stat = (repo / "x.py").stat()
    # same size and mtime: the cache wins even though the content differs
    (repo / "x.py").write_text("def other_name():\n    pass\n")
    os.utime(repo / "x.py", ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert (repo / "x.py").stat().st_size == stat.st_size
    assert "first_name" in listed()
    # a changed mtime re-reads it
    os.utime(repo / "x.py", ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    assert "other_name" in listed()
    # a changed size re-reads it
    (repo / "x.py").write_text("def third_name_longer():\n    pass\n")
    assert "third_name_longer" in listed()


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def in_worktree(rm, repo, tmp_path, monkeypatch):
    """Index a new worktree of `repo`, as a flow does: the index, and the files whose symbols were worked out for it."""
    parsed, real = [], rm._extract_located
    monkeypatch.setattr(rm, "_extract_located", lambda name, text: parsed.append(name) or real(name, text))

    def mapped(name, prepare=lambda path: None):
        path = tmp_path / name
        _git(repo, "worktree", "add", "-q", "--detach", str(path))
        prepare(path)
        parsed.clear()
        tokens = WORKSPACE_OVERRIDE.set(str(path)), ORIGIN_WORKSPACE.set(str(repo))
        try:
            return listed(), list(parsed)
        finally:
            WORKSPACE_OVERRIDE.reset(tokens[0])
            ORIGIN_WORKSPACE.reset(tokens[1])
    return mapped


def test_a_new_worktree_starts_from_the_checkouts_cache(repo, in_worktree):
    make(repo, {"a.py": "def alpha():\n    pass\n", "b.py": "def beta():\n    alpha()\n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "files")
    whole = listed()
    assert in_worktree("one") == (whole, [])
    # A file that changed since the checkout was mapped is read, and only that one
    make(repo, {"a.py": "def gamma():\n    pass\n"})
    _git(repo, "commit", "-qam", "same size, other name")
    out, parsed = in_worktree("two")
    assert parsed == ["a.py"] and "gamma" in out and "def alpha" not in out


def test_a_worktrees_file_with_the_checkouts_time_and_size_but_other_content_is_read(repo, in_worktree):
    make(repo, {"a.py": "def alpha():\n    pass\n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "files")
    listed()
    stat = (repo / "a.py").stat()

    def other(path):
        (path / "a.py").write_text("def gamma():\n    pass\n")
        os.utime(path / "a.py", ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert (path / "a.py").stat().st_size == stat.st_size
    out, parsed = in_worktree("one", other)
    assert parsed == ["a.py"] and "gamma" in out and "alpha" not in out


def test_what_a_worktree_read_serves_the_next_one_and_never_the_checkouts_own_edits(repo, in_worktree):
    make(repo, {"a.py": "def alpha():\n    pass\n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "files")
    whole, parsed = in_worktree("one")
    assert "a.py" in parsed
    assert _git(repo, "status", "--porcelain") == "" and not list((repo / ".git").glob("modulus-repo-map.*"))
    assert in_worktree("two") == (whole, [])
    make(repo, {"a.py": "def gamma():\n    pass\n"})
    out = listed()
    assert "gamma" in out and "alpha" not in out


def test_a_worktree_leaves_a_modulus_folder_alone_where_the_cache_would_show_in_git(repo, in_worktree):
    make(repo, {".modulus/.gitignore": "permissions\n", "a.py": "def alpha():\n    pass\n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "files")
    assert "alpha" in in_worktree("one")[0]
    assert _git(repo, "status", "--porcelain") == "" and not (repo / ".modulus/repo_map.json").exists()


def test_a_warm_index_reads_no_file_again_and_its_work_grows_no_faster_than_the_repository(rm, repo, monkeypatch):
    # The calls it makes, not the time it takes, which other work on the machine is in too
    read, real = [], Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda path: read.append(path.name) or real(path))

    def warm(folders):
        for d in folders:
            folder = repo / f"pkg{d}"
            folder.mkdir()
            for i in range(50):
                (folder / f"mod{i}.py").write_text(
                    f"from pkg{d ^ 1}.mod{i} import thing_{d ^ 1}_{i}\n\n\nclass Cls{d}_{i}:\n    def method(self):\n"
                    f"        return thing_{d ^ 1}_{i}()\n\n\ndef thing_{d}_{i}():\n    return 1\n")
        listed()    # cold
        assert len(read) >= 50 * len(folders)
        read.clear()
        calls = Counter()
        sys.setprofile(lambda frame, event, arg: calls.update((event,)))
        try:
            out = listed()
        finally:
            sys.setprofile(None)
        assert "pkg" in out and read == []
        return calls["call"] + calls["c_call"]
    small, twice_as_large = warm(range(10)), warm(range(10, 20))
    assert twice_as_large < 2.5 * small


def test_warm_call_does_not_rewrite_the_cache_when_files_are_skipped(rm, repo):
    make(repo, {"a.py": "def alpha():\n    pass\n"})
    (repo / "big.py").write_text("x = 1\n" + "# pad\n" * 100_000)
    listed()
    cache = repo / ".modulus" / "repo_map.json"
    before = cache.stat().st_mtime_ns
    listed()
    assert cache.stat().st_mtime_ns == before


def test_existing_modulus_gitignore_gets_the_cache_line(rm, repo):
    (repo / ".modulus").mkdir()
    (repo / ".modulus" / ".gitignore").write_text("permissions")
    make(repo, {"a.py": "def alpha():\n    pass\n"})
    listed()
    assert "repo_map.json" in (repo / ".modulus" / ".gitignore").read_text().splitlines()


def test_definition_tool_returns_file_line_and_code(rm, repo):
    make(repo, {
        "pkg/widget.py": (
            "class Widget:\n"
            "    def render(self, x: int) -> int:\n"
            "        return x + 1\n\n"
            "def helper(name: str) -> str:\n"
            "    return f'hi {name}'\n"
        ),
        "tests/test_widget.py": "def helper() -> str:\n    return 'test'\n",
    })
    out = code("definition")("helper")
    assert out.startswith("pkg/widget.py:5\n")
    assert "def helper(name: str) -> str:" in out
    assert "return f'hi {name}'" in out

    method_out = code("definition")("Widget.render")
    assert method_out.startswith("pkg/widget.py:2\n")
    assert "def render(self, x: int) -> int:" in method_out

    test_out = code("definition")("helper", path="tests")
    assert test_out.startswith("tests/test_widget.py:1\n")

    missing = code("definition")("DoesNotExist")
    assert "No definition found for 'DoesNotExist'" in missing


def test_definition_guards_secrets_clips_long_lines_and_handles_closing_brace(rm, repo, monkeypatch):
    # 1. Sensitive file triggers _secrets_allowed
    make(repo, {".secrets/keys.py": "def api_key():\n    return 'supersecret'\n"})
    seen: list[str] = []
    monkeypatch.setattr(rm, "_secrets_allowed", lambda path: seen.append(path))
    code("definition")("api_key")
    assert seen == [".secrets/keys.py"]

    # 2. Long lines are clipped at MAX_LINE_CHARS
    long_body = "x" * (rm.MAX_LINE_CHARS + 50)
    make(repo, {"longline.py": f"def big():\n    return '{long_body}'\n"})
    out = code("definition")("big")
    assert "... (+" in out

    # 3. Non-Python block whose closing `}` lands on max_lines is NOT falsely marked truncated
    make(repo, {"app.js": "function greet() {\n  return 1;\n}\nfunction nextFn() {\n  return 2;\n}\n"})
    js_out = code("definition")("greet", max_lines=3)
    assert "function greet()" in js_out
    assert "}" in js_out
    assert "truncated" not in js_out
