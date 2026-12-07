# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os
import shutil
from pathlib import Path
from typing import List, Optional, Tuple

PROJECT = """# ============================
# Modulus project
# ============================
#   agents/        one file per agent: its prompt, LLM, tools and memory
#   flows/         how agents pass work to each other
#   deployments/   how flows are reached: API endpoints, chat pages, text inputs and outputs
#
#   modulus config   edit everything as node graphs
#   modulus run      run deployments/default.toml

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

[step.researcher]
agent = "researcher"
next = ["analyst"]

[step.analyst]
agent = "analyst"
next = ["verifier"]

[step.verifier]
agent = "verifier"
routes = [
    { label = "approved", to = "@exit", when = "The answer is correct, complete and supported by the evidence" },
    { label = "revise", to = "researcher", when = "Something is missing, wrong or unsupported" },
]
"""

DEPLOYMENT = """[deployment]
port = 8080

# POST /research {"question": "..."} runs the flow and responds with its answer
[api.ask]
path = "/research"
input = "research"
input_schema = { question = "string" }

# A chat page at http://localhost:8080/chat, opened by `modulus run`
[web.chat]
path = "/chat"
input = "research"
title = "Research"

# The flow. Each request from either of its inputs runs it, and the answer goes back to whichever sent it
[flow.research]
flow = "research"
input = ["ask", "chat"]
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


def init(directory: str):
    os.makedirs(directory, exist_ok=True)
    if os.path.isfile(os.path.join(directory, "modulus.toml")):
        print("Modulus is already initialized")
        return

    files = {
        "modulus.toml": PROJECT,
        "flows/research.toml": FLOW,
        "deployments/default.toml": DEPLOYMENT,
        "functions/foo.py": FUNCTION,
    }
    for name, (description, temperature) in AGENTS.items():
        files[f"agents/{name}.toml"] = AGENT.format(name=name, description=description, temperature=temperature)
        files[f"prompts/{name}.prompt"] = PROMPTS[name]

    for path, text in files.items():
        _write(os.path.join(directory, path), text)
    print(f"Created a Modulus project in {os.path.abspath(directory)}")
    print("  modulus config   edit agents, flows and deployments")
    print("  modulus run      serve deployments/default.toml (needs OPENAI_API_KEY)")


# The files `modulus init` puts in ~/.modulus: Modulus Flow and the coder
HOME_TEMPLATE = Path(__file__).resolve().parents[2] / "templates" / "home"


def _section(text: str, name: str) -> Optional[Tuple[int, int]]:
    """The [name] table's lines in text, as (first line after its header, line after its end), or None."""
    lines = text.splitlines()
    start = next((i for i, l in enumerate(lines) if l.strip() == f"[{name}]"), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    # Comments just above the next table belong to it
    while end > start + 1 and lines[end - 1].lstrip().startswith("#"):
        end -= 1
    return start + 1, end


def merge_settings(current: str, template: str) -> Optional[Tuple[str, List[str]]]:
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
    added: List[str] = []

    missing = [k for k in want.get("vars", {}) if k not in have.get("vars", {})]
    if missing:
        block = []
        for key in missing:
            at = next(i for i, l in enumerate(template_lines) if l.split("=")[0].strip().strip('"') == key)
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
            header = template_lines.index(f"[{table}]")
            first = header
            while first > 0 and template_lines[first - 1].lstrip().startswith("#"):
                first -= 1
            lines += [""] + template_lines[first:span[1]]
            added.append(f"[{table}]")

    if "profile" in want and "profile" not in have:
        starts = [i for i, l in enumerate(template_lines) if l.strip().startswith("[profile.")]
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


def gcp_project() -> Optional[str]:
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


def _fill_gcp_project(path: Path) -> Optional[str]:
    """Set an empty GCP_PROJECT in modulus.toml to the project the machine's credentials name, if there is one."""
    text = path.read_text(encoding="utf-8")
    project = gcp_project() if 'GCP_PROJECT = ""' in text else None
    if project:
        path.write_text(text.replace('GCP_PROJECT = ""', f'GCP_PROJECT = "{project}"', 1), encoding="utf-8")
    return project


# Superseded home-template files removed on update or migration from older installs
_RETIRED_HOME_FILES = (
    "deployments/builder.toml",
    "agents/builder.toml",
    "agents/builder_review.toml",
    "prompts/builder.prompt",
    "prompts/builder_review.prompt",
    "functions/builder.py",
)


def init_home(root=None, ollama_url=None, update: bool = False, quiet: bool = False) -> None:
    """
    Create the home project (~/.modulus, or $MODULUS_HOME) with Modulus Flow, or add Flow's
    files to one that exists. Files already there are left as they are, unless `update`:
    then Flow's files are replaced with this version's (modulus.toml is still kept).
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
    for source in sorted(HOME_TEMPLATE.rglob("*")):
        if not source.is_file() or "__pycache__" in source.parts:
            continue
        rel = source.relative_to(HOME_TEMPLATE).as_posix()
        target = root / rel
        if target.exists():
            replace = update or (migrating and rel == "flows/build.toml")
            if replace and target.name != "modulus.toml" and target.read_bytes() != source.read_bytes():
                shutil.copyfile(source, target)
                updated.append(rel)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        added.append(rel)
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
    if ollama_url and "modulus.toml" in added:
        project_file = root / "modulus.toml"
        project_file.write_text(project_file.read_text(encoding="utf-8").replace(
            'OLLAMA_URL = "http://localhost:11434"', f'OLLAMA_URL = "{ollama_url}"'), encoding="utf-8")

    if quiet:
        print(f"{'Added the coder to' if existed else 'Created'} {root}")
        return
    if existed and not added and not updated and not removed:
        print(f"{root} is already set up" + (" and up to date" if update else " (--update brings Modulus Flow up to date)"))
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
