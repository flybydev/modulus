# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A repository map: a ranked outline of the files that matter and their top-level symbols, within a token
cap. Python goes through ast (the same definitions outline lists); other languages through regexes that
look for definition lines; unknown files are listed by name. A file ranks higher the more other files
mention the names it defines (a small PageRank over the file graph), and files changed recently in git
or close to what the request names rank higher still. Each file's symbols and words are cached by modification time
and size in .modulus/repo_map.json, so a second call only re-reads what changed.
"""
import ast
import io
import json
import math
import re
import subprocess
import tokenize
from pathlib import Path
from typing import Annotated

from code_tools import language_server
from code_tools.diagnostics import tells_errors
from code_tools.files import python_definitions
from code_tools.state import (
    MAX_LINE_CHARS,
    SENSITIVE,
    SKIP_DIRS,
    _is_git,
    _run,
    _secrets_allowed,
    _stop_flag,
    workspace,
)
from modulus.core.resources.tool import function

CACHE_VERSION = 2
MAX_FILE_BYTES = 400_000
MAX_FILES = 20_000
RECENT_DAYS = 14
MAX_SIGNATURE = 110
MAX_DEFS_PER_FILE = 40
# A name defined in more files than this (main, run, setup) says nothing about which file is meant
MAX_DEFINERS = 4
BRIEF_TOKENS = 1000
BRIEF_FILES = 50
BRIEF_NAMES = 3
# Method and function names so common that mentioning one says nothing about which file is meant
COMMON_NAMES = {"print", "next", "stop", "clear", "save", "set", "get", "run", "start", "close", "open", "read",
                "write", "send", "load", "dump", "add", "remove", "delete", "update", "reset", "copy", "keys",
                "values", "items", "pop", "push", "append", "extend", "insert", "find", "main", "setup", "init",
                "test", "type", "format", "parse", "build", "call", "apply", "check", "create", "handle",
                "render", "show", "hide", "wait", "emit", "post", "map", "filter", "sort", "join", "split",
                "strip", "index", "count", "size", "length", "data", "value", "key", "name", "result", "error",
                "log", "info", "debug", "warn", "enter", "exit", "step", "done", "put", "cancel", "flush", "kill"}
BRIEF_COLD_FILES = 3000

VENDORED = {"vendor", "vendors", "third_party", "thirdparty", "site-packages", "bower_components", "Pods", "out",
            "coverage", ".gradle", ".cache", ".venv", "venv", "env", ".eggs"}
BINARY = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".docx", ".zip", ".gz", ".tar", ".tgz", ".bz2",
          ".xz", ".7z", ".jar", ".class", ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".o", ".a", ".bin",
          ".woff", ".woff2", ".ttf", ".otf", ".mp3", ".mp4", ".mov", ".wav", ".sqlite", ".db", ".npy", ".npz",
          ".parquet", ".pkl", ".wasm", ".map", ".lock", ".svg"}
GENERATED = re.compile(r"(\.min\.(js|css)|\.pb\.go|_pb2(_grpc)?\.pyi?|\.generated\.\w+|\.g\.dart|"
                       r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|Cargo\.lock|poetry\.lock|go\.sum))$")

JS = [r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\*?\s+(?P<name>\w+)",
      r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?:class|interface|enum)\s+(?P<name>\w+)",
      r"^\s*(?:export\s+)?type\s+(?P<name>\w+)\s*(?:<[^=]*>)?\s*=",
      r"^\s*(?:export\s+)?(?:const|let|var)\s+(?P<name>\w+)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|\w+\s*=>)",
      r"^\s{2,}(?:(?:public|private|protected|static|async|readonly|override)\s+)*(?P<name>(?!if\b|for\b|while\b|switch\b|catch\b|return\b|function\b)\w+)\s*(?:<[^>]*>)?\([^)]*\)\s*(?::\s*[^{;]+)?\{\s*$"]
GO = [r"^func\s+(?:\([^)]*\)\s*)?(?P<name>\w+)", r"^type\s+(?P<name>\w+)\s+(?:struct|interface)\b"]
RUST = [r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?(?:fn|struct|enum|trait|mod|type)\s+(?P<name>\w+)",
        r"^\s*(?:unsafe\s+)?impl(?:<[^>]*>)?\s+(?:[\w:<>, ]+\s+for\s+)?(?P<name>\w+)"]
JAVA = [r"^\s*(?:(?:public|protected|private|abstract|static|final|sealed)\s+)*(?:class|interface|enum|record|@interface)\s+(?P<name>\w+)",
        r"^\s+(?:(?:public|protected|private|static|final|abstract|synchronized|default)\s+)+[\w<>\[\],.? ]+?\s+(?P<name>\w+)\s*\([^;]*$"]
C_KEYWORDS = r"(?:if|for|while|switch|return|else|do|typedef|using|case|goto|sizeof|define|include)"
C = [r"^(?:class|struct|enum|union|namespace)\s+(?P<name>\w+)",
     r"^#\s*define\s+(?P<name>\w+)",
     rf"^(?!{C_KEYWORDS}\b)[A-Za-z_][\w:<>,*&~ ]*?[ *&](?P<name>[A-Za-z_~][\w:]*)\s*\([^;]*$"]
RUBY = [r"^\s*(?:class|module)\s+(?P<name>[A-Z]\w*(?:::\w+)*)", r"^\s*def\s+(?:self\.)?(?P<name>\w+[?!=]?)"]
SHELL = [r"^(?:function\s+)?(?P<name>[A-Za-z_][\w-]*)\s*\(\)\s*\{?", r"^function\s+(?P<name>[A-Za-z_][\w-]*)"]

LANGUAGES: dict[str, list[re.Pattern]] = {}
for suffixes, patterns in (
    (".js .jsx .mjs .cjs .ts .tsx .mts .cts", JS), (".go", GO), (".rs", RUST), (".java .kt .scala", JAVA),
    (".c .h .cc .cpp .cxx .hpp .hh .hxx", C), (".rb", RUBY), (".sh .bash .zsh", SHELL),
):
    compiled = [re.compile(p) for p in patterns]
    for suffix in suffixes.split():
        LANGUAGES[suffix] = compiled

WORD = re.compile(r"[A-Za-z_]\w{2,}")


def extract(path: str, text: str) -> list[list]:
    """The definitions in a file as [depth, signature, name], in order. Unknown kinds of file have none."""
    return [entry[:3] for entry in _extract_located(path, text)]


def _extract_located(path: str, text: str) -> list[list]:
    """The definitions in a file as [depth, signature, name, lineno, end_lineno], in order."""
    suffix = Path(path).suffix.lower()
    if suffix == ".py":
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            return []
        lines = text.splitlines()
        return [[depth, lines[node.lineno - 1].strip()[:MAX_SIGNATURE], node.name,
                 node.lineno, getattr(node, "end_lineno", None)]
                for depth, node in python_definitions(tree)]
    patterns = LANGUAGES.get(suffix)
    if not patterns:
        return []
    found = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if len(line) > 300 or not line.strip():
            continue
        for pattern in patterns:
            match = pattern.match(line)
            if match:
                indent = len(line) - len(line.lstrip())
                depth = 0 if indent == 0 else 1
                found.append([depth, line.strip().rstrip("{").strip()[:MAX_SIGNATURE], match.group("name"), lineno, None])
                break
    return found


def candidate_files(root: Path) -> list[str]:
    """Tracked and untracked-but-not-ignored files (git ls-files), or a walk that skips the usual build folders."""
    names: list[str] = []
    if _is_git():
        code, out = _run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], 60)
        if code == 0:
            names = [n for n in out.split("\0") if n]
    else:
        stack = [root]
        while stack and len(names) < MAX_FILES * 2:
            folder = stack.pop()
            try:
                entries = list(folder.iterdir())
            except OSError:
                continue
            for entry in entries:
                if entry.name in SKIP_DIRS or entry.name.startswith("."):
                    continue
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    stack.append(entry)
                else:
                    names.append(entry.relative_to(root).as_posix())
    keep = []
    for name in sorted(set(names)):
        parts = name.split("/")
        if (any(part in VENDORED or part in SKIP_DIRS for part in parts[:-1]) or parts[-1] in SKIP_DIRS
                or Path(name).suffix.lower() in BINARY or GENERATED.search(name) or ".modulus/" in name
                or name.startswith(".modulus/")):
            continue
        keep.append(name)
    return keep[:MAX_FILES]


def _load_cache(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") == CACHE_VERSION:
            return data.get("files", {})
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def analyze(root: Path, names: list[str]) -> dict[str, dict]:
    """Per file: {"defs": [[depth, signature, name]], "words": [identifiers], "mtime", "size"}, from the cache
    where the file's modification time and size are unchanged."""
    cache_path = root / ".modulus" / "repo_map.json"
    cached = _load_cache(cache_path)
    result: dict[str, dict] = {}
    changed = False
    for name in names:
        try:
            stat = (root / name).stat()
        except OSError:
            continue
        if stat.st_size > MAX_FILE_BYTES or not (root / name).is_file():
            continue
        entry = cached.get(name)
        if entry and entry["mtime"] == stat.st_mtime_ns and entry["size"] == stat.st_size:
            result[name] = entry
            continue
        changed = True
        try:
            text = (root / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = ""    # binary or unreadable: listed by name only
        words = sorted(set(WORD.findall(text))) if text and Path(name).suffix.lower() in (LANGUAGES.keys() | {".py"}) else []
        result[name] = {"mtime": stat.st_mtime_ns, "size": stat.st_size, "defs": _extract_located(name, text), "words": words}
    if changed or set(cached) != set(result):
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            # Keep the cache out of `git status` and the coder's change detection, without touching the repo's own ignores
            ignore = cache_path.parent / ".gitignore"
            lines = ignore.read_text(encoding="utf-8").splitlines() if ignore.exists() else []
            wanted = [line for line in ("repo_map.json", ".gitignore") if line not in lines] if lines else ["repo_map.json", ".gitignore"]
            if wanted:
                ignore.write_text("".join(f"{line}\n" for line in [*lines, *wanted]), encoding="utf-8")
            cache_path.write_text(json.dumps({"version": CACHE_VERSION, "files": result}), encoding="utf-8")
        except OSError:
            pass
    return result


def recent_files(root: Path) -> set[str]:
    if not _is_git():
        return set()
    try:
        done = subprocess.run(["git", "log", f"--since={RECENT_DAYS}.days", "--name-only", "--pretty=format:"],
                              cwd=root, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    changed = {line.strip() for line in done.stdout.splitlines() if line.strip()}
    status = _run(["git", "status", "--porcelain"], 20)[1]
    changed |= {line[3:].strip().strip('"') for line in status.splitlines() if len(line) > 3}
    return changed


def _is_test(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return bool(re.search(r"(^|/)(tests?|spec|__tests__)/", path) or name.startswith("test_") or re.search(r"[._]test\.\w+$|\.spec\.\w+$", name))


def build_graph(files: dict[str, dict]) -> tuple[dict[str, set[str]], dict[str, dict[str, float]]]:
    """(name -> files defining it, file -> {file it mentions names from: summed specificity of those names})."""
    # Only top-level names count as definitions: a method name seen in another file is usually an attribute
    # or a local variable, not a reference to that class.
    definers: dict[str, set[str]] = {}
    for path, info in files.items():
        for depth, _, name, *_ in info["defs"]:
            if depth == 0 and len(name) >= 3 and not (name.startswith("__") and name.endswith("__")) and name not in COMMON_NAMES:
                definers.setdefault(name, set()).add(path)
    users: dict[str, int] = {}
    for info in files.values():
        for word in info["words"]:
            if word in definers:
                users[word] = users.get(word, 0) + 1
    edges: dict[str, dict[str, float]] = {path: {} for path in files}
    total = len(files)
    # A name used in a large share of all files is generic whatever its definers
    max_users = max(10, total // 10)
    for path, info in files.items():
        for word in info["words"]:
            owners = definers.get(word)
            if owners and len(owners) <= MAX_DEFINERS and users[word] <= max_users:
                # Rare names say more about which file is meant (an inverse-frequency weight, as aider does)
                weight = math.log(1 + total / max(len(owners), users[word])) * (0.25 if _is_test(path) else 1.0)
                for owner in owners:
                    if owner != path:
                        edges[path][owner] = edges[path].get(owner, 0.0) + weight
    return definers, edges


def rank(files: dict[str, dict], edges: dict[str, dict[str, float]], focus: set[str], recent: set[str]) -> dict[str, float]:
    """PageRank over "mentions names defined in", with the focus files as where the walk restarts, then boosts."""
    paths = list(files)
    if not paths:
        return {}
    teleport = {p: (1.0 / len(focus) if p in focus else 0.0) for p in paths} if focus else {p: 1.0 / len(paths) for p in paths}
    score = {p: 1.0 / len(paths) for p in paths}
    out_weight = {p: sum(edges[p].values()) for p in paths}
    for _ in range(20):
        fresh = {p: 0.15 * teleport[p] for p in paths}
        spare = 0.0
        for p in paths:
            if out_weight[p]:
                for target, weight in edges[p].items():
                    fresh[target] += 0.85 * score[p] * weight / out_weight[p]
            else:
                spare += score[p]
        share = 0.85 * spare / len(paths)
        score = {p: fresh[p] + share for p in paths}
    top = max(score.values()) or 1.0
    ranked = {p: score[p] / top * (0.3 if _is_test(p) else 1.0) for p in paths}
    neighbors: set[str] = set()
    for p in focus:
        neighbors |= set(edges.get(p, {}))
    for p in paths:
        if any(p in edges[f] for f in focus if f in edges) or p in edges and any(f in edges[p] for f in focus):
            neighbors.add(p)
    for p in paths:
        if p in focus:
            ranked[p] += 3.0
        elif p in neighbors:
            ranked[p] += 1.5
        if p in recent:
            ranked[p] += 0.25
    return ranked


def resolve_focus(items: list[str], files: dict[str, dict], definers: dict[str, set[str]]) -> set[str]:
    """Files named by paths (a file, a folder, or a file name) or by symbols they define."""
    found: set[str] = set()
    for item in items:
        item = item.strip().strip("`").removeprefix("./")
        if not item:
            continue
        hits = {p for p in files if p == item or p.startswith(item.rstrip("/") + "/") or p.endswith("/" + item)}
        found |= hits or definers.get(item, set())
    return found


def _tokens(text: str) -> int:
    return (len(text) + 3) // 4


def _visible(info: dict) -> list:
    return [d for d in info["defs"] if not (d[0] > 0 and d[2].startswith("_") and not d[2].startswith("__"))]


def _full(path: str, info: dict, methods: bool = True) -> str:
    defs = [d for d in _visible(info) if methods or d[0] == 0]
    block = [path + ":" if defs else path]
    for depth, signature, *_ in defs[:MAX_DEFS_PER_FILE]:
        block.append("  " + "  " * depth + signature)
    if len(defs) > MAX_DEFS_PER_FILE:
        block.append(f"  ... {len(defs) - MAX_DEFS_PER_FILE} more")
    return "\n".join(block)


def _compact(path: str, info: dict) -> str:
    """One line: the path and the names of its top-level classes and functions."""
    top = [d[2] for d in info["defs"] if d[0] == 0 and not d[2].startswith("_")]
    if not top:
        return path
    more = f", +{len(top) - BRIEF_NAMES}" if len(top) > BRIEF_NAMES else ""
    return f"{path}: {', '.join(top[:BRIEF_NAMES])}{more}"[:110]


def render(files: dict[str, dict], ranked: dict[str, float], max_tokens: int, brief: bool = False) -> str:
    """Files from the highest rank down within the token cap. Detail goes before files: every file that fits
    gets a one-line entry, then the best-ranked ones are upgraded to top-level signatures and then to
    signatures with methods while room is left. A brief stops at BRIEF_FILES and stays one line each."""
    order = sorted(ranked, key=lambda p: (-ranked[p], p))
    if brief:
        order = order[:BRIEF_FILES]
    level = {}
    text = {}
    used = 0
    for path in order:
        line = _compact(path, files[path])
        cost = _tokens(line + "\n")
        if used + cost > max_tokens:
            break
        level[path] = 0
        text[path] = line
        used += cost
    shown = [p for p in order if p in level]
    if not brief:
        # Detail runs down from the top rank: signatures for every file first, then methods, each pass
        # stopping at the first file that doesn't fit so a lower-ranked file never has more than a higher one.
        for depth_level, methods in ((1, False), (2, True)):
            for path in shown:
                block = _full(path, files[path], methods)
                extra = _tokens(block + "\n") - _tokens(text[path] + "\n")
                if used + extra > max_tokens:
                    break
                text[path], level[path] = block, depth_level
                used += extra
    lines = [text[p] for p in shown]
    left = len(ranked) - len(shown)
    if left > 0:
        lines.append(f"[{left} more files not shown: use repo_map with focus or a larger max_tokens]" if brief
                     else f"[{left} more files not shown: raise max_tokens or pass focus]")
    return "\n".join(lines)


def build_map(max_tokens: int, focus: list[str] | None = None, brief: bool = False) -> str:
    root = workspace()
    files = analyze(root, candidate_files(root))
    if not files:
        return "No files found."
    definers, edges = build_graph(files)
    ranked = rank(files, edges, resolve_focus(focus or [], files, definers), recent_files(root))
    return render(files, ranked, max(100, max_tokens), brief)


@function("A ranked outline of the repository: its most important files and their top-level classes, functions and "
          "methods with signatures, within a token cap. Files that many others use come first. Use it to find where "
          "code lives before searching. Pass focus (file paths, folders or symbol names) to rank those and the files "
          "that use or are used by them higher.", read_only=True)
@tells_errors
# A None default with a plain list type keeps the tool's schema a plain array
def repo_map(focus: Annotated[list[str], "Paths, folders or symbol names to centre the map on"] = None,  # type: ignore[assignment]
             max_tokens: Annotated[int, "Roughly how many tokens the map may take"] = 2000) -> str:
    return build_map(max_tokens, focus)


MAX_DEF_MATCHES = 5


def _slice_definition(lines: list[str], lineno: int, end_lineno: int | None, max_lines: int) -> tuple[list[str], bool]:
    """Return numbered lines for a definition starting at 1-based `lineno`, and whether it was truncated."""
    start = max(0, lineno - 1)
    if start >= len(lines):
        return [], False
    cap = max(1, max_lines)
    if end_lineno is not None and end_lineno >= lineno:
        stop = min(len(lines), end_lineno, start + cap)
        truncated = end_lineno > stop
    else:
        base_indent = len(lines[start]) - len(lines[start].lstrip())
        stop = start + 1
        limit = min(len(lines), start + cap)
        ended = False
        while stop < limit:
            line = lines[stop]
            stripped = line.strip()
            if stripped:
                indent = len(line) - len(line.lstrip())
                if indent <= base_indent:
                    if stripped.startswith("}"):
                        stop += 1
                    ended = True
                    break
            stop += 1
        truncated = not ended and stop < len(lines)
    numbered = []
    for i in range(start, stop):
        line = lines[i]
        if len(line) > MAX_LINE_CHARS:
            line = f"{line[:MAX_LINE_CHARS]}... (+{len(line) - MAX_LINE_CHARS} chars)"
        numbered.append(f"{i + 1:6d}\t{line}")
    return numbered, truncated


def _find_definitions(query: str, norm_path: str, files: dict[str, dict]) -> list[tuple[bool, int, str, int, int | None]]:
    """Where `query` (a name, or Class.method) is defined under `norm_path`: (is a test, depth, file, line, end line)."""
    owner, member = query.rsplit(".", 1) if "." in query else (None, query)
    matches: list[tuple[bool, int, str, int, int | None]] = []
    for file_path, info in files.items():
        if norm_path and not (
            file_path == norm_path
            or file_path.startswith(norm_path + "/")
            or file_path.endswith("/" + norm_path)
        ):
            continue
        current_owner: str | None = None
        for entry in info["defs"]:
            depth, _, name = entry[0], entry[1], entry[2]
            lineno = entry[3] if len(entry) > 3 else None
            end_lineno = entry[4] if len(entry) > 4 else None
            if depth == 0:
                current_owner = name
            if owner is not None:
                if depth > 0 and current_owner == owner and name == member and lineno is not None:
                    matches.append((_is_test(file_path), depth, file_path, lineno, end_lineno))
            elif name == member and lineno is not None:
                matches.append((_is_test(file_path), depth, file_path, lineno, end_lineno))
    matches.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return matches


@function("Look up a symbol (class, function, or Class.method) in the repository index and return its file, line "
          "number, and code in one call. Prefer this over search + read_file when you know the symbol's name.",
          read_only=True)
@tells_errors
def definition(
    symbol: Annotated[str, "Symbol name, e.g. MyClass, my_func, or MyClass.my_method"],
    path: Annotated[str, "Optional file or folder prefix to narrow the lookup"] = "",
    max_lines: Annotated[int, "Maximum lines of code to return per match"] = 120,
) -> str:
    query = symbol.strip().strip("`")
    if not query:
        return "Provide a symbol name to look up."
    norm_path = path.strip().strip("`").removeprefix("./").rstrip("/")
    root = workspace()
    files = analyze(root, candidate_files(root))
    matches = _find_definitions(query, norm_path, files)
    if not matches:
        where = f" under '{norm_path}'" if norm_path else ""
        return f"No definition found for '{query}'{where}. Use search if it is a variable, constant, or re-export."

    shown = matches[:MAX_DEF_MATCHES]
    blocks: list[str] = []
    for _, _, file_path, lineno, end_lineno in shown:
        target = root / file_path
        if SENSITIVE.search(target.as_posix()):
            _secrets_allowed(file_path)
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            blocks.append(f"{file_path}:{lineno}\n(could not read file: {exc})")
            continue
        numbered, truncated = _slice_definition(text.splitlines(), lineno, end_lineno, max_lines)
        block = [f"{file_path}:{lineno}", *numbered]
        if truncated:
            block.append(f"[... truncated at {max_lines} lines; use read_file for the rest]")
        blocks.append("\n".join(block))
    if len(matches) > MAX_DEF_MATCHES:
        blocks.append(f"[{len(matches) - MAX_DEF_MATCHES} more match(es) not shown; pass path to narrow]")
    return "\n\n".join(blocks)


MAX_REFERENCES = 60
MAX_REFERENCE_CHARS = 200
QUOTED = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')
HASH_COMMENTS = {".rb", ".sh", ".bash", ".zsh"}


def _source_lines(text: str) -> list[str]:
    """A file's lines as compilers and language servers count them (splitlines also breaks at form feeds)."""
    return re.split(r"\r\n|\r|\n", text)


def _word(name: str) -> re.Pattern:
    return re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")


def _utf16_column(line: str, name: str) -> int | None:
    """Where `name` starts in a line, in the UTF-16 units the language server protocol counts in (an emoji is two)."""
    at = _word(name).search(line)
    return len(line[:at.start()].encode("utf-16-le")) // 2 if at else None


def _word_lines(path: str, text: str, name: str) -> set[int]:
    """The lines of a file that have `name` as a whole word, outside comments and strings where that's easy to tell."""
    word = _word(name)
    suffix = Path(path).suffix.lower()
    if suffix == ".py":
        found = set()
        try:
            for token in tokenize.generate_tokens(io.StringIO(text).readline):
                if token.type == tokenize.NAME and token.string == name:
                    found.add(token.start[0])
                elif token.type == tokenize.STRING and "f" in token.string.split(token.string[-1], 1)[0].lower():
                    # Before Python 3.12 an f-string is one token, with the code in its braces
                    found.update(token.start[0] + i for i, line in enumerate(token.string.split("\n"))
                                 if any(word.search(code) for code in re.findall(r"\{([^{}]*)\}", line)))
            return found
        except (tokenize.TokenError, SyntaxError):
            pass        # not valid Python: every line with the word
    found = set()
    for lineno, line in enumerate(_source_lines(text), 1):
        if name not in line:
            continue
        if suffix in HASH_COMMENTS:
            line = "" if line.lstrip().startswith("#") else line
        elif suffix != ".py":
            # In Rust ' also starts a lifetime
            line = (re.sub(r'"(?:\\.|[^"\\])*"', '""', line) if suffix == ".rs" else QUOTED.sub('""', line))
            line = "" if line.lstrip().startswith(("/*", "* ", "*/")) else line.split("//", 1)[0]
        if word.search(line):
            found.add(lineno)
    return found


def _search_references(root: Path, files: dict[str, dict], member: str, suffixes: set[str]) -> set[tuple[str, int]]:
    """Uses of a name by whole word, in files of the languages it's defined in (`suffixes`; none: any language)."""
    def family(suffix: str) -> object:
        return ".py" if suffix == ".py" else id(LANGUAGES[suffix]) if suffix in LANGUAGES else None

    families = {family(s) for s in suffixes}
    found: set[tuple[str, int]] = set()
    for name, info in files.items():
        kind = family(Path(name).suffix.lower())
        if kind is None or (families and kind not in families):
            continue
        if WORD.fullmatch(member) and member not in info["words"]:
            continue
        try:
            text = (root / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        defined = {entry[3] for entry in info["defs"] if entry[2] == member and len(entry) > 3}
        found |= {(name, line) for line in _word_lines(name, text, member) - defined}
    return found


def _server_references(root: Path, files: dict[str, dict], member: str,
                       matches: list[tuple[bool, int, str, int, int | None]],
                       ) -> tuple[str, set[tuple[str, int]], dict[str, set[tuple[str, int]]]]:
    """
    The language server's name, the uses it found, and those only a search finds in files the server may have
    missed, by which files those are. Raises ServerError when it can't say.
    """
    suffixes = {Path(match[2]).suffix.lower() for match in matches}
    if not matches:
        raise language_server.ServerError("its definition isn't in the index")
    if len(suffixes) > 1 or not suffixes <= language_server.REFERENCES:
        raise language_server.ServerError(f"no language server is used for {', '.join(sorted(suffixes))} files")
    if len(matches) > MAX_DEF_MATCHES:
        raise language_server.ServerError(f"it has {len(matches)} definitions; pass path or Class.method to pick one")
    [suffix] = suffixes
    places = []
    for _, _, file_path, lineno, _ in matches:
        try:
            line = _source_lines((root / file_path).read_text(encoding="utf-8"))[lineno - 1]
        except (OSError, UnicodeDecodeError, IndexError):
            continue
        column = _utf16_column(line, member)
        if column is not None:
            places.append((file_path, lineno - 1, column))
    if not places:
        raise language_server.ServerError("its definition couldn't be read")
    stamps = {name: (info["mtime"], info["size"]) for name, info in files.items() if name.lower().endswith(suffix)}
    server, found, recent = language_server.find_references(root, suffix, places, stamps, _stop_flag())
    # It read the files it found something in, and those it was asked about
    read = {name for name, _ in found} | {match[2] for match in matches}
    found -= {(match[2], match[3]) for match in matches}
    if not found:
        return server, set(), {}
    searched = _search_references(root, {name: files[name] for name in recent}, member, suffixes)
    analyzed = language_server.analyzed(server, root)
    outside = {name: files[name] for name in stamps
               if name not in recent and name not in read and (analyzed is None or not analyzed(name))}
    unsure = "may not" if analyzed is None else "doesn't"
    # In files that just changed the server's line numbers may be old ones too
    return server, {use for use in found if use[0] not in recent or use in searched}, {
        "in files changed moments ago": searched - found,
        f"in files it {unsure} analyze": _search_references(root, outside, member, suffixes)}


@function("List where a symbol (class, function, or Class.method) is used: each use as file:line with the line, grouped "
          "by file. Prefer this over search to find callers before changing something. It asks a language server when "
          "one is installed (it tells same-named symbols apart), else searches for the whole word, and says which.",
          read_only=True)
@tells_errors
def references(
    symbol: Annotated[str, "Symbol name, e.g. MyClass, my_func, or MyClass.my_method"],
    path: Annotated[str, "Optional file or folder of the definition, when several symbols have this name"] = "",
) -> str:
    query = symbol.strip().strip("`")
    if not query:
        return "Provide a symbol name to look up."
    norm_path = path.strip().strip("`").removeprefix("./").rstrip("/")
    root = workspace()
    files = analyze(root, candidate_files(root))
    matches = _find_definitions(query, norm_path, files)
    if norm_path and not matches:
        return f"No definition found for '{query}' under '{norm_path}': path is where it's defined, not where it's used."
    member = query.rsplit(".", 1)[-1]
    missed: dict[str, set[tuple[str, int]]] = {}
    try:
        server, found, missed = _server_references(root, files, member, matches)
        how = f"by {server}"
        why = f"{server} found none"
    except language_server.ServerError as exc:
        found, how, why = set(), "", str(exc)
    extra: set[tuple[str, int]] = set().union(*missed.values())
    if not found and not extra:
        # An empty answer is checked too: a server that is still indexing, or skips a folder, gives one
        found = _search_references(root, files, member, {Path(match[2]).suffix.lower() for match in matches})
        how = (f"by whole-word search for {member} ({why}); comments and strings are left out, and other symbols "
               f"with this name are included")

    server_files = {name for name, _ in found}
    found = found | extra
    secret = {name for name, _ in found if SENSITIVE.search((root / name).as_posix())}
    # The server's files first: many matches of a common word mustn't push them past the cap
    uses = sorted((use for use in found if use[0] not in secret),
                  key=lambda use: (use[0] not in server_files, _is_test(use[0]), *use))
    note = f"\n[uses in {', '.join(sorted(secret))} not shown: it may hold secrets]" if secret else ""
    defined = f", defined at {', '.join(f'{m[2]}:{m[3]}' for m in matches[:MAX_DEF_MATCHES])}" if matches else ""
    if not uses:
        return f"No uses of {query} found {how}{defined}.{note}"
    count = len({name for name, _ in uses})
    shown_extra = extra & set(uses)
    if shown_extra:
        how = f"{len(uses) - len(shown_extra)} {how}" + "".join(
            f", {len(more & shown_extra)} more {where}, by search" for where, more in missed.items() if more & shown_extra)
        note += f"\n[by search]: a whole-word match, maybe of another {member}"
    out = [f"{len(uses)} line(s) in {count} file(s) use {query}, {how}{defined}"]
    lines: list[str] = []
    current = None
    for name, lineno in uses[:MAX_REFERENCES]:
        if name != current:
            current = name
            out.append("")
            try:
                lines = _source_lines((root / name).read_text(encoding="utf-8", errors="replace"))
            except OSError:
                lines = []
        line = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else ""
        out.append(f"{name}:{lineno}: {line[:MAX_REFERENCE_CHARS]}{'...' if len(line) > MAX_REFERENCE_CHARS else ''}"
                   + ("  [by search]" if (name, lineno) in extra else ""))
    rest = uses[MAX_REFERENCES:]
    if rest:
        out.append(f"\n[{len(rest)} more in {len({name for name, _ in rest})} file(s) not shown]")
    return "\n".join(out) + note


# The map in the system prompt, built on a session's first request and kept so the prompt (and the
# provider's cache of it) doesn't change after that
_brief: dict[Path, str] = {}


def repo_map_brief() -> str:
    root = workspace()
    if root not in _brief:
        try:
            # A cold scan of a big repository would stall the first request: the tool still has the full map
            cold = not (root / ".modulus" / "repo_map.json").is_file()
            body = "" if cold and len(candidate_files(root)) > BRIEF_COLD_FILES else build_map(BRIEF_TOKENS, brief=True)
        except Exception:
            body = ""
        _brief[root] = f"## Repository map\nThe most referenced files, with their top-level classes and functions; use repo_map for details.\n{body}" if body and body != "No files found." else ""
    return _brief[root]
