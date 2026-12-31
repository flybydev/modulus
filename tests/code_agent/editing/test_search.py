# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The coder's search finds the same with ripgrep, git and Python, and never says "No matches" when it couldn't look."""
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.agent.with_results import RESTATED_NOTE, _asked
from modulus.core.resources.llm.claude_code_llm import _fit
from modulus.core.resources.llm.messages import Message
from modulus.terminal.sessions.reporting import ON_THE_WAY_CHARS
from tests.support.paths import ROOT

FILES = {
    "app.py": "import os\n\ndef  after_edit(path):\n    return path  # foo.bar\n\nclass Edit:\n    after = 'the end'\n",
    "pkg/deep/tool.py": "def after_run():\n    total = 42\n    say('caf\u00e9 cr\u00e8me')\n",
    "pkg/agent.toml": "name = \"after_edit\"\nprompt = \"foo\"\n",
    "pkg/coder.prompt": "Call after_edit when done.\nfoo\n",
    "web/[id]/page.tsx": "export const foo = 1\n",
    "web/i/page.ts": "export const foo = 2\n",
    "web/[user-id]/view.jsx": "export const bar = 3\n",
    "win.txt": "one foo\r\n\r\ntwo\r\n",
    "\u00fcber.md": "foo here\n",
    ".hidden/notes.md": "foo in a hidden folder\n",
    "form.txt": "a\fb\nfoo after a form feed\n",
    ".env": "SECRET_foo=1\n",
    "pkg/server.key": "SECRET_foo=2\n",
    "pkg/secrets.toml": "SECRET_foo = 3\n",
    "built/out.py": "foo = 'ignored'\n",
}
SECRETS = {".env", "pkg/server.key", "pkg/secrets.toml"}
WAYS = ["rg", "git", "git without -P", "python"]


@pytest.fixture
def tools(repo):
    for name, text in FILES.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(text.encode())
    (repo / "blob.bin").write_bytes(b"\0\1foo\n")
    (repo / "latin.txt").write_bytes(b"caf\xe9 foo\n")
    (repo / ".gitignore").write_text("built/\n")
    load_function(f"{HOME_TEMPLATE}/functions/code.search")
    return importlib.import_module("code_tools.editing.files")


@pytest.fixture(params=WAYS)
def way(request, tools, monkeypatch):
    """One of the ways to search, the others out of reach (but Python, which the programs leave some patterns to)."""
    way, real, which = request.param, tools._run, shutil.which
    if way == "rg" and not which("rg"):
        pytest.skip("ripgrep isn't installed")
    monkeypatch.setattr(tools.shutil, "which", lambda name: which(name) if name != "rg" or way == "rg" else None)

    def run(args, *rest, **options):
        if "grep" in args and way == "git without -P":
            return 128, "fatal: cannot use Perl-compatible regexes when not compiled with USE_LIBPCRE\n"
        return real(args, *rest, **options)
    monkeypatch.setattr(tools, "_run", run)
    if way == "python":
        monkeypatch.setattr(tools, "_program_search", lambda *args: None)
    return way


def search(*args, **options):
    return load_function(f"{HOME_TEMPLATE}/functions/code.search")(*args, **options)


def found(*args, **options):
    out = search(*args, output_mode="files", **options)
    return set() if out == "No matches." else set(out.splitlines())


def lines_in(out):
    """What a search's result says, by its format alone: (path, number, ":" for a match or "-" for context, text)."""
    rows, name, above = [], "", ""
    for line in out.split("\n"):
        if above == "":
            name = line
        elif row := re.fullmatch(r"(\d+)([:-])(.*)", line, re.DOTALL):
            rows.append((name, int(row[1]), row[2], row[3]))
        else:
            assert line in ("", "--") or line.startswith("["), f"{line!r} is no part of the format"
        above = line
    return rows


PATTERNS = [
    (r"def\s+after_edit", {}, ["app.py:3"]),
    (r"def\s+after_\w+", {}, ["app.py:3", "pkg/deep/tool.py:1"]),
    (r"\bafter\b", {}, ["app.py:7", "form.txt:2"]),
    (r"(total|foo) = \d+$", {}, ["pkg/deep/tool.py:2", "web/[id]/page.tsx:1", "web/i/page.ts:1"]),
    (r"(?<!\w)foo\.bar", {}, ["app.py:4"]),
    (r"(?P<l>t)o\w*\1?al", {}, ["pkg/deep/tool.py:2"]),
    (r"caf\w cr", {}, ["pkg/deep/tool.py:3"]),
    ("CAF\u00c9", {"ignore_case": True}, ["pkg/deep/tool.py:3"]),
    (r"(?i)CLASS edit", {}, ["app.py:6"]),
    (r"[[:digit:]]{2}", {}, ["pkg/deep/tool.py:2"]),
    (r"\Aclass", {}, ["app.py:6"]),
    # At the edge of a line in the middle of a file, where git sees a newline next to it
    (r"import os\Z", {}, ["app.py:1"]),
    (r"import os(?!\s)", {}, ["app.py:1"]),
    (r"(?<!\s)class Edit", {}, ["app.py:6"]),
    (r"import os(?=$|x)", {}, ["app.py:1"]),
    (r"(?<=^)class Edit", {}, ["app.py:6"]),
    (r"import os(?![^x])", {}, ["app.py:1"]),
    (r"import os\b(?!\W)", {}, ["app.py:1"]),
    (r"class Edit:\s*+$", {}, ["app.py:6"]),
    (r"class Edit(?>\W*)$", {}, ["app.py:6"]),
    (r"(?-m:^class) Edit", {}, ["app.py:6"]),
    (r"to{,2}tal", {}, ["pkg/deep/tool.py:2"]),
    (r"one foo$", {}, ["win.txt:1"]),
    (r"^$", {"path": "win.txt"}, ["win.txt:2"]),
    (r"two\r$", {}, ["win.txt:3"]),
    (r"^(foo here|foo after)", {}, ["form.txt:2", "\u00fcber.md:1"]),
    (r"SECRET_\w+", {}, []),
    (r"nowhere\b", {}, []),
]


def test_a_pattern_means_the_same_in_every_way(way):
    wrong = []
    for pattern, options, lines in PATTERNS:
        try:
            out = search(pattern, **options)
            got = [f"{name}:{n}" for name, n, _, _ in lines_in(out)]
        except Exception as e:
            got = repr(e)
        if got != lines:
            wrong.append(f"{pattern!r} {options}: {got}, expected {lines}")
    assert not wrong, f"wrong with {way}:\n" + "\n".join(wrong)


PLAIN = {"app.py", "pkg/agent.toml", "pkg/coder.prompt", "web/[id]/page.tsx", "web/i/page.ts", "win.txt", "\u00fcber.md",
         ".hidden/notes.md", "form.txt", "latin.txt"}


GLOBS = [
    ("", ".", PLAIN),
    ("*.{toml,prompt}", ".", {"pkg/agent.toml", "pkg/coder.prompt"}),
    ("*.{ts,ts{x,y}}", ".", {"web/[id]/page.tsx", "web/i/page.ts"}),
    ("*.toml", ".", {"pkg/agent.toml"}),
    ("**/*.toml", ".", {"pkg/agent.toml"}),
    ("pkg/*.toml", ".", {"pkg/agent.toml"}),
    ("./pkg/**", ".", {"pkg/agent.toml", "pkg/coder.prompt"}),
    ("pkg/", ".", {"pkg/agent.toml", "pkg/coder.prompt"}),
    ("{pkg,web}/**/*.{toml,ts}", ".", {"pkg/agent.toml", "web/i/page.ts"}),
    ("web/[id]/*", ".", {"web/[id]/page.tsx", "web/i/page.ts"}),
    ("*.t[!o]*", "web", {"web/[id]/page.tsx", "web/i/page.ts"}),
    ("*.tsx", "web/[id]", {"web/[id]/page.tsx"}),
    ("pkg/*.toml", "pkg", set()),
    ("p?ge.ts", ".", {"web/i/page.ts"}),
    ("pkg", ".", set()),
    ("*.py", "built", {"built/out.py"}),
]


def test_a_glob_means_the_same_in_every_way(way):
    wrong = []
    for glob, path, files in GLOBS:
        try:
            got = found("foo", path=path, glob=glob)
        except Exception as e:
            got = repr(e)
        if got != files:
            wrong.append(f"{glob!r} in {path}: {got}, expected {files}")
    assert not wrong, f"wrong with {way}:\n" + "\n".join(wrong)


SECRET_GLOBS = [(glob, path) for path in (".", "pkg") for glob in (
    "", "*", "**", "**/*", ".env", ".*", "*.key", "*.{key,env}", "{.env,pkg/*.key}", "pkg/*", "pkg/", "**/secrets.toml",
    "[.]env", "!*.py", "./.env")]


def test_no_glob_brings_in_what_may_hold_secrets(way):
    wrong = []
    for glob, path in SECRET_GLOBS:
        try:
            secrets = found("SECRET_foo", path=path, glob=glob) & SECRETS
            out = search("foo|SECRET", path=path, glob=glob, context=3)
        except Exception as e:
            wrong.append(f"{glob!r} in {path}: {e!r}")
            continue
        if secrets or "SECRET" in out:
            wrong.append(f"{glob!r} in {path}: found {secrets or 'none of the files'}, and with context:\n{out}")
    assert not wrong, f"no secret should come out with {way}:\n" + "\n".join(wrong)


def test_secrets_stay_out_of_links_ignored_folders_and_other_repositories(way, repo):
    (repo / ".gitattributes").write_text("*.key -diff\n")       # git says of these only that they match
    (repo / "link.txt").symlink_to(repo / ".env")
    (repo / "linked").symlink_to(repo / "pkg")
    for folder in ("built", "clone", "built/clone"):
        (repo / folder).mkdir(exist_ok=True)
        if "clone" in folder:
            subprocess.run(["git", "init", "-q"], cwd=repo / folder, check=True)
        for name in (".env", "my.key", "plain.txt"):
            (repo / folder / name).write_text("SECRET = 1\n" if name != "plain.txt" else "plain\n")
        (repo / folder / "link.txt").symlink_to(repo / folder / ".env")
    wrong = []
    for glob in ("", "*", "*.{env,key,txt}", "**/.env"):
        for path in (".", "pkg", "linked", "built", "clone", "built/clone"):
            try:
                out = search("SECRET|plain", path=path, glob=glob, context=2)
            except Exception as e:
                out = f"SECRET not looked for: {e!r}"
            if "SECRET" in out:
                wrong.append(f"{glob!r} in {path}:\n{out}")
    assert not wrong, f"no secret should come out with {way}:\n" + "\n".join(wrong)
    assert found("plain", path="built", glob="*.txt") == {"built/plain.txt", "built/clone/plain.txt"}
    assert found("def after", path="linked") in ({"pkg/deep/tool.py"}, {"linked/deep/tool.py"})


def test_a_line_that_looks_like_a_notice_counts_once(way, repo):
    (repo / "log.txt").write_text("foo binary file matches (found x)\nBinary file foo matches\n")
    (repo / "undiffed.txt").write_text("foo\n")
    (repo / ".gitattributes").write_text("undiffed.txt -diff\n")
    assert search("foo", glob="{log,undiffed}.txt", output_mode="count") == "log.txt:2\nundiffed.txt:1"


def test_git_answers_an_ordinary_search_itself(tools, monkeypatch):
    """Without this, a git command that always fails would only show as a slow search."""
    git = subprocess.run(["git", "grep", "--no-index", "-P", "-q", r"foo\b", "app.py"], cwd=tools.workspace(),
                         capture_output=True)
    if git.returncode:
        pytest.skip("this git has no -P")
    monkeypatch.setattr(tools.shutil, "which", lambda name: None)
    monkeypatch.setattr(tools, "_python_search", lambda *args: pytest.fail("the Python search was used"))
    assert found(r"after_\w+", glob="*.{py,toml}") == {"app.py", "pkg/deep/tool.py", "pkg/agent.toml"}
    assert found(r"nowhere\b") == set()


def test_a_folder_name_in_brackets_that_isnt_a_set_is_taken_as_written(way):
    assert found("bar =", glob="web/[user-id]/*.jsx") == {"web/[user-id]/view.jsx"}
    assert found("bar =", path="web/[user-id]", glob="*.jsx") == {"web/[user-id]/view.jsx"}


def test_context_and_counts_look_the_same_in_every_way(way):
    assert search("foo", path="pkg", context=1) == (
        "pkg/agent.toml\n1-name = \"after_edit\"\n2:prompt = \"foo\"\n\n"
        "pkg/coder.prompt\n1-Call after_edit when done.\n2:foo")
    assert search("e", path="win.txt", output_mode="count") == "win.txt:1"


NAMES = st.lists(st.text("a3:- ", min_size=1, max_size=4), min_size=1, max_size=2).map("/".join)
TEXTS = st.one_of(st.text("x3:-[ \f", max_size=6), st.sampled_from(["--", "3:a", "3-a", "[... 2 more"]))


@given(files=st.dictionaries(NAMES, st.lists(st.tuples(st.booleans(), TEXTS), min_size=1, max_size=9), max_size=4),
       context=st.integers(0, 2))
def test_every_line_found_can_be_told_from_the_result(files, context):
    load_function(f"{HOME_TEMPLATE}/functions/code.search")
    tools = importlib.import_module("code_tools.editing.files")
    hits = {name: found for name, lines in files.items()
            if (found := [(n, text) for n, (matches, text) in enumerate(lines, 1) if matches])}
    with mock.patch.object(tools, "workspace", lambda: Path("/w")), \
            mock.patch.object(tools, "_text_lines", lambda file: [text for _, text in files[file.as_posix()[3:]]]):
        out = "\n".join(tools._by_file(hits, context))
    rows = lines_in(out)
    assert [(name, n, text) for name, n, mark, text in rows if mark == ":"] == [
        (name, n, text) for name, found in hits.items() for n, text in found]
    assert [(name, n, text) for name, n, mark, text in rows if mark == "-"] == [
        (name, n, text) for name in hits for n, (matches, text) in enumerate(files[name], 1)
        if not matches and any(abs(n - at) <= context for at, _ in hits[name])]
    gaps = sum(a[0] == b[0] and a[1] + 1 != b[1] for a, b in zip(rows, rows[1:], strict=False))
    # A file may be called -- too
    assert out.split("\n").count("--") == (gaps if context else 0) + ("--" in hits)


@pytest.mark.parametrize("files, lines, width", [(1, 250, 5), (250, 1, 5), (3, 60, 390)])
def test_a_long_result_names_the_file_of_every_line_and_counts_the_rest(tools, repo, files, lines, width):
    for n in range(files):
        (repo / f"many{n:03}.txt").write_text(f"{'y' * width}\n" * lines)
    out = search("yyy", glob="many*")
    rows = lines_in(out)
    assert all(re.fullmatch(r"many\d+\.txt", name) and text == "y" * width for name, _, _, text in rows)
    left = re.search(r"\n\[\.\.\. (\d+) more line\(s\) in (\d+) file\(s\)", out)
    assert left and len(rows) + int(left[1]) == files * lines and int(left[2]) >= files - len({row[0] for row in rows})
    # A worker's questions may come after it, or the request given again (with_results.py), but never both at one step
    again = RESTATED_NOTE.format(asked=_asked([Message(role="user", content="q" * 100_000)]))
    for whole in (out + "\n\n" + "q" * ON_THE_WAY_CHARS, out + again):
        assert _fit(whole) == whole, "Claude Code would be shown it without its middle, and so lines without their file"


def test_a_repository_in_the_workspace_is_searched_when_its_named(way, repo):
    for folder in ("clone", "built/clone"):
        (repo / folder).mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo / folder, check=True)
        (repo / folder / "x.py").write_text("inner = 1\n")
    assert found("inner", path="clone") == {"clone/x.py"}
    assert found("inner", path="built") == {"built/clone/x.py"}


def test_a_search_that_failed_isnt_no_matches(tools, monkeypatch):
    monkeypatch.setattr(tools.shutil, "which", lambda name: f"/bin/{name}")
    timed_out = (1, "Command '['rg']' timed out after 60 seconds")
    monkeypatch.setattr(tools, "_is_git", lambda: True)
    real = tools._run
    monkeypatch.setattr(tools, "_run", lambda args, *rest, **options: timed_out)
    with pytest.raises(ValueError, match="over 60 seconds"):
        search("foo")
    # An error of both programs leaves it to Python
    monkeypatch.setattr(tools, "_run", lambda args, *rest, **options: (2, "error: broken\n") if args[0] == "rg" or
                        "grep" in args else real(args, *rest, **options))
    assert found("foo", glob="*.toml") == {"pkg/agent.toml"}
    monkeypatch.setattr(tools, "SEARCH_SECONDS", -1)
    with pytest.raises(ValueError, match="narrow the path"):
        search("foo")


# In a process of its own, which can be ended: nothing in this one could stop such a match
SLOW_SEARCH = """
import importlib, json, sys, threading
from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function

search = load_function(f"{HOME_TEMPLATE}/functions/code.search")
tools = importlib.import_module("code_tools.editing.files")
matcher = importlib.import_module("code_tools.editing.line_matcher")
assert matcher.SLOW_SECONDS <= 10
matcher.SLOW_SECONDS = 2      # the time is always waited out: only a line that takes years gets there
real, which = tools._run, tools.shutil.which

def run(pattern, printed):
    if printed:
        tools.shutil.which = lambda name: f"/bin/{name}"
        tools._run = lambda args, *rest, **more: (0, printed.replace("|", chr(0))) if args[0] == "rg" else real(args, *rest, **more)
    else:
        tools.shutil.which, tools._run = which, real
    try:
        said = search(pattern)
    except ValueError as e:
        said = f"error: {e}"
    print(json.dumps(said), flush=True)

for case in json.loads(sys.argv[1]):
    thread = threading.Thread(target=run, args=case)
    thread.start()
    thread.join()
"""


def test_a_pattern_that_takes_too_long_on_a_line_is_stopped_and_named(repo):
    cases = {
        "nested repeats": (r"(?<!\w)(a+)+$", ""),
        "many repeats": (r"(?<!\w)a*a*a*a*a*a*a*a*a*a*c", ""),
        # ripgrep finds the line at once, and Python looks at it again
        "a line ripgrep found": (r"(a+)+b", f"./slow.txt|1:{'a' * 60}! ab\n"),
    }
    (repo / "slow.txt").write_text(f"{'a' * 60}! ab\n")
    try:
        done = subprocess.run([sys.executable, "-c", SLOW_SEARCH, json.dumps(list(cases.values()))], capture_output=True,
                              text=True, timeout=60, env={**os.environ, "PYTHONPATH": str(ROOT)})
        said, errors = done.stdout, done.stderr
    except subprocess.TimeoutExpired as e:
        said, errors = (e.stdout or b"").decode(), "the case after these never ended"
    answers = dict(zip(cases, map(json.loads, said.splitlines()), strict=False))
    wrong = {name: answers.get(name) for name in cases if not (
        (answers.get(name) or "").startswith("error: the pattern takes too long") and "slow.txt" in answers[name])}
    assert not wrong, errors


LONG = "x" * 5000


@pytest.mark.parametrize("pattern, lines", [
    (r"(\w+ )+a end", ["1", "3"]),
    (r"\w+\s+\w+\s+end", ["1", "3"]),
    (r"end\r$", ["3"]),
])
def test_long_lines_are_matched_as_short_ones_are(tools, repo, monkeypatch, pattern, lines):
    """Those matched in the other process keep their numbers and their place among the others."""
    monkeypatch.setattr(tools, "_program_search", lambda *args: None)
    (repo / "long.txt").write_bytes(f"{LONG} a end\n{LONG}!\nshort a end\r\n".encode())
    matcher = importlib.import_module("code_tools.editing.line_matcher")
    started, real = [], matcher.subprocess.Popen
    monkeypatch.setattr(matcher.subprocess, "Popen", lambda *args, **options: started.append(real(*args, **options)) or started[-1])
    out = search(pattern, path="long.txt")
    assert [str(n) for _, n, _, _ in lines_in(out)] == lines
    assert len(started) == (0 if pattern.startswith("end") else 1)
    assert all(process.returncode is not None for process in started)


@pytest.mark.parametrize("pattern", ["load_function", r"def \w+\(", r"^class \w+:", r"\bafter\b", "TODO|FIXME", r"import .*"])
def test_usual_patterns_and_lines_start_no_process(tools, pattern):
    matcher = importlib.import_module("code_tools.editing.line_matcher")
    assert matcher.quick_length(tools.re.compile(pattern)) >= 200


def test_ripgreps_output_is_read_without_the_program(tools, monkeypatch):
    out = ("./win.txt\x001:one foo\r\n./pkg/server.key\x001:SECRET_foo=2\n./built/out.py\x001:foo = 'ignored'\n"
           "./blob.bin: binary file matches (found \"\\0\" byte around offset 0)\n")
    real = tools._run
    monkeypatch.setattr(tools.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(tools, "_run", lambda args, *rest, **options: (0, out) if args[0] == "rg" else
                        real(args, *rest, **options))
    assert search("foo") == "win.txt\n1:one foo"


def test_a_file_that_cant_be_read_is_named(way, repo):
    closed = repo / "closed.py"
    closed.write_text("foo\n")
    closed.chmod(0)
    try:
        closed.read_bytes()
    except PermissionError:
        assert search("nowhere") == "No matches.\n[not searched: closed.py (Permission denied)]"
    else:
        pytest.skip("this user can read every file")
    finally:
        closed.chmod(0o600)


def test_a_file_that_isnt_text_and_gits_own_folder_are_refused(way):
    for path, why in (("blob.bin", "isn't a text file"), (".git", "git's own folder")):
        with pytest.raises(ValueError, match=why):
            search("foo", path=path)


def test_list_files_takes_the_same_globs(tools):
    list_files = load_function(f"{HOME_TEMPLATE}/functions/code.list_files")
    assert list_files("pkg/*.{toml,prompt}").splitlines() == ["pkg/agent.toml", "pkg/coder.prompt", "pkg/secrets.toml"]
    assert list_files("\u00fc*.md") == "\u00fcber.md"
    assert list_files("web/[id]/*.tsx") == "web/[id]/page.tsx"
    assert list_files("web/[user-id]/*.jsx") == "web/[user-id]/view.jsx"
