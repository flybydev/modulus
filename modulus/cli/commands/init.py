# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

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


# Superseded home-template files removed on update or migration from older installs
_RETIRED_HOME_FILES = (
    # 0.23: deployments are gone; flows/code.toml and flows/flow.toml chat in the terminal, and the
    # work they run is flows/coding.toml and flows/building.toml
    "deployments/code.toml",
    "deployments/flow.toml",
    "flows/build.toml",
    "deployments/builder.toml",
    "agents/builder.toml",
    "agents/builder_review.toml",
    "prompts/builder.prompt",
    "prompts/builder_review.prompt",
    "functions/builder.py",
    "deployments/coder.toml",
    "agents/coder.toml",
    "agents/coder_ask.toml",
    "agents/coder_explore.toml",
    "agents/coder_quick.toml",
    "agents/coder_review.toml",
    "agents/coder_triage.toml",
    "agents/coder_worker.toml",
    "prompts/coder.prompt",
    "prompts/coder_ask.prompt",
    "prompts/coder_explore.prompt",
    "prompts/coder_quick.prompt",
    "prompts/coder_review.prompt",
    "prompts/coder_triage.prompt",
    "prompts/coder_worker.prompt",
)


def _migrate_coder_state(root: Path) -> list[str]:
    """Migrate persisted state (sessions, runs, conversation memory, CODER_SETUP) from 'coder' to 'code'."""
    import json

    migrated: list[str] = []

    # 1. Sessions: .modulus/sessions/coder.json -> .modulus/sessions/code.json
    sessions_dir = root / ".modulus" / "sessions"
    old_sessions = sessions_dir / "coder.json"
    new_sessions = sessions_dir / "code.json"
    if old_sessions.is_file():
        if not new_sessions.exists():
            old_sessions.rename(new_sessions)
        else:
            try:
                old_data = json.loads(old_sessions.read_text(encoding="utf-8"))
                new_data = json.loads(new_sessions.read_text(encoding="utf-8"))
                if isinstance(old_data, dict) and isinstance(new_data, dict):
                    merged = {**old_data, **new_data}
                    new_sessions.write_text(json.dumps(merged, indent=2), encoding="utf-8")
            except (OSError, ValueError):
                pass
            old_sessions.unlink(missing_ok=True)
        migrated.append(".modulus/sessions/code.json")

    # 2. Run history: .modulus/runs/coder/ -> .modulus/runs/code/
    old_runs = root / ".modulus" / "runs" / "coder"
    new_runs = root / ".modulus" / "runs" / "code"
    if old_runs.is_dir():
        if not new_runs.exists():
            old_runs.rename(new_runs)
        else:
            for item in old_runs.iterdir():
                dest = new_runs / item.name
                if not dest.exists():
                    shutil.move(str(item), str(dest))
            shutil.rmtree(old_runs, ignore_errors=True)
        for run_file in new_runs.glob("*.json"):
            try:
                data = json.loads(run_file.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("deployment") == "coder":
                    data["deployment"] = "code"
                    run_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
            except (OSError, ValueError):
                pass
        migrated.append(".modulus/runs/code/")

    # 3. Persisted conversation memory: .modulus/memory/conversations/coder/ -> .../code/
    old_mem = root / ".modulus" / "memory" / "conversations" / "coder"
    new_mem = root / ".modulus" / "memory" / "conversations" / "code"
    if old_mem.is_dir():
        if not new_mem.exists():
            old_mem.rename(new_mem)
        else:
            for item in old_mem.rglob("*"):
                if item.is_file():
                    rel = item.relative_to(old_mem)
                    dest = new_mem / rel
                    if not dest.exists():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(item), str(dest))
            shutil.rmtree(old_mem, ignore_errors=True)
        migrated.append(".modulus/memory/conversations/code/")

    # 4. modulus.toml: CODER_SETUP -> setup.done from home template, and setup command
    project_file = root / "modulus.toml"
    if project_file.is_file():
        import re
        import tomllib

        text = project_file.read_text(encoding="utf-8")
        updated = text
        template_setup = tomllib.loads((HOME_TEMPLATE / "modulus.toml").read_text(encoding="utf-8")).get("setup", {})
        done_var = template_setup.get("done", "")
        if done_var and "CODER_SETUP" in updated:
            if done_var not in updated:
                updated = updated.replace("CODER_SETUP", done_var)
            else:
                try:
                    parsed_vars = tomllib.loads(updated).get("vars", {})
                except tomllib.TOMLDecodeError:
                    parsed_vars = {}
                old_val = parsed_vars.get("CODER_SETUP", "")
                new_val = parsed_vars.get(done_var, "")
                if old_val and not new_val:
                    updated = re.sub(
                        rf'^({re.escape(done_var)}\s*=\s*)""\s*$',
                        rf'\1"{old_val}"',
                        updated,
                        flags=re.MULTILINE,
                    )
                updated = re.sub(r'^CODER_SETUP\s*=.*\n?', "", updated, flags=re.MULTILINE)
                updated = updated.replace('done = "CODER_SETUP"', f'done = "{done_var}"')
        if 'command = "modulus code --setup"' in updated:
            updated = updated.replace('command = "modulus code --setup"', 'command = "modulus --setup"')
        if updated != text:
            project_file.write_text(updated, encoding="utf-8")
            migrated.append("modulus.toml (migrated CODER_SETUP)")

    return migrated


# Each template file as this home last got it, to tell the person's edits from a new version's changes
TEMPLATE_BASE = Path(".modulus") / "template-base"


def _record_base(root: Path, rel: str, data: bytes) -> None:
    _replace_file(root / TEMPLATE_BASE / rel, data)


# The new version of a file saved beside the person's as <file>.new, kept here too: once the .new is gone, that is
# the version the person settled on, and the next update merges against it
TEMPLATE_OFFERED = Path(".modulus") / "template-offered"
# A <file>.new cleared away that isn't what this home was offered, such as one the person edited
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
    """Write a file whole or not at all: the person's edits may be nowhere else. A link stays one."""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.unlink(missing_ok=True)    # a stopped write's, which may be read-only
    part.write_bytes(data)
    if path.exists():
        shutil.copymode(path, part)
    os.replace(part, path)


def _keep_copy(root: Path, rel: str, known: bytes, notes: list[str]) -> None:
    """Copy <file>.new to REPLACED before it goes, when it isn't a template version known here, and say where."""
    pending, offered = root / (rel + ".new"), root / TEMPLATE_OFFERED / rel
    data = pending.read_bytes() if pending.is_file() else known
    if data == known or offered.is_file() and offered.read_bytes() == data:
        return
    kept, n = root / REPLACED / (rel + ".new"), 1
    while kept.exists() and kept.read_bytes() != data:
        n += 1
        kept = root / REPLACED / f"{rel}.new.{n}"
    _replace_file(kept, data)
    note = (f"{pending} was replaced or removed, and isn't a version Modulus has a record of (an older one, or one you "
            f"edited), so a copy is in {kept}")
    # For the next chat too, whose full screen covers what an update prints
    _save_moved_record(root, _moved_record(root) | {f"replaced {kept.relative_to(root).as_posix()}": note})
    notes.append(note)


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

    from modulus.core.merge import merge3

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
        from modulus.core.session_bus import list_live_sessions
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
    (unresolved_notes). A file this version adds is added. Nothing changes while another live session uses this home,
    whose running process would reload the new files against its old code. Returns notes for the person (empty
    when there's nothing to say).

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
    for rel, source in _template_files():
        target, base, offered = root / rel, root / TEMPLATE_BASE / rel, root / TEMPLATE_OFFERED / rel
        new = source.read_bytes()
        _finish_update(root, rel, notes)
        pending = root / (rel + ".new")
        if offered.is_file() and (not pending.is_file() or target.is_file() and pending.read_bytes() == target.read_bytes()):
            # The person took what they wanted from that version, or all of it
            _settle(root, rel, offered.read_bytes(), notes)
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
        if new == was:
            _clear_new(root, rel, new, notes)
            continue
        if mine in (was, new):
            _update_file(root, rel, new, new, notes)
            continue
        merged = _merge_edits(rel, was, mine, new)
        if merged is None:
            _offer(root, rel, new, notes)
        else:
            _update_file(root, rel, merged, new, notes)
            notes.append(f"{rel}: this version's changes merged into your edited copy")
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
    migrating = any((root / p).is_file() for p in _RETIRED_HOME_FILES)
    added, updated, removed = [], [], []
    if update or migrating:
        for rel in _RETIRED_HOME_FILES:
            stale = root / rel
            if stale.is_file():
                stale.unlink()
                removed.append(rel)
        updated.extend(_migrate_coder_state(root))
    for source in sorted(HOME_TEMPLATE.rglob("*")):
        if not source.is_file() or "__pycache__" in source.parts:
            continue
        rel = source.relative_to(HOME_TEMPLATE).as_posix()
        target = root / rel
        if target.exists():
            replace = update or (
                migrating
                and (
                    rel in ("flows/building.toml", "flows/coding.toml", "flows/code.toml", "flows/flow.toml",
                            "functions/code.py")
                    or rel.startswith("functions/code_tools/")
                )
            )
            if replace and target.name != "modulus.toml":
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
    if existed and not added and not updated and not removed:
        print(f"{root} is already set up" + (" and up to date" if update else " (`modulus update` brings Modulus Flow up to date)"))
        return
    print(f"{'Updated Modulus Flow in' if existed else 'Created'} {root}")
    for path in added:
        print(f"  + {path}")
    for path in updated:
        print(f"  ~ {path}")
    for path in removed:
        print(f"  - {path}")
    print("  modulus flow          describe an application, and Modulus Flow writes it here")
    print("  modulus run           pick a deployment to run")
    print("  modulus config        pick a deployment to edit")
