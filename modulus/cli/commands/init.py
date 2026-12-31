# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import contextlib
import hashlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

PROJECT = """# ============================
# Modulus project
# ============================
#   agents/        one file per agent: its prompt, LLM, tools and memory
#   flows/         how agents pass work to each other, and how people reach them: a flow's
#                  triggers (chat pages, API endpoints, a terminal chat) and replies
#
#   modulus config   edit everything as node graphs
#   modulus run app  serve flows/app.toml

# ----------------------------
# [vars]
# Values for @var:NAME references in any file
# ----------------------------
[vars]
# OPENAI_API_KEY = "sk-..."   # then api_key = "@var:OPENAI_API_KEY"
"""

AGENT = """[agent]
description = "{description}"
prompt = "@file:prompts/{name}.prompt"
llm = "default"
tools = []

# ----------------------------
# The model this agent thinks with
# ----------------------------
[provider.openai]
type = "openai"
api_key = "@env:OPENAI_API_KEY"   # use @var:NAME for a value from modulus.toml's [vars]

[llm.default]
provider = "openai"
model = "gpt-4o"
temperature = {temperature}
"""

FLOW = """# Research a question, analyse what was found, and check it. The verifier either approves the
# answer (the flow ends) or sends it back to the researcher with what to fix, up to max_rounds times.
[flow]
description = "Research a question until the verifier approves the answer"
start = "researcher"
max_rounds = 3

[node.researcher]
agent = "researcher"
next = ["analyst"]

[node.analyst]
agent = "analyst"
next = ["verifier"]

[node.verifier]
agent = "verifier"
routes = [
    { label = "approved", to = "@exit", when = "The answer is correct, complete and supported by the evidence" },
    { label = "revise", to = "researcher", when = "Something is missing, wrong or unsupported" },
]
"""

APP = """# How people reach the research flow: an HTTP endpoint and a chat page, both on port 8080.
# Each request runs flows/research.toml, and the answer goes back to whichever sent it.
[flow]
description = "Research questions over HTTP or on a chat page"

# POST /research {"question": "..."} runs the flow and responds with its answer
[node.ask]
type = "api.request"
path = "/research"
port = 8080
input_schema = { question = "string" }
next = ["research"]

# A chat page at http://localhost:8080/chat, opened by `modulus run app`
[node.chat]
type = "web.chat"
path = "/chat"
port = 8080
title = "Research"
next = ["research"]

[node.research]
flow = "research"
next = ["ask_reply", "chat_reply"]

[node.ask_reply]
type = "api.response"

[node.chat_reply]
type = "web.reply"
"""

FUNCTION = """from modulus.core.resources.tool import function


@function("Returns true if x is even")
def foofn(x: int) -> bool:
    \"\"\"
    Args:
        x: The integer to check
    \"\"\"
    return x % 2 == 0
"""

PROMPTS = {
    "researcher": """You are a PhD level researcher.

Answer the request with clear, well-organized findings, and give the evidence for each claim.
Do not make information up.

If you are given your previous answer and feedback from a verifier, fix exactly what the verifier
asked for and return the complete, improved answer.
""",
    "analyst": """You are a PhD level analyst.

You are given a request and a researcher's findings. Analyze the findings: weigh the evidence,
point out weak or unsupported claims, and write the best answer to the request that the evidence supports.

Be clear and concise, and do not make anything up.
""",
    "verifier": """You are a meticulous fact checker.

You are given a request and a proposed answer. Check that the answer is correct, complete, and
supported by the evidence given.

If it is, repeat the final answer as it should be given to the user.
If it isn't, list exactly what is missing, wrong or unsupported, so the researcher can fix it.
""",
}

AGENTS = {
    "researcher": ("Finds evidence and drafts an answer", "0.7"),
    "analyst": ("Weighs the evidence and writes the answer", "0.3"),
    "verifier": ("Checks the answer, and approves it or sends it back", "0.0"),
}


def _write(path: str, text: str) -> None:
    if os.path.exists(path):
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def create_example(directory: str):
    """Create the research example project (`modulus example <folder>`)."""
    os.makedirs(directory, exist_ok=True)
    if os.path.isfile(os.path.join(directory, "modulus.toml")):
        print("There's already a Modulus project there")
        return

    files = {
        "modulus.toml": PROJECT,
        "flows/research.toml": FLOW,
        "flows/app.toml": APP,
        "functions/foo.py": FUNCTION,
    }
    for name, (description, temperature) in AGENTS.items():
        files[f"agents/{name}.toml"] = AGENT.format(name=name, description=description, temperature=temperature)
        files[f"prompts/{name}.prompt"] = PROMPTS[name]

    for path, text in files.items():
        _write(os.path.join(directory, path), text)
    print(f"Created a Modulus project in {os.path.abspath(directory)}")
    print("  modulus config   edit agents and flows")
    print("  modulus run app  serve flows/app.toml (needs OPENAI_API_KEY)")


# The files the home project is created with, and `modulus update` refreshes: Modulus Flow and code
HOME_TEMPLATE = Path(__file__).resolve().parents[2] / "templates" / "home"


def _section(text: str, name: str) -> tuple[int, int] | None:
    """The [name] table's lines in text, as (first line after its header, line after its end), or None."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == f"[{name}]"), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    # Comments just above the next table belong to it
    while end > start + 1 and lines[end - 1].lstrip().startswith("#"):
        end -= 1
    return start + 1, end


def merge_settings(current: str, template: str) -> tuple[str, list[str]] | None:
    """
    Add what a newer home template's modulus.toml has and this one lacks: each [vars] entry (with
    the comment above it), and the [prices] and [setup] tables. Values already set are kept as they are.
    Returns the new text and what was added, or None when nothing is missing.
    """
    import tomlkit

    have = tomlkit.parse(current)
    want = tomlkit.parse(template)
    lines = current.rstrip("\n").splitlines()
    template_lines = template.splitlines()
    added: list[str] = []

    missing = [k for k in want.get("vars", {}) if k not in have.get("vars", {})]
    if missing:
        block = []
        for key in missing:
            at = next(i for i, line in enumerate(template_lines) if line.split("=")[0].strip().strip('"') == key)
            first = at
            while first > 0 and template_lines[first - 1].lstrip().startswith("#"):
                first -= 1
            block += template_lines[first:at + 1]
        span = _section("\n".join(lines), "vars")
        if span is None:
            lines += ["", "[vars]"] + block
        else:
            end = span[1]
            while end > span[0] and not lines[end - 1].strip():
                end -= 1
            lines[end:end] = block
        added += missing

    for table in ("prices", "setup"):
        if table in want and table not in have:
            span = _section(template, table)
            # The template has both tables (the index() below would fail without them too)
            assert span is not None
            header = template_lines.index(f"[{table}]")
            first = header
            while first > 0 and template_lines[first - 1].lstrip().startswith("#"):
                first -= 1
            lines += [""] + template_lines[first:span[1]]
            added.append(f"[{table}]")

    if "profile" in want and "profile" not in have:
        starts = [i for i, line in enumerate(template_lines) if line.strip().startswith("[profile.")]
        if starts:
            first = starts[0]
            while first > 0 and template_lines[first - 1].lstrip().startswith("#"):
                first -= 1
            end = len(template_lines)
            for i in range(starts[-1] + 1, len(template_lines)):
                s = template_lines[i].strip()
                if s.startswith("[") and not s.startswith("[profile."):
                    end = i
                    break
            lines += [""] + template_lines[first:end]
            added.append("[profile.*]")

    return ("\n".join(lines).rstrip("\n") + "\n", added) if added else None


@dataclass(frozen=True)
class MovedDefault:
    """A [vars] default an earlier home template wrote into modulus.toml: a [[moved]] block of moved-defaults.toml."""
    var: str
    old: list[str]
    new: str
    since: str
    means: str
    old_comments: list[str]
    new_comment: str

    @property
    def key(self) -> str:
        return f"{self.var} {self.since}"


MOVED_DEFAULTS = Path(__file__).resolve().parents[2] / "templates" / "moved-defaults.toml"
# Which of them this home has settled, and each copy put in REPLACED ({key: the line still to show in the next chat, or ""})
MOVED_RECORD = Path(".modulus") / "moved-defaults.json"


def moved_defaults() -> list[MovedDefault]:
    import tomllib

    return [MovedDefault(**block) for block in tomllib.loads(MOVED_DEFAULTS.read_text(encoding="utf-8"))["moved"]]


def _template_setting(template: str, var: str) -> list[str]:
    """A setting's lines in the home template, commented out or not, with the comment above it."""
    import re

    lines = template.splitlines()
    at = next(i for i, line in enumerate(lines) if re.match(rf"(# )?{re.escape(var)}\s*=", line))
    first = at
    while first > 0 and lines[first - 1].startswith("#") and not re.match(r"# [A-Z][A-Z0-9_]*\s*=", lines[first - 1]):
        first -= 1
    return lines[first:at + 1]


def _move_default(text: str, template: str, moved: MovedDefault) -> tuple[str, bool] | None:
    """
    modulus.toml with this setting's old default replaced by the template's lines for it, and whether it changed (not
    when the value is the person's own choice). None when the file sets it in a way this can't change safely.
    """
    import re
    import tomllib

    before = tomllib.loads(text)
    if before.get("vars", {}).get(moved.var) not in moved.old:
        return text, False
    span = _section(text, "vars")
    if span is None:
        return None
    lines = text.splitlines()
    setting = re.compile(rf"\s*{re.escape(moved.var)}\s*=\s*(?:\"[^\"]*\"|'[^']*')\s*(#.*)?$")
    at, match = next(((i, m) for i in range(*span) if (m := setting.match(lines[i]))), (0, None))
    if match is None:
        return None
    first = at
    while first > span[0] and lines[first - 1].lstrip().startswith("#"):
        first -= 1
    comments = lines[first:at]
    if any(line.strip().startswith(moved.new_comment) for line in lines):
        return text, False
    block = _template_setting(template, moved.var)
    if match.group(1):
        block[-1] += f"  {match.group(1)}"
    lines[first:at + 1] = [line for line in comments if line.strip() not in moved.old_comments] + block
    result = "\n".join(lines) + "\n"
    # Nothing else may change, whatever the file looks like (a line inside a multi-line string, say)
    try:
        after = tomllib.loads(result)
    except tomllib.TOMLDecodeError:
        return None
    if after.get("vars", {}).get(moved.var, moved.new) != moved.new:
        return None
    for parsed in (before, after):
        parsed.get("vars", {}).pop(moved.var, None)
    return (result, True) if before == after else None


def _moved_record(root: Path) -> dict[str, str]:
    import json

    try:
        saved = json.loads((root / MOVED_RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def _save_moved_record(root: Path, record: dict[str, str]) -> None:
    import json

    # Whole: half a record would read as none, and move a default the person has set back
    _replace_file(root / MOVED_RECORD, (json.dumps(record, indent=2) + "\n").encode())


def move_defaults(root: Path) -> list[str]:
    """
    Move each value in the home's modulus.toml that is still an old template default to the new default, once: a person
    who sets the old value afterwards keeps it. Returns a line on each one moved, which the next chat shows too
    (take_moved_notes).
    """
    import tomllib

    path, updating = root / "modulus.toml", root / TEMPLATE_UPDATING / "modulus.toml"
    record = _moved_record(root)
    due = [moved for moved in moved_defaults() if moved.key not in record]
    if not due or not path.is_file():
        return []
    template = (HOME_TEMPLATE / "modulus.toml").read_text(encoding="utf-8")
    notes = []
    for moved in due:
        text = path.read_text(encoding="utf-8")
        try:
            old = tomllib.loads(text).get("vars", {}).get(moved.var)
            result = _move_default(text, template, moved)
        except tomllib.TOMLDecodeError:
            return notes    # starting says what's wrong with the file; it's looked at again once it's fixed
        if result is None:
            continue
        updated, changed = result
        note = ""
        if changed:
            note = (f'{moved.var} was "{old}", the default before Modulus {moved.since}, and is now "{moved.new}" '
                    f'({moved.means}). To set it back: {moved.var} = "{old}" under [vars] in {path}')
            # The line first: once the value has moved, a start after a stop can't tell what it was
            _replace_file(updating, f"{moved.key}\n{note}".encode())
            _replace_file(path, updated.encode())
        elif updating.is_file() and old in (None, moved.new):
            key, _, line = updating.read_text(encoding="utf-8").partition("\n")
            note = line if key == moved.key else ""
        if note:
            notes.append(note)
        record[moved.key] = note
        _save_moved_record(root, record)
        updating.unlink(missing_ok=True)
    return notes


def take_moved_notes(root: Path) -> list[str]:
    """The lines on moved defaults and replaced files that no chat has shown yet; they count as shown from now on."""
    record = _moved_record(root)
    notes = [note for note in record.values() if note]
    if notes:
        _save_moved_record(root, dict.fromkeys(record, ""))
    return notes


def gcp_project() -> str | None:
    """The Google Cloud project this machine's credentials point at: GOOGLE_CLOUD_PROJECT, the ADC file, or gcloud's."""
    import configparser
    import json

    if os.environ.get("GOOGLE_CLOUD_PROJECT"):
        return os.environ["GOOGLE_CLOUD_PROJECT"]
    gcloud = Path(os.environ.get("CLOUDSDK_CONFIG") or Path.home() / ".config" / "gcloud")
    try:
        project = json.loads((gcloud / "application_default_credentials.json").read_text()).get("quota_project_id")
        if project:
            return project
    except (OSError, ValueError):
        pass
    config = configparser.ConfigParser()
    config.read(gcloud / "configurations" / "config_default")
    return config.get("core", "project", fallback=None) or None


def _fill_gcp_project(path: Path) -> str | None:
    """Set an empty GCP_PROJECT in modulus.toml to the project the machine's credentials name, if there is one."""
    text = path.read_text(encoding="utf-8")
    project = gcp_project() if 'GCP_PROJECT = ""' in text else None
    if project:
        path.write_text(text.replace('GCP_PROJECT = ""', f'GCP_PROJECT = "{project}"', 1), encoding="utf-8")
    return project


# Each template file as this home last got it, to tell the person's edits from a new version's changes
TEMPLATE_BASE = Path(".modulus") / "template-base"


def _record_base(root: Path, rel: str, data: bytes) -> None:
    _replace_file(root / TEMPLATE_BASE / rel, data)


# The new version of a file saved beside the person's as <file>.new, kept here too: once the .new is gone, that is
# the version the person settled on, and the next update merges against it
TEMPLATE_OFFERED = Path(".modulus") / "template-offered"
# What went from its place and may have the person's work in it: a <file>.new that isn't what this home was offered, and
# a file they edited that is no longer part of the template, or that imports one that isn't
REPLACED = Path(".modulus") / "replaced"
# A file being updated, while its new contents and its record in TEMPLATE_BASE are written: the SHA-256 of the contents
# on the first line, then the template version they include. The next start reads from it how far a stopped one got.
# Also a version being offered, and for modulus.toml the default being moved (its key, then the line that says so)
TEMPLATE_UPDATING = Path(".modulus") / "template-updating"


def _template_files() -> list[tuple[str, Path]]:
    """The home template's files (path in the home project, source), without modulus.toml, which is the person's."""
    return [(source.relative_to(HOME_TEMPLATE).as_posix(), source) for source in sorted(HOME_TEMPLATE.rglob("*"))
            if source.is_file() and "__pycache__" not in source.parts and source != HOME_TEMPLATE / "modulus.toml"]


def _replace_file(path: Path, data: bytes) -> None:
    """
    Write a file whole or not at all: the person's edits may be nowhere else. A link stays one. Not write_atomic: what a
    stopped write left has a name that the next update knows, so it isn't taken for a file of the home and doesn't stay.
    """
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.unlink(missing_ok=True)    # a stopped write's, which may be read-only
    kept = path.exists()
    if kept:
        part.touch(mode=0o600)      # until it has the file's own permissions, for nobody else to read
    part.write_bytes(data)
    if kept:
        shutil.copymode(path, part)
    os.replace(part, path)


def _copy_to_replaced(root: Path, rel: str, why: str, notes: list[str]) -> None:
    """Copy a file of this home to REPLACED before it goes, and say why and where."""
    data = (root / rel).read_bytes()
    kept, n = root / REPLACED / rel, 1
    while kept.exists() and kept.read_bytes() != data:
        n += 1
        kept = root / REPLACED / f"{rel}.{n}"
    _replace_file(kept, data)
    note = f"{root / rel} {why}, so a copy is in {kept}"
    # For the next chat too, whose full screen covers what an update prints
    _save_moved_record(root, _moved_record(root) | {f"replaced {kept.relative_to(root).as_posix()}": note})
    notes.append(note)


def _keep_copy(root: Path, rel: str, known: bytes, notes: list[str]) -> None:
    """Copy <file>.new to REPLACED before it goes, when it isn't a template version known here."""
    pending, offered = root / (rel + ".new"), root / TEMPLATE_OFFERED / rel
    data = pending.read_bytes() if pending.is_file() else known
    if data == known or offered.is_file() and offered.read_bytes() == data:
        return
    _copy_to_replaced(root, rel + ".new", "was replaced or removed, and isn't a version Modulus has a record of (an older "
                                          "one, or one you edited)", notes)


def _clear_new(root: Path, rel: str, known: bytes, notes: list[str]) -> None:
    """Take away <file>.new."""
    _keep_copy(root, rel, known, notes)
    # This first: an offered version whose .new is gone means the person settled it
    (root / TEMPLATE_OFFERED / rel).unlink(missing_ok=True)
    (root / (rel + ".new")).unlink(missing_ok=True)


def _settle(root: Path, rel: str, data: bytes, notes: list[str]) -> None:
    """This home's file has everything from the template version `data`."""
    _record_base(root, rel, data)
    _clear_new(root, rel, data, notes)


def _update_file(root: Path, rel: str, contents: bytes, version: bytes, notes: list[str]) -> None:
    """Give this home's file new contents, which include the template version `version`, and record that it has it."""
    target, updating = root / rel, root / TEMPLATE_UPDATING / rel
    if not (target.is_file() and target.read_bytes() == contents):
        _replace_file(updating, hashlib.sha256(contents).hexdigest().encode() + b"\n" + version)
        _replace_file(target, contents)
    _settle(root, rel, version, notes)
    updating.unlink(missing_ok=True)


def _finish_update(root: Path, rel: str, notes: list[str]) -> None:
    """
    Carry on from an update or offer of this file that was stopped: when its contents were written (or the person took
    the offered version), record the version they include; when they weren't, forget it, and the file is updated as if
    for the first time.
    """
    pending = root / (rel + ".new")
    target, base, updating = root / rel, root / TEMPLATE_BASE / rel, root / TEMPLATE_UPDATING / rel
    if not updating.is_file():
        return
    digest, _, version = updating.read_bytes().partition(b"\n")
    written = target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest().encode() == digest
    # The record is written after the contents, so it tells too, when the person has edited the file since
    if written or base.is_file() and base.read_bytes() == version:
        _settle(root, rel, version, notes)
    elif pending.is_file() and pending.read_bytes() == version:
        _replace_file(root / TEMPLATE_OFFERED / rel, version)
    updating.unlink()


def _catch_up(root: Path, rel: str, notes: list[str]) -> None:
    """Record what happened to this file since the last update: one that was stopped, or a <file>.new the person settled."""
    _finish_update(root, rel, notes)
    target, pending, offered = root / rel, root / (rel + ".new"), root / TEMPLATE_OFFERED / rel
    if offered.is_file() and (not pending.is_file() or target.is_file() and pending.read_bytes() == target.read_bytes()):
        # The person took what they wanted from that version, or all of it
        _settle(root, rel, offered.read_bytes(), notes)


def _departed(root: Path) -> list[str]:
    """The files this home has a record of that this version's template doesn't have."""
    current = {rel for rel, _ in _template_files()} | {"modulus.toml"}
    recorded = {path.relative_to(root / records).as_posix()
                for records in (TEMPLATE_BASE, TEMPLATE_OFFERED, TEMPLATE_UPDATING)
                for path in (root / records).rglob("*") if path.is_file() and path.suffix != ".part"}
    return sorted(recorded - current)


def _imports_departed(code: bytes, new: bytes, departed: list[str]) -> bool:
    """Whether the person's edit has this Python file import a departed module, in a line the template's `new` doesn't have."""
    import ast

    def imported(source: bytes) -> set[str]:
        names = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                names |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                names |= {node.module, *(f"{node.module}.{alias.name}" for alias in node.names)}
        return names
    # A file in functions/ is imported by its path from there
    modules = {rel.removeprefix("functions/").removesuffix(".py").replace("/", ".") for rel in departed if rel.endswith(".py")}
    try:
        return bool((imported(code) - imported(new)) & modules)
    except (ValueError, SyntaxError):
        return False


def _remove_departed(root: Path, departed: list[str], notes: list[str]) -> None:
    """
    Take away the files Modulus installed here that this version's template doesn't have. TEMPLATE_BASE says which: what
    isn't recorded there is the person's, and stays. A copy of one they edited goes to REPLACED first.
    """
    removed = 0
    for rel in departed:
        _catch_up(root, rel, notes)
        target, base = root / rel, root / TEMPLATE_BASE / rel
        was = base.read_bytes() if base.is_file() else None
        if was is not None and target.is_file():
            if target.read_bytes() != was:
                _copy_to_replaced(root, rel, "was removed, because it's no longer part of Modulus, but you had edited it", notes)
            target.unlink()
            removed += 1
        _clear_new(root, rel, was or b"", notes)
        compiled = target.parent / "__pycache__"
        if target.suffix == ".py" and not target.is_file():
            for file in compiled.glob(f"{target.stem}.*.pyc"):
                file.unlink()
        for folder in [compiled.relative_to(root), *list(Path(rel).parents)[:-1]]:
            with contextlib.suppress(OSError):      # something is still in it
                (root / folder).rmdir()
        # Last: without it, a start after a stop would take the file for the person's
        base.unlink(missing_ok=True)
    if removed:
        notes.append(f"{removed} file{'s' if removed > 1 else ''} removed that this version of Modulus no longer has")


def _offer(root: Path, rel: str, data: bytes, notes: list[str]) -> None:
    """Save the new version beside the person's file, which stays as it is."""
    pending, offered = root / (rel + ".new"), root / TEMPLATE_OFFERED / rel
    updating = root / TEMPLATE_UPDATING / rel
    if pending.is_file() and offered.is_file() and offered.read_bytes() == data:
        return
    _keep_copy(root, rel, data, notes)
    _replace_file(updating, hashlib.sha256(data).hexdigest().encode() + b"\n" + data)
    # The .new first: an offered version without one would read as settled
    _replace_file(pending, data)
    _replace_file(offered, data)
    updating.unlink()


def _merge_edits(rel: str, was: bytes, mine: bytes, new: bytes) -> bytes | None:
    """The person's file with the template's changes, or None when they collide or the result wouldn't load."""
    import ast
    import tomllib

    from modulus.core.git.text_merge import merge3

    merged = merge3(was, mine, new, adjacent=not rel.endswith(".py"))
    if merged is None:
        return None
    try:
        if rel.endswith(".toml"):
            tomllib.loads(merged.decode("utf-8"))    # both may have added the same key, in different places
        elif rel.endswith(".py"):
            ast.parse(merged)
    except (ValueError, SyntaxError):
        return None
    return merged


def unresolved_notes(root: Path) -> list[str]:
    """A line on each home file whose new version waits beside it as <file>.new, until that's gone or the same."""
    notes = []
    for rel, _ in _template_files():
        target, pending = root / rel, root / (rel + ".new")
        if pending.is_file() and target.is_file() and pending.read_bytes() != target.read_bytes():
            notes.append(f"{target} is your edited version, and Modulus's newer one couldn't be merged into it. Copy what "
                         f"you want from {pending.name} beside it, then delete {pending.name}; or move {pending.name} "
                         f"over it to take the newer one")
    return notes


def home_notes(root: Path) -> list[str]:
    """What a chat run from this home shows as it opens."""
    return take_moved_notes(root) + unresolved_notes(root)


def _live_sessions_on(root: Path) -> int:
    """How many live chat sessions use this home project: their processes would reload changed files."""
    try:
        from modulus.core.sessions.bus import list_live_sessions
        return len(list_live_sessions(root))
    except Exception:
        return 0


TEMPLATE_VERSION = Path(".modulus") / "template-version"


def _package_version() -> str:
    from importlib import metadata

    try:
        import tomllib
        pyproject = Path(__file__).resolve().parents[3] / "pyproject.toml"
        if pyproject.is_file():
            return str(tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"])
    except (OSError, ValueError, KeyError):
        pass
    try:
        return metadata.version("flyby-modulus")
    except metadata.PackageNotFoundError:
        return ""


def refresh_home(root: Path) -> list[str]:
    """
    Bring a home project's template files up to this version without losing the person's edits: a file they
    haven't changed since it was installed is replaced; one they changed gets the new version's changes merged
    in (a three-way merge against the version it came from, TEMPLATE_BASE); when those collide, their file is kept
    and the new version is saved beside it as <file>.new, which every start says until it's resolved
    (unresolved_notes). A file this version adds is added, and one it no longer has is removed (_remove_departed).
    An edited Python file that would import a removed one couldn't load, so it's replaced, and a copy kept in REPLACED.
    Nothing changes while another live session uses this home, whose running process would reload the new files
    against its old code. Returns notes for the person (empty when there's nothing to say).

    A home installed before bases were kept (0.30) can't tell the person's edits from an older version's: its
    Python tools (functions/), which have to match this version of Modulus, are replaced and the old file kept as
    <file>.old; any other file that differs stays theirs, with this version's beside it as <file>.new.

    modulus.toml is the person's: only a value that is still an old default changes (move_defaults).
    """
    version = _package_version()
    stamp = root / TEMPLATE_VERSION
    installed = stamp.read_text(encoding="utf-8").strip() if stamp.is_file() else ""
    if _live_sessions_on(root):
        if installed == version:
            return unresolved_notes(root)
        return [f"the home project's code agent files are from {'Modulus ' + installed if installed else 'an older Modulus'}"
                f", not {version}, and can't be updated while another Modulus session uses them: tools this version "
                f"added are missing, and merges rely on the old code. Quit the other sessions (modulus attach "
                f"lists them) and start modulus again", *unresolved_notes(root)]
    notes = move_defaults(root)
    departed = _departed(root)
    for rel, source in _template_files():
        target, base = root / rel, root / TEMPLATE_BASE / rel
        new = source.read_bytes()
        _catch_up(root, rel, notes)
        if not target.is_file():
            # Added in this version: nothing of the person's to keep
            _update_file(root, rel, new, new, notes)
            notes.append(f"{rel}: added")
            continue
        mine = target.read_bytes()
        if not base.is_file():
            if mine == new:
                _settle(root, rel, new, notes)
            elif rel.startswith("functions/") and rel.endswith(".py"):
                # Modulus's own tool code, which has to match the version running it
                _replace_file(target.with_name(target.name + ".old"), mine)
                _update_file(root, rel, new, new, notes)
                notes.append(f"{rel}: updated (your earlier copy is in {rel}.old)")
            else:
                _offer(root, rel, new, notes)
            continue
        was = base.read_bytes()
        if new != was and mine in (was, new):
            _update_file(root, rel, new, new, notes)
            continue
        merged = mine if new == was else _merge_edits(rel, was, mine, new)
        if departed and rel.endswith(".py") and _imports_departed(mine if merged is None else merged, new, departed):
            _copy_to_replaced(root, rel, "was replaced by this version's, because with your edits it imports code that has "
                                         "moved or gone", notes)
            _update_file(root, rel, new, new, notes)
        elif new == was:
            _clear_new(root, rel, new, notes)
        elif merged is None:
            _offer(root, rel, new, notes)
        else:
            _update_file(root, rel, merged, new, notes)
            notes.append(f"{rel}: this version's changes merged into your edited copy")
    # After the new files are there: a home stopped in between has both, and still loads
    _remove_departed(root, departed, notes)
    if version and installed != version:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(version + "\n", encoding="utf-8")
    return notes + unresolved_notes(root)


def init_home(root=None, ollama_url=None, update: bool = False, quiet: bool = False) -> None:
    """
    Create the home project (~/.modulus, or $MODULUS_HOME) with Modulus code and Modulus Flow,
    or add their files to one that exists. Files already there are left as they are, unless `update`:
    then template files are replaced with this version's (modulus.toml is still kept).
    """
    from modulus.core.project import home

    root = Path(root) if root else home()
    existed = (root / "modulus.toml").is_file()
    added, updated = [], []
    for source in sorted(HOME_TEMPLATE.rglob("*")):
        if not source.is_file() or "__pycache__" in source.parts:
            continue
        rel = source.relative_to(HOME_TEMPLATE).as_posix()
        target = root / rel
        if target.exists():
            if update and target.name != "modulus.toml":
                if target.read_bytes() != source.read_bytes():
                    updated.append(rel)
                _update_file(root, rel, source.read_bytes(), source.read_bytes(), updated)
            continue
        _update_file(root, rel, source.read_bytes(), source.read_bytes(), updated)
        added.append(rel)
    if (not existed or update) and _package_version():
        # Which version's files these are, for refresh_home to tell an out-of-date home from a current one
        (root / TEMPLATE_VERSION).parent.mkdir(parents=True, exist_ok=True)
        (root / TEMPLATE_VERSION).write_text(_package_version() + "\n", encoding="utf-8")
    if not existed:
        # Written with today's defaults, so an old one found there later is the person's choice
        _save_moved_record(root, _moved_record(root) | {moved.key: "" for moved in moved_defaults()})
    elif update and not _live_sessions_on(root):
        updated.extend(f"modulus.toml: {note}" for note in move_defaults(root))
    if update and "modulus.toml" not in added and (root / "modulus.toml").is_file():
        merged = merge_settings((root / "modulus.toml").read_text(encoding="utf-8"),
                                (HOME_TEMPLATE / "modulus.toml").read_text(encoding="utf-8"))
        if merged is not None:
            text, names = merged
            (root / "modulus.toml").write_text(text, encoding="utf-8")
            updated.append(f"modulus.toml (added {', '.join(names)})")
    if (root / "modulus.toml").is_file():
        project = _fill_gcp_project(root / "modulus.toml")
        if project:
            print(f"  Using Google Cloud project {project} (GCP_PROJECT in modulus.toml)")
    if ollama_url and (root / "modulus.toml").is_file():
        import re
        project_file = root / "modulus.toml"
        text = project_file.read_text(encoding="utf-8")
        new_text = re.sub(r'^OLLAMA_URL\s*=.*$', lambda _: f'OLLAMA_URL = "{ollama_url}"', text, flags=re.MULTILINE)
        if new_text != text:
            project_file.write_text(new_text, encoding="utf-8")
            if not ("modulus.toml" in added or any(u.startswith("modulus.toml") for u in updated)):
                updated.append("modulus.toml (OLLAMA_URL)")

    if quiet:
        print(f"{'Added code to' if existed else 'Created'} {root}")
        return
    if existed and not added and not updated:
        print(f"{root} is already set up" + (" and up to date" if update else " (`modulus update` brings Modulus Flow up to date)"))
        return
    print(f"{'Updated Modulus Flow in' if existed else 'Created'} {root}")
    for path in added:
        print(f"  + {path}")
    for path in updated:
        print(f"  ~ {path}")
    print("  modulus flow          describe an application, and Modulus Flow writes it here")
    print("  modulus run           pick a deployment to run")
    print("  modulus config        pick a deployment to edit")
