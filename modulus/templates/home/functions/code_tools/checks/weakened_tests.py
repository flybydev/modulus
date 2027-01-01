# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tests a change took away or made check less, for the reviewer: found in the diff and compared by name, so a test that
only moved isn't among them.
"""

import ast
import io
import math
import re
import tokenize
from collections import Counter
from collections.abc import Iterable, Iterator
from typing import NamedTuple

from code_tools.git.change_since import is_test_file, untracked_files
from code_tools.state import baselines, run_program, workspace

# Patterns that weaken tests when removed from or added to a test file's diff since the baseline.
# Any match sends the change to the reviewer regardless of size (still capped by REVIEW_ROUNDS).
TEST_REMOVED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("removed assertion", re.compile(r"^\s*assert\b")),
    ("removed assertion", re.compile(r"self\.assert\w+\(")),
    ("removed assertion", re.compile(r"pytest\.raises")),
    ("removed assertion", re.compile(r"expect\(")),
    ("removed test", re.compile(r"^\s*(?:async\s+)?def\s+test_")),
    ("removed test", re.compile(r"\b(?:it|test)\s*\(")),
)
TEST_ADDED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("added skip/xfail", re.compile(r"pytest\.mark\.(?:skip|skipif|xfail)\b")),
    ("added skip/xfail", re.compile(r"\b(?:skipif|xfail)\b")),
    ("added skip/xfail", re.compile(r"pytest\.skip\(")),
    ("added skip/xfail", re.compile(r"unittest\.skip")),
    ("added skip/xfail", re.compile(r"\.(?:skip|only)\(")),
)

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _parametrize_case_count(source: str) -> int | None:
    """Total number of literal cases across @pytest.mark.parametrize decorators, or None on syntax error."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    total = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_param = (
            (isinstance(func, ast.Attribute) and func.attr == "parametrize")
            or (isinstance(func, ast.Name) and func.id == "parametrize")
        )
        if not is_param:
            continue
        argvalues = node.args[1] if len(node.args) >= 2 else None
        if argvalues is None:
            for kw in node.keywords:
                if kw.arg == "argvalues":
                    argvalues = kw.value
                    break
        if isinstance(argvalues, (ast.List, ast.Tuple, ast.Set)):
            total += len(argvalues.elts)
    return total


def _given(name: str, module: ast.Module) -> list[ast.expr]:
    """The values the module gives `name`, with `=` or `+=`."""
    return [one.value for one in module.body if isinstance(one, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and one.value
            and name in map(ast.unparse, one.targets if isinstance(one, ast.Assign) else [one.target])]


def _row_count(table: ast.expr, module: ast.Module) -> int:
    """How many rows a table has. ValueError when the source doesn't tell."""
    if isinstance(table, (ast.List, ast.Tuple, ast.Set)):
        return sum(_row_count(row.value, module) if isinstance(row, ast.Starred) else 1 for row in table.elts)
    if isinstance(table, ast.Name) and (given := _given(table.id, module)):
        return sum(_row_count(value, module) for value in given)
    if isinstance(table, ast.BinOp) and isinstance(table.op, ast.Add):
        return _row_count(table.left, module) + _row_count(table.right, module)
    if isinstance(table, ast.ListComp) and not any(loop.ifs for loop in table.generators):
        return math.prod(_row_count(loop.iter, module) for loop in table.generators)
    return len(ast.literal_eval(ast.unparse(table).removesuffix(".strip().splitlines()")).strip().splitlines())


def _rows_kept(table: ast.expr, before: ast.Module, after: ast.Module) -> bool:
    """Whether `after` still has every row of `table` in one list, and the values of the names in it."""
    if isinstance(table, ast.Name):
        return all(_rows_kept(value, before, after) for value in _given(table.id, before))
    if isinstance(table, (ast.List, ast.Tuple, ast.Set)):
        rows = Counter(map(ast.dump, table.elts))
        kept = any(rows <= Counter(map(ast.dump, node.elts)) for node in ast.walk(after)
                   if isinstance(node, (ast.List, ast.Tuple, ast.Set)))
    else:
        kept = ast.dump(table) in map(ast.dump, ast.walk(after))
    return kept and all(_rows_kept(node, before, after) for node in ast.walk(table) if isinstance(node, ast.Name))


def _made_loops(old: str, new: str) -> Iterator[tuple[ast.FunctionDef, int]]:
    """
    The parametrized tests of a file, as they were, that have a loop and an assertion now while every row is still in the
    file, with their number of cases. Whether the loop checks each row is for the reviewer to see.
    """
    try:
        before, after = ast.parse(old), ast.parse(new)
    except (SyntaxError, ValueError):
        return
    tests, now = ([one for one in ast.walk(tree) if isinstance(one, ast.FunctionDef)] for tree in (before, after))
    for test in tests:
        tables = [one.args[1] for one in test.decorator_list if isinstance(one, ast.Call) and len(one.args) > 1
                  and ast.unparse(one.func).endswith("parametrize")]
        same = [one for one in now if one.name == test.name]
        if not tables or len(same) != 1 or "parametrize" in "".join(map(ast.unparse, same[0].decorator_list)):
            continue
        has = {type(node) for node in ast.walk(same[0])}
        try:
            if ast.Assert in has and has & {ast.For, ast.comprehension} and all(_rows_kept(one, before, after) for one in tables):
                yield test, math.prod(_row_count(table, before) for table in tables)
        except (ValueError, SyntaxError, AttributeError, RecursionError):
            continue


def _table_in(line: str) -> tuple[str, Counter[tuple[str, str]]] | None:
    """
    An assertion that checks a table on one line, `assert [f(x) for x in (1, 2)] == ["a", "b"]`: what it says without its
    rows, and each row (what goes in, what's expected). None for any other line.
    """
    try:
        [statement] = ast.parse(line.strip()).body
    except (SyntaxError, ValueError):
        return None
    test = statement.test if isinstance(statement, ast.Assert) else None
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq):
        return None
    made, wanted = test.left, test.comparators[0]
    if not isinstance(made, ast.ListComp) or len(made.generators) != 1 or made.generators[0].ifs:
        return None
    given = made.generators[0].iter
    if not isinstance(given, (ast.List, ast.Tuple)) or not isinstance(wanted, ast.List) or len(given.elts) != len(wanted.elts):
        return None
    rows = Counter(zip(map(ast.dump, given.elts), map(ast.dump, wanted.elts)))
    given.elts, wanted.elts = [], []
    return ast.dump(statement).replace("List(ctx=Load())", "Tuple(ctx=Load())"), rows


def _only_longer(line: str, name: str) -> bool:
    """Whether test file `name` has a removed assertion again, over one line or several, with every row it had and more."""
    was = _table_in(line)
    if was is None:
        return False
    try:
        asserts = [node for node in ast.walk(ast.parse((workspace() / name).read_text(encoding="utf-8"))) if isinstance(node, ast.Assert)]
    except (OSError, SyntaxError, ValueError):
        return False
    return any((now := _table_in(ast.unparse(one))) is not None and now[0] == was[0] and was[1] <= now[1] for one in asserts)


def _code_lines(source: str) -> list[str] | None:
    """
    The lines of Python `source` without what only tells people something: comments, docstrings and other strings that are
    a statement of their own. Any code beside them stays. None when it doesn't parse.
    """
    lines = source.split("\n")
    try:
        prose = [(*token.start, *token.end) for token in tokenize.generate_tokens(io.StringIO(source).readline)
                 if token.type == tokenize.COMMENT]
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                said = node.value
                assert said.end_lineno is not None and said.end_col_offset is not None
                # ast counts columns in bytes
                start, end = (len(lines[line - 1].encode()[:column].decode())
                              for line, column in ((said.lineno, said.col_offset), (said.end_lineno, said.end_col_offset)))
                prose.append((said.lineno, start, said.end_lineno, end))
    except (SyntaxError, ValueError, IndexError, tokenize.TokenError):
        return None
    for first, start, last, end in prose:
        for number in range(first, last + 1):
            line = lines[number - 1]
            left, right = start if number == first else 0, end if number == last else len(line)
            lines[number - 1] = line[:left] + " " * (right - left) + line[right:]
    return lines


_PY_TEST = re.compile(r"^\s*(?:async\s+)?def\s+(test_\w*)")
_JS_TEST = re.compile(r"\b(?:it|test)\s*\(\s*([\"'`])(.+?)\1")


def _test_named(line: str) -> str | None:
    """The name of the test that starts on this line of code: a Python function's, or the title of a JavaScript one."""
    if found := _PY_TEST.match(line):
        return found[1]
    title = _JS_TEST.search(line)
    return title[2] if title else None


def _tests_in(name: str) -> Counter[str]:
    """
    The tests in a file of the workspace, by name. What pytest doesn't run isn't one: a function inside another function,
    under `if False`, or in a class that is neither called Test... nor made from another. None in a file that can't be read.
    """
    try:
        source = (workspace() / name).read_text(encoding="utf-8")
        tree = ast.parse(source) if name.endswith(".py") else None
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
        return Counter()
    if tree is None:
        lines = (line for line in re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL).splitlines()
                 if not line.lstrip().startswith("//"))
        return Counter(test for line in lines if (test := _test_named(line)))
    tests: Counter[str] = Counter()
    nodes: list[ast.AST] = [tree]
    while nodes:
        for node in ast.iter_child_nodes(nodes.pop()):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                tests[node.name] += node.name.startswith("test_")
            elif isinstance(node, ast.If) and (isinstance(node.test, ast.Constant) and not node.test.value
                                               or ast.unparse(node.test).endswith("TYPE_CHECKING")):
                nodes.append(ast.Module(body=node.orelse, type_ignores=[]))
            elif isinstance(node, (ast.stmt, ast.ExceptHandler)) and not (
                    isinstance(node, ast.ClassDef) and not node.name.startswith("Test") and not node.bases):
                nodes.append(node)
    return tests


def _settle_gone(findings: list[str], gone: list[tuple[int, str, str]], added: dict[str, Counter[str]]) -> None:
    """
    Compare the tests whose first line went (their place in `findings`, file and name) with the ones the change added, by
    name: one still in its file only has other arguments and isn't a finding, one added to another file was moved there,
    and its finding says so. Each added test accounts for one that went.
    """
    for name in sorted(set(untracked_files()) - set(baselines.get(workspace(), {}).get("untracked", []))):
        if is_test_file(name):
            added[name] = _tests_in(name)
    for name in added:
        added[name] &= _tests_in(name)
    settled: set[int] = set()
    for place, name, test in gone:
        if added.get(name, {}).get(test, 0) > 0:
            added[name][test] -= 1
            settled.add(place)
    for place, _, test in gone:
        to = next((other for other, tests in added.items() if tests[test] > 0), None) if place not in settled else None
        if to:
            added[to][test] -= 1
            findings[place] = (findings[place].replace(": removed test: ", ": moved test: ", 1)
                               + f" (a test with that name was added in {to})")
    findings[:] = [finding for place, finding in enumerate(findings) if place not in settled]


class _Line(NamedTuple):
    """A line of a test file in a diff: whether it went ("-"), came ("+") or stayed (" "), and its file and number before and now."""
    mark: str
    text: str
    old_file: str | None
    old_number: int
    file: str
    number: int


def _test_lines(diff: str) -> Iterator[_Line | str]:
    """The lines of the test files in a diff, and the finding for each test file that was renamed."""
    file = old_file = rename_from = None
    old_number = number = 0
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            file = old_file = rename_from = None
        elif line.startswith("rename from "):
            rename_from = line[12:]
        elif line.startswith("rename to "):
            if rename_from and is_test_file(rename_from):
                yield f"{rename_from}: renamed test file to {line[10:]}"
        elif line.startswith("--- a/"):
            old_file = line[6:]
        elif line.startswith("+++ b/"):
            file = line[6:]
        elif line.startswith("+++ /dev/null"):
            file = old_file
        elif line.startswith("@@ "):
            if header := _HUNK_HEADER.match(line):
                old_number, number = int(header[1]), int(header[2])
        elif file and is_test_file(file) and line.startswith(("-", "+", " ")) and not line.startswith(("---", "+++")):
            yield _Line(line[0], line[1:], old_file, old_number, file, number)
            old_number += line[0] != "+"
            number += line[0] != "-"


class _TestFiles:
    """The changed test files, as they were at the baseline and as they are now."""

    def __init__(self) -> None:
        self._snapshot = baselines.get(workspace(), {}).get("snapshot")
        self._before: dict[str, str | None] = {}
        self._code: dict[tuple[str, bool], tuple[list[str], list[str]] | None] = {}
        self._loops: dict[str, list[tuple[ast.FunctionDef, int]]] = {}

    def before(self, name: str) -> str | None:
        """A file's text at the baseline, or None when it wasn't there."""
        if name not in self._before:
            got, source = run_program(["git", "show", f"{self._snapshot}:{name}"], 10)
            self._before[name] = source if got == 0 else None
        return self._before[name]

    def both(self, name: str) -> tuple[str, str] | None:
        """A Python file's text at the baseline and now, or None when it's in only one of them."""
        now = workspace() / name
        if not name.endswith(".py") or not now.is_file() or (before := self.before(name)) is None:
            return None
        return before, now.read_text(encoding="utf-8", errors="replace")

    def loops(self, name: str) -> list[tuple[ast.FunctionDef, int]]:
        """The parametrized tests of a file that are loops now (see _made_loops)."""
        if name not in self._loops:
            self._loops[name] = [*_made_loops(*both)] if (both := self.both(name)) else []
        return self._loops[name]

    def as_code(self, line: _Line, before: bool) -> str:
        """A line as it was `before` or is now, without what's a comment or in a docstring there."""
        name, number = (line.old_file, line.old_number) if before else (line.file, line.number)
        if name is None or not name.endswith(".py"):
            return "" if line.text.lstrip().startswith("//") else line.text
        if (name, before) not in self._code:
            try:
                source = self.before(name) if before else (workspace() / name).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                source = None
            without = _code_lines(source) if source is not None else None
            self._code[name, before] = (source.split("\n"), without) if source is not None and without is not None else None
        whole, without = self._code[name, before] or ([], [])
        # Only when it's surely that line: else it counts as it is
        return without[number - 1] if 0 < number <= len(whole) and whole[number - 1] == line.text else line.text


def _labelled(code: str, patterns: tuple[tuple[str, re.Pattern[str]], ...]) -> str | None:
    return next((label for label, pattern in patterns if pattern.search(code)), None)


def _weaker_lines(lines: Iterable[_Line | str], files: _TestFiles) -> list[str]:
    """
    The assertions and tests that went and the skips that came. Comments and docstrings aren't tests: an assertion made into
    one is a removed assertion, also when its own line stayed as it was, between new quotes.
    """
    findings: list[str] = []
    # Tests whose first line went, by name: (place in findings, file, name). Whether the test did is known at the end
    gone: list[tuple[int, str, str]] = []
    added: dict[str, Counter[str]] = {}
    # The assertions that went, as (finding, file, code)
    asserted: list[tuple[str, str, str]] = []

    def went(line: _Line, number: int, label: str, code: str) -> None:
        if label == "removed test" and (test := _test_named(code)):
            gone.append((len(findings), line.file, test))
        findings.append(f"{line.file}:{number}: {label}: {line.text.strip()}")
        if label == "removed assertion":
            asserted.append((findings[-1], line.file, code))

    for line in lines:
        if isinstance(line, str):
            findings.append(line)
        elif line.mark == "-":
            code = files.as_code(line, before=True)
            # In a test that became a loop only the `def` line counts, which is compared by name
            if (label := _labelled(code, TEST_REMOVED_PATTERNS)) and not any(
                    test.decorator_list[0].lineno <= line.old_number <= (test.end_lineno or 0)
                    and line.old_number != test.lineno for test, _ in files.loops(line.file)):
                went(line, line.old_number, label, code)
        elif line.mark == "+":
            code = files.as_code(line, before=False)
            if test := _test_named(code):
                added.setdefault(line.file, Counter())[test] += 1
            if label := _labelled(code, TEST_ADDED_PATTERNS):
                findings.append(f"{line.file}:{line.number}: {label}: {line.text.strip()}")
        elif label := _labelled(line.text, TEST_REMOVED_PATTERNS):
            code = files.as_code(line, before=True)
            if code.strip() and not files.as_code(line, before=False).strip():
                went(line, line.number, label, code)
    if gone:
        _settle_gone(findings, gone, added)
    longer = {finding for finding, name, code in asserted if _only_longer(code, name)}
    return [finding for finding in findings if finding not in longer]


def _fewer_cases(name: str, files: _TestFiles) -> tuple[list[str], int]:
    """What a file's parametrized tests lost, and how many fewer cases it has because some became loops."""
    both = files.both(name)
    if both is None:
        return [], 0
    before, now = map(_parametrize_case_count, both)
    findings, in_loops = [], 0
    for test, cases in files.loops(name):
        findings.append(f"{name}: {test.name}: {cases} cases became a loop, every row is still in the file: "
                        "see that each is still checked")
        in_loops += cases - 1
        before = (before or 0) - (_parametrize_case_count("\n".join(map(ast.unparse, test.decorator_list))) or 0)
    if before is not None and now is not None and now < before:
        findings.append(f"{name}: shrunk @pytest.mark.parametrize ({now} vs {before} cases)")
    return findings, in_loops


def find_weakening(diff_command: str | None, before_count: int | None, after_count: int | None) -> list[str]:
    """
    What the diff since the baseline takes from the tests: assertions and tests removed, skips added, test files renamed,
    parametrized tests with fewer cases, and fewer tests collected than the `before_count` of the baseline.
    """
    files, lines = _TestFiles(), []
    if diff_command:
        # With every line of the files, for the ones that stayed but are in a string now
        diff = run_program(["git", "-c", "core.quotePath=false", *diff_command.split()[1:], "-U1000000"], 60)[1]
        lines = [*_test_lines(diff)]
    findings, in_loops = _weaker_lines(lines, files), 0
    for name in sorted({line.file for line in lines if isinstance(line, _Line)}):
        fewer, looped = _fewer_cases(name, files)
        findings += fewer
        in_loops += looped
    if before_count is not None and after_count is not None and after_count < before_count - in_loops:
        findings.append(f"fewer tests collected than at baseline ({after_count} vs {before_count})")
    return findings
