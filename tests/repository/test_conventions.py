# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Repository convention checks enforced as tests instead of prose in AGENTS.md.

Each test fails with one sentence naming the file, the line and the fix, matching
the style of `modulus verify`.
"""

import ast
import re
import socket
import subprocess
import sys
from functools import cache
from pathlib import Path

import pytest
from code_tools.environment import GUIDE_CHARS

from tests.support.paths import ROOT, TESTS

HASH_HEADER = [
    "# This Source Code Form is subject to the terms of the Mozilla Public",
    "# License, v. 2.0. If a copy of the MPL was not distributed with this",
    "# file, You can obtain one at https://mozilla.org/MPL/2.0/.",
]
JS_BLOCK_HEADER = [
    "/* This Source Code Form is subject to the terms of the Mozilla Public",
    " * License, v. 2.0. If a copy of the MPL was not distributed with this",
    " * file, You can obtain one at https://mozilla.org/MPL/2.0/. */",
]
JS_LINE_HEADER = [
    "// This Source Code Form is subject to the terms of the Mozilla Public",
    "// License, v. 2.0. If a copy of the MPL was not distributed with this",
    "// file, You can obtain one at https://mozilla.org/MPL/2.0/.",
]

# Files that legitimately do not carry the MPL 2.0 header.
LICENSE_ALLOWLIST: dict[str, str] = {
    "modulus/__init__.py": "empty package marker",
    "modulus/core/__init__.py": "empty package marker",
    "modulus/core/resources/__init__.py": "empty package marker",
    "modulus/editor/__init__.py": "empty package marker",
    "tests/__init__.py": "empty package marker",
}

# Paths allowed to contain emoji characters (e.g. third-party skills or emoji test fixtures).
EMOJI_ALLOWLIST_PREFIXES: tuple[tuple[str, str], ...] = (
    (".modulus/skills/", "third-party installed skills"),
)

# U+1F000..U+1FAFF, the emoji variation selector, and the code points in U+2600..U+27BF and
# U+2B00..U+2BFF that have Emoji_Presentation=Yes (so TUI glyphs like ✓, ✗, ✕, ✻, ❯, ⚠, arrows
# and box-drawing characters are not flagged).
EMOJI = re.compile("[\U0001F000-\U0001FAFF\uFE0F" + "".join(map(chr, (
    0x2614, 0x2615, 0x2648, 0x2649, 0x264A, 0x264B, 0x264C, 0x264D, 0x264E,
    0x264F, 0x2650, 0x2651, 0x2652, 0x2653, 0x267F, 0x2693, 0x26A1, 0x26AA,
    0x26AB, 0x26BD, 0x26BE, 0x26C4, 0x26C5, 0x26CE, 0x26D4, 0x26EA, 0x26F2,
    0x26F3, 0x26F5, 0x26FA, 0x26FD, 0x2705, 0x270A, 0x270B, 0x2728, 0x274C,
    0x274E, 0x2753, 0x2754, 0x2755, 0x2757, 0x2795, 0x2796, 0x2797, 0x27B0,
    0x27BF, 0x2B1B, 0x2B1C, 0x2B50, 0x2B55,
))) + "]")

# Existing TOML writers outside modulus/editor/document.py.
TOML_WRITE_ALLOWLIST: dict[str, str] = {
    "modulus/cli/commands/code.py": "scaffolds a new home modulus.toml on first run",
    "modulus/cli/commands/flow.py": "scaffolds a new home modulus.toml on first run",
    "modulus/cli/commands/init.py": "scaffolds a new project modulus.toml",
    "modulus/core/connections.py": "core can't import the editor; reads the file with tomlkit and changes one block, "
                                   "so comments and formatting stay (tests/core/test_connections.py)",
    "modulus/templates/home/functions/code_tools/approvals/saved_rules.py": "adds a rule to permissions.toml, whose tables the editor doesn't know",
}

# Reviewed print/logging/warn calls whose argument names contain a sensitive substring
# (such as `token`) but refer to non-secret values (such as LLM token counts).
SECRETS_LOG_ALLOWLIST: dict[tuple[str, str], str] = {
    ("modulus/core/resources/agent/model_call.py", "input_tokens"): "LLM input token count, not a secret",
}

SENSITIVE_SUBSTRINGS = ("api_key", "token", "secret", "password")
LOG_METHODS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical", "log"})


@cache
def _tracked_files() -> list[str]:
    """The files in git that are there, and the new ones in the source folders, which a change hasn't staged yet."""
    out = subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True)
    out += subprocess.check_output(["git", "ls-files", "--others", "--exclude-standard", "--",
                                    "modulus", "tests", "nodes", "docs"], cwd=ROOT, text=True)
    return [line for line in out.splitlines() if line and (ROOT / line).is_file()]


@cache
def _package_sources() -> dict[str, str]:
    """The text of each Python file under modulus/."""
    return {rel: (ROOT / rel).read_text(encoding="utf-8") for rel in _tracked_files()
            if rel.startswith("modulus/") and rel.endswith(".py")}


def _check_license_header(rel: str, text: str) -> str | None:
    lines = text.splitlines()
    if rel.endswith(".js"):
        if lines[:3] != JS_BLOCK_HEADER and lines[:3] != JS_LINE_HEADER:
            return (
                f"{rel}:1 is missing the MPL 2.0 license header: "
                "add the three-line MPL 2.0 comment block at the top of the file."
            )
        return None
    start = 1 if lines and lines[0].startswith("#!") else 0
    if lines[start:start + 3] != HASH_HEADER:
        return (
            f"{rel}:{start + 1} is missing the MPL 2.0 license header: "
            "add the three-line MPL 2.0 comment header at the top of the file."
        )
    return None


def _check_toml_writes(rel: str, src: str) -> list[str]:
    if "tomlkit" not in src and not ("write_text" in src and ".toml" in src):
        return []       # parsing every file takes seconds
    tree = ast.parse(src, filename=rel)
    problems: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Attribute) and fn.attr in ("dump", "dumps"):
            if isinstance(fn.value, ast.Name) and fn.value.id == "tomlkit":
                problems.append(
                    f"{rel}:{node.lineno} calls tomlkit.{fn.attr} directly: "
                    "route TOML writes through modulus/editor/document.py so comments and formatting survive."
                )
        elif isinstance(fn, ast.Attribute) and fn.attr == "write_text":
            seg = ast.get_source_segment(src, fn.value) or ""
            if ".toml" in seg:
                problems.append(
                    f"{rel}:{node.lineno} writes a .toml file via write_text(): "
                    "route TOML writes through modulus/editor/document.py so comments and formatting survive."
                )
    return problems


def _sensitive_names_in(node: ast.AST) -> list[str]:
    found: list[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            low = sub.id.lower()
            if any(k in low for k in SENSITIVE_SUBSTRINGS):
                found.append(sub.id)
        elif isinstance(sub, ast.Attribute):
            low = sub.attr.lower()
            if any(k in low for k in SENSITIVE_SUBSTRINGS):
                found.append(sub.attr)
    return found


def _check_secrets_logged(rel: str, src: str) -> list[str]:
    low = src.lower()
    if not any(k in low for k in SENSITIVE_SUBSTRINGS) or not re.search(r"\b(?:print|warn|logging|logger|log)\b", src):
        return []       # parsing every file takes seconds
    tree = ast.parse(src, filename=rel)
    problems: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        is_log = False
        if isinstance(fn, ast.Name) and fn.id in ("print", "warn"):
            is_log = True
        elif isinstance(fn, ast.Attribute) and fn.attr in LOG_METHODS:
            if isinstance(fn.value, ast.Name) and fn.value.id in ("logging", "logger", "log"):
                is_log = True
        if not is_log:
            continue
        hits: list[str] = []
        for arg in node.args:
            hits.extend(_sensitive_names_in(arg))
        for kw in node.keywords:
            hits.extend(_sensitive_names_in(kw.value))
        for name in sorted(set(hits)):
            if (rel, name) in SECRETS_LOG_ALLOWLIST:
                continue
            problems.append(
                f"{rel}:{node.lineno} logs or prints '{name}': "
                "scrub secrets before logging, or add a reviewed entry to SECRETS_LOG_ALLOWLIST."
            )
    return problems


def test_license_header():
    problems: list[str] = []
    for rel in _tracked_files():
        if rel in LICENSE_ALLOWLIST:
            continue
        is_py = rel.endswith(".py") and (
            rel.startswith("modulus/")
            or rel.startswith("tests/")
            or rel.startswith("scripts/")
            or rel.startswith("nodes/")
        )
        is_js = rel.endswith(".js") and (
            rel.startswith("modulus/editor/static/")
            or rel.startswith("modulus/core/serving/static/")
        )
        is_sh = rel.endswith(".sh")
        if not (is_py or is_js or is_sh):
            continue
        err = _check_license_header(rel, (ROOT / rel).read_text(encoding="utf-8", errors="replace"))
        if err:
            problems.append(err)
    assert not problems, "\n".join(problems)


def test_no_emojis():
    problems: list[str] = []
    for rel in _tracked_files():
        if any(rel.startswith(prefix) for prefix, _ in EMOJI_ALLOWLIST_PREFIXES):
            continue
        try:
            text = (ROOT / rel).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        hit = EMOJI.search(text)
        if hit is not None:
            lineno = text.count("\n", 0, hit.start()) + 1
            problems.append(
                f"{rel}:{lineno} contains emoji character U+{ord(hit[0]):04X}: "
                "remove the emoji (use plain text instead)."
            )
    assert not problems, "\n".join(problems)


def test_toml_writes_go_through_document():
    problems: list[str] = []
    for rel, src in _package_sources().items():
        if rel != "modulus/editor/document.py" and rel not in TOML_WRITE_ALLOWLIST:
            problems.extend(_check_toml_writes(rel, src))
    assert not problems, "\n".join(problems)


def test_no_secrets_logged():
    problems: list[str] = []
    for rel, src in _package_sources().items():
        problems.extend(_check_secrets_logged(rel, src))
    assert not problems, "\n".join(problems)


# Reviewed (importer_rel_path, imported_module) pairs allowed to cross a layer boundary.
IMPORT_BOUNDARY_ALLOWLIST: dict[tuple[str, str], str] = {
    ("modulus/core/resources/llm/anthropic_llm.py", "modulus.core.resources.tool"): "ToolSpec type for chat() tool declarations",
    ("modulus/core/resources/llm/gemini_llm.py", "modulus.core.resources.tool"): "ToolSpec type for chat() tool declarations",
    ("modulus/core/resources/llm/ollama_llm.py", "modulus.core.resources.tool"): "ToolSpec type for chat() tool declarations",
    ("modulus/core/resources/llm/openai_llm.py", "modulus.core.resources.tool"): "ToolSpec type for chat() tool declarations",
    ("modulus/core/resources/llm/vllm_llm.py", "modulus.core.resources.tool"): "ToolSpec type for chat() tool declarations",
}

# Third-party SDK top-level packages allowed per LLM adapter in modulus/core/resources/llm/.
_LLM_ADAPTER_SDKS: dict[str, frozenset[str]] = {
    "anthropic_llm.py": frozenset({"anthropic"}),
    # Runs the `claude` program: the standard library only
    "claude_code_llm.py": frozenset(),
    "gemini_llm.py": frozenset({"google"}),
    "ollama_llm.py": frozenset({"ollama", "httpx"}),
    "openai_llm.py": frozenset({"openai"}),
    "vllm_llm.py": frozenset({"openai"}),
}


def _extract_imports(rel: str, src: str) -> list[tuple[int, str]]:
    """Return (lineno, resolved_module) for every import in a file, including inside functions."""
    tree = ast.parse(src, filename=rel)
    pkg = rel.split("/")[:-1]
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                base = pkg[: len(pkg) - (node.level - 1)] if node.level - 1 <= len(pkg) else []
                if node.module:
                    target = ".".join(base + node.module.split("."))
                    found.append((node.lineno, target))
                else:
                    for alias in node.names:
                        if alias.name != "*":
                            found.append((node.lineno, ".".join(base + [alias.name])))
            elif node.module:
                found.append((node.lineno, node.module))
                # Also check `from modulus import cli` / `from modulus.core import build`.
                if node.module in ("modulus", "modulus.core", "modulus.core.resources"):
                    for alias in node.names:
                        if alias.name != "*":
                            found.append((node.lineno, f"{node.module}.{alias.name}"))
    return found


def _matches_prefix(mod: str, prefix: str) -> bool:
    return mod == prefix or mod.startswith(prefix + ".")


def _check_import_boundaries(rel: str, src: str) -> list[str]:
    problems: list[str] = []
    for lineno, mod in _extract_imports(rel, src):
        if (rel, mod) in IMPORT_BOUNDARY_ALLOWLIST:
            continue

        # 1. modulus/core/models/ cannot import resources, build, cli, editor, or terminal.
        if rel.startswith("modulus/core/models/"):
            for forbidden in (
                "modulus.core.resources",
                "modulus.core.build",
                "modulus.cli",
                "modulus.editor",
                "modulus.terminal",
            ):
                if _matches_prefix(mod, forbidden):
                    problems.append(
                        f"{rel}:{lineno} imports '{mod}': "
                        "modulus/core/models/ must not import from resources, build, cli, editor, or terminal."
                    )

        # 2. Nothing under modulus/core/ imports modulus.cli, modulus.editor or modulus.terminal.
        if rel.startswith("modulus/core/"):
            for forbidden in ("modulus.cli", "modulus.editor", "modulus.terminal"):
                if _matches_prefix(mod, forbidden):
                    problems.append(
                        f"{rel}:{lineno} imports '{mod}': "
                        "modulus/core/ must not import from modulus.cli, modulus.editor or modulus.terminal."
                    )

        # 3. Nothing outside modulus/templates/ imports from modulus.templates.
        if not rel.startswith("modulus/templates/") and _matches_prefix(mod, "modulus.templates"):
            problems.append(
                f"{rel}:{lineno} imports '{mod}': "
                "nothing outside modulus/templates/ may import from modulus.templates."
            )

        # 4. The home project's tools don't depend on a screen.
        if rel.startswith("modulus/templates/") and _matches_prefix(mod, "modulus.terminal"):
            problems.append(f"{rel}:{lineno} imports '{mod}': modulus/templates/ must not import from modulus.terminal.")

        # 5. LLM adapters in modulus/core/resources/llm/ import only messages, prices,
        #    the base llm module, their own provider, stdlib, and their SDK.
        if rel.startswith("modulus/core/resources/llm/"):
            filename = rel.rsplit("/", 1)[-1]
            if filename.endswith("_llm.py") and filename not in _LLM_ADAPTER_SDKS:
                problems.append(
                    f"{rel}: LLM adapter is not listed in _LLM_ADAPTER_SDKS in tests/repository/test_conventions.py."
                )
                break
            if filename in _LLM_ADAPTER_SDKS:
                stem = filename.removesuffix("_llm.py")
                top = mod.split(".", 1)[0]
                allowed_modulus = (
                    "modulus.core.resources.llm.llm",
                    "modulus.core.resources.llm.messages",
                    "modulus.core.resources.llm.prices",
                    f"modulus.core.resources.provider.{stem}_provider",
                )
                is_stdlib = top in sys.stdlib_module_names
                is_sdk = top in _LLM_ADAPTER_SDKS[filename]
                is_allowed_mod = any(_matches_prefix(mod, p) for p in allowed_modulus)
                if not (is_stdlib or is_sdk or is_allowed_mod):
                    problems.append(
                        f"{rel}:{lineno} imports '{mod}': "
                        "LLM adapters may only import messages, prices, llm, their own provider, stdlib, and their SDK."
                    )
    return problems


def test_import_boundaries():
    problems: list[str] = []
    for rel, src in _package_sources().items():
        problems.extend(_check_import_boundaries(rel, src))
    assert not problems, "\n".join(problems)


def _check_private_names(rel: str, src: str) -> list[str]:
    nodes = list(ast.walk(ast.parse(src, filename=rel)))
    used, ours = [], set()
    for node in nodes:
        if isinstance(node, ast.Import):
            ours.update(alias.asname or alias.name for alias in node.names if alias.name.startswith(("modulus.", "code_tools.")))
        elif isinstance(node, ast.ImportFrom) and (node.level or f"{node.module}.".startswith(("modulus.", "code_tools."))):
            ours.update(alias.asname or alias.name for alias in node.names)
            used += [(node.lineno, alias.name) for alias in node.names]
    used += [(node.lineno, node.attr) for node in nodes if isinstance(node, ast.Attribute) and ast.unparse(node.value) in ours]
    return [f"{rel}:{line} uses '{name}' of another module: a name with an underscore is its own module's. Make it public "
            "there, or use what the module has for others." for line, name in used if re.match("_[^_]", name)]


def test_no_module_uses_a_private_name_of_another():
    problems = [problem for rel, src in _package_sources().items() for problem in _check_private_names(rel, src)]
    assert not problems, "\n".join(problems)
    problems = _check_private_names("a.py", "from modulus.core.b import _x\nfrom .b import _x as x\nfrom modulus.core import b\n"
                                            "b._x\nimport modulus.core.c\nmodulus.core.c._x\nfrom code_tools import d as e\ne._x\n"
                                            "from modulus import __version__\nimport os\nos._exit\nself._x\nb.x._y\n")
    assert [problem.split(" ")[0] for problem in problems] == ["a.py:1", "a.py:2", "a.py:4", "a.py:6", "a.py:8"]


def _check_test_imports(rel: str, src: str) -> list[str]:
    problems: list[str] = []
    for node in ast.walk(ast.parse(src, filename=rel)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names if alias.name.startswith("tests.")]
        elif isinstance(node, ast.ImportFrom) and (node.level or _matches_prefix(node.module or "", "tests")):
            names = [f"{'.' * node.level}{node.module or ''}.{alias.name}" for alias in node.names]
        else:
            continue
        problems.extend(f"{rel}:{node.lineno} imports '{name}': test modules must not be imported. Put what tests share in "
                        "tests/support/, or a fixture in the nearest conftest.py."
                        for name in names if any(part.startswith("test_") for part in name.split(".")))
    return problems


def test_no_file_imports_a_test_module():
    problems = [problem for rel in _tracked_files() if rel.startswith("tests/") and rel.endswith(".py")
                for problem in _check_test_imports(rel, (ROOT / rel).read_text(encoding="utf-8"))]
    assert not problems, "\n".join(problems)
    # However it's imported, and only from tests/
    problems = _check_test_imports("t.py", "import tests.core.test_a\nfrom tests.core.test_a import x\nfrom tests.core import test_a\n"
                                           "from . import test_a\nfrom .test_a import x\ndef f():\n    from tests.core.test_a import x\n"
                                           "from tests.support.fakes import x\nimport tests.conftest\nfrom package import test_a\n")
    assert [problem.split(" ")[0] for problem in problems] == ["t.py:1", "t.py:2", "t.py:3", "t.py:4", "t.py:5", "t.py:7"]


# The most lines a Python file under modulus/ may have
LINE_LIMIT = 1000
# The files that had more when the limit came, with the most each may have. Lower one in any change; raise one only when
# the request asks for it
LINES_OVER_LIMIT: dict[str, int] = {}


def _check_file_sizes(lines: dict[str, int], over: dict[str, int]) -> list[str]:
    problems = [
        f"{rel}: has {count} lines, and its limit is {over.get(rel, LINE_LIMIT)}. Put the new code in a module of its own, "
        "or split the file. A limit may be lowered in any change, and raised only when the request asks for that"
        for rel, count in lines.items() if count > over.get(rel, LINE_LIMIT)]
    for rel in over:
        if lines.get(rel, 0) <= LINE_LIMIT:
            now = f"has {lines[rel]} lines now" if rel in lines else "is gone"
            problems.append(f"{rel}: {now}. Remove its entry from LINES_OVER_LIMIT in tests/repository/test_conventions.py")
    return problems


def test_python_files_stay_within_their_size():
    problems = _check_file_sizes({rel: len((ROOT / rel).read_bytes().splitlines()) for rel in _package_sources()},
                                 LINES_OVER_LIMIT)
    assert not problems, "\n".join(problems)
    # It names files over their limit, and entries to remove
    problems = _check_file_sizes(
        {"grew.py": 2001, "shrank.py": 1001, "new.py": 1001, "full.py": 1000, "split.py": 1000},
        {"grew.py": 2000, "shrank.py": 2000, "split.py": 2000, "gone.py": 2000})
    assert [problem.split(". ")[0] for problem in problems] == [
        "grew.py: has 2001 lines, and its limit is 2000", "new.py: has 1001 lines, and its limit is 1000",
        "split.py: has 1000 lines now", "gone.py: is gone"]


# The most lines all the Python files of a folder may have together. A change that needs more removes something first: the
# limit is raised only when the request asks for that
TOTAL_LINES: dict[str, int] = {"modulus/": 78_100, "tests/": 75_300}
# How far under its limit a folder may get before the limit has to come down too, so what a trim removed stays removed
TOTAL_LINES_SPARE = 1500


def _check_total_lines(lines: dict[str, int], limits: dict[str, int]) -> list[str]:
    problems = []
    for folder, limit in limits.items():
        count = lines[folder]
        if count > limit:
            problems.append(
                f"{folder}: its Python files have {count} lines together, and the limit is {limit}. Remove or merge what "
                "isn't needed (the modulus-trim skill says how). Raise TOTAL_LINES only when the request asks for that")
        elif count < limit - TOTAL_LINES_SPARE:
            problems.append(f"{folder}: its Python files have only {count} lines together now. Lower its limit in TOTAL_LINES "
                            f"in tests/repository/test_conventions.py from {limit} to {count + TOTAL_LINES_SPARE // 3}")
    return problems


def test_the_code_and_the_tests_stay_within_their_total_size():
    lines = {folder: sum(len((ROOT / rel).read_bytes().splitlines()) for rel in _tracked_files()
                         if rel.startswith(folder) and rel.endswith(".py")) for folder in TOTAL_LINES}
    problems = _check_total_lines(lines, TOTAL_LINES)
    assert not problems, "\n".join(problems)
    problems = _check_total_lines({"grew/": 9001, "full/": 9000, "near/": 7500, "shrank/": 7499},
                                  dict.fromkeys(("grew/", "full/", "near/", "shrank/"), 9000))
    assert [problem.split(":")[0] for problem in problems] == ["grew/", "shrank/"]


# The modules that import each other in a loop, one per line: none of them can be read, tested or moved without the others.
# The list may only get shorter
IMPORT_LOOPS = TESTS / "repository" / "import_loops.txt"
# Files in this folder are also imported by their bare names (`from code_tools.state import ...`)
FUNCTIONS_PACKAGE = "modulus.templates.home.functions"


def _module_imports(sources: dict[str, str]) -> dict[str, set[str]]:
    """
    Which of these modules each one imports, inside functions too: an import put there to get around a loop is still part of
    it. Imports for type checkers alone aren't counted.
    """
    names = {rel: rel.removesuffix(".py").removesuffix("/__init__").replace("/", ".") for rel in sources}
    known = set(names.values())
    graph: dict[str, set[str]] = {}
    for rel, src in sources.items():
        found = graph[names[rel]] = set()
        package = rel.split("/")[:-1]
        nodes: list[ast.AST] = [ast.parse(src, filename=rel)]
        while nodes:
            node = nodes.pop()
            if isinstance(node, ast.If) and ast.unparse(node.test).endswith("TYPE_CHECKING"):
                nodes.extend(node.orelse)
                continue
            nodes.extend(ast.iter_child_nodes(node))
            if isinstance(node, ast.Import):
                wanted = [(alias.name, "") for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                above = package[:len(package) - node.level + 1] if node.level else []
                base = ".".join([*above, *filter(None, [node.module])])
                wanted = [(base, alias.name) for alias in node.names]
            else:
                continue
            for base, name in wanted:
                options = (f"{base}.{name}", base, f"{FUNCTIONS_PACKAGE}.{base}.{name}", f"{FUNCTIONS_PACKAGE}.{base}")
                found.update([option for option in options if option in known][:1])
        found.discard(names[rel])
    return graph


def _loop_through(start: str, graph: dict[str, set[str]]) -> list[str]:
    """The shortest way from a module through its imports back to itself, or nothing."""
    paths, seen = [[start]], set()
    for path in paths:
        for module in sorted(graph[path[-1]]):
            if module == start:
                return [*path, start]
            if module not in seen:
                seen.add(module)
                paths.append([*path, module])
    return []


def _check_import_loops(graph: dict[str, set[str]], known: set[str]) -> list[str]:
    loops = {module: _loop_through(module, graph) for module in graph}
    problems = [f"{module}: is in a new import loop ({' -> '.join(loop)}). Move what both sides need into a module that imports "
                "neither, or pass it in as an argument" for module, loop in loops.items() if loop and module not in known]
    problems += [f"{module}: is in no import loop now. Remove its line from tests/repository/import_loops.txt"
                 for module in sorted(known) if not loops.get(module)]
    return problems


def test_no_new_import_loops():
    problems = _check_import_loops(_module_imports(_package_sources()), set(IMPORT_LOOPS.read_text().split()))
    assert not problems, "\n".join(problems)
    graph = _module_imports({
        "app/__init__.py": "", "app/one.py": "from app import two", "app/two.py": "def later():\n    from .one import thing",
        "app/typed.py": "if TYPE_CHECKING:\n    from app.user import User", "app/user.py": "import app.typed",
        "app/old.py": "import app.user"})
    problems = _check_import_loops(graph, {"app.two", "app.old", "app.gone"})
    assert [problem.split(". ")[0] for problem in problems] == [
        "app.one: is in a new import loop (app.one -> app.two -> app.one)", "app.gone: is in no import loop now",
        "app.old: is in no import loop now"]


def test_the_code_agents_functions_file_has_only_what_is_named():
    """An agent, a flow, an eval or the manual names each function in it, and each one they name is there."""
    file = "modulus/templates/home/functions/code.py"
    has = {alias.name for node in ast.parse(_package_sources()[file]).body if isinstance(node, ast.ImportFrom)
           for alias in node.names}
    named = {name for rel in _tracked_files() if rel.endswith((".toml", ".md")) and not rel.startswith("tests/")
             for name in re.findall(r"functions/code\.(\w+)", (ROOT / rel).read_text(encoding="utf-8"))} - {"py"}
    assert has == named, (f"{file}: nothing names {sorted(has - named)}: import them from code_tools where they're used. "
                          f"It's missing {sorted(named - has)}")


def _gone(text: str) -> list[str]:
    """The paths and tests a page names in backticks that this repository doesn't have. A path may leave out its start."""
    paths = "".join(f"\n/{rel}/" for rel in _tracked_files())
    tests = {rel: (ROOT / rel).read_text(encoding="utf-8") for rel in _tracked_files() if re.search(r"^tests/.*\.py$", rel)}
    gone = []
    for word in re.findall(r"`([\w./-]+(?:::\w+)?)`", re.sub(r"(?ms)^ *```.*?^ *```", "", text)):
        path, _, name = ("", "", word) if re.fullmatch(r"test_\w+", word) else word.partition("::")
        ours = ("/" in path or path.endswith(".py")) and not path.startswith(("/", ".venv/", "design/", ".modulus/"))
        if (ours and f"/{path.strip('/')}/" not in paths) or (
                name and not any(f"def {name}(" in src for rel, src in tests.items() if rel.endswith(path))):
            gone.append(word)
    return gone


def test_the_contributors_pages_name_what_exists():
    pages = [rel for rel in _tracked_files() if re.match(r"(AGENTS|docs/contributing/.*|\..*/skills/modulus-.*)\.md$", rel)]
    assert {rel: gone for rel in pages if (gone := _gone((ROOT / rel).read_text(encoding="utf-8")))} == {}
    assert _gone("`core/gone.py` `core/runs.py` `tests/conftest.py::gone` `test_gone`") == [
        "core/gone.py", "tests/conftest.py::gone", "test_gone"]


def test_the_guide_reaches_agents_whole():
    size = len((ROOT / "AGENTS.md").read_text(encoding="utf-8"))
    assert size < GUIDE_CHARS, (
        f"AGENTS.md has {size} characters, and agents get only the first {GUIDE_CHARS}. Put explanations and details in a page "
        f"of docs/contributing/ (which files a part is in: where-things-live.md; tests: testing.md) with a pointer in AGENTS.md")


def test_no_network_blocks_external_sockets():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(RuntimeError, match="Tests must not make network connections"):
            s.connect(("1.1.1.1", 80))
        with pytest.raises(RuntimeError, match="Tests must not make network connections"):
            s.connect_ex(("1.1.1.1", 80))
    finally:
        s.close()


def test_replays_have_no_user_paths():
    import getpass

    replays_dir = TESTS / "replays"
    if not replays_dir.is_dir():
        return
    usernames = {u for u in (getpass.getuser(), Path.home().name) if u and len(u) >= 3}
    forbidden_literals = ("/Users/", "/home/", "/private/var/folders")
    problems: list[str] = []
    for path in sorted(replays_dir.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="ignore")
        for needle in forbidden_literals:
            if needle in text:
                problems.append(f"{rel}: contains local path prefix {needle!r}")
        for user in sorted(usernames):
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(user)}(?![A-Za-z0-9_])", text):
                problems.append(f"{rel}: contains current user name {user!r}")
    assert not problems, "\n".join(problems)
