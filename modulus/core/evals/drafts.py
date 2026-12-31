# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Turn failed runs and crash logs into draft eval TOML files.

Drafts are always written with `draft = true` so `load_eval` refuses to execute them
until a human reviews the prompts, adds real checks, and removes `draft = true`.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from modulus.core.crash import list_crashes, scrub_secrets
from modulus.core.evals.runner import EvalError
from modulus.core.process import is_pid_alive

VALID_SOURCES = ("all", "runs", "crashes")


@dataclass
class DraftCase:
    name: str
    input: str
    source: str           # "run" or "crash"
    source_id: str
    flow: str
    reason: str
    timestamp: str = ""


@dataclass
class CrashNote:
    crash_id: str
    timestamp: str
    command: str
    exception: str


def _safe_name(prefix: str, raw_id: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_id).strip("_")
    return f"{prefix}_{cleaned[:32] or 'case'}"


def _one_line(text: str, limit: int = 140) -> str:
    collapsed = " ".join(text.split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 3] + "..."


def _prompt_from_command(command: str | list[str]) -> str | None:
    """Extract the -p/--print prompt from a saved CLI command line, if present."""
    if isinstance(command, list):
        tokens = [scrub_secrets(str(t)) for t in command]
    else:
        try:
            tokens = shlex.split(scrub_secrets(command))
        except ValueError:
            return None
    for idx, token in enumerate(tokens):
        if token in ("-p", "--print") and idx + 1 < len(tokens):
            return tokens[idx + 1].strip() or None
        if token.startswith("--print="):
            return token.split("=", 1)[1].strip() or None
    return None


def _error_text(err: Any) -> str:
    if isinstance(err, dict):
        return str(err.get("message") or "").strip()
    return str(err or "").strip()


def draft_from_run(run: dict[str, Any], deployment: str | None = None) -> DraftCase | None:
    """Turn a failed run (or interrupted run with an error) into a draft eval case, or None."""
    status = str(run.get("status") or "")
    err_text = _error_text(run.get("error"))
    if status == "failed":
        pass
    elif status == "interrupted" and err_text:
        pass
    else:
        return None
    prompt = scrub_secrets(str(run.get("text") or "")).strip()
    if not prompt:
        return None
    run_id = str(run.get("id") or "unknown")
    flow = deployment or str(run.get("node") or "code")
    reason = f"{status} run {run_id}: {_one_line(scrub_secrets(err_text or status))}"
    timestamp = str(run.get("updated") or run.get("started") or "")
    return DraftCase(
        name=_safe_name("run", run_id),
        input=prompt,
        source="run",
        source_id=run_id,
        flow=flow,
        reason=reason,
        timestamp=timestamp,
    )


def draft_from_crash(crash: dict[str, Any], flow: str = "code") -> DraftCase | None:
    """Turn a crash log dict into a draft eval case when a -p/--print prompt is recoverable."""
    crash_id = str(crash.get("id") or "unknown")
    exc_type = str(crash.get("exception_type") or "Exception")
    exc_msg = _one_line(scrub_secrets(str(crash.get("exception_message") or "")))
    raw_command = crash.get("command")
    extracted = _prompt_from_command(raw_command) if isinstance(raw_command, (str, list)) else None
    if not extracted:
        return None
    reason = f"crash {crash_id} ({exc_type}: {exc_msg})"
    timestamp = str(crash.get("timestamp") or "")
    return DraftCase(
        name=_safe_name("crash", crash_id),
        input=extracted,
        source="crash",
        source_id=crash_id,
        flow=flow,
        reason=reason,
        timestamp=timestamp,
    )


def _crash_note(crash: dict[str, Any]) -> CrashNote:
    crash_id = str(crash.get("id") or "unknown")
    exc_type = str(crash.get("exception_type") or "Exception")
    exc_msg = _one_line(scrub_secrets(str(crash.get("exception_message") or "")))
    raw_cmd = crash.get("command")
    cmd_str = " ".join(str(t) for t in raw_cmd) if isinstance(raw_cmd, list) else str(raw_cmd or "")
    return CrashNote(
        crash_id=crash_id,
        timestamp=str(crash.get("timestamp") or ""),
        command=_one_line(scrub_secrets(cmd_str)),
        exception=f"{exc_type}: {exc_msg}",
    )


def _load_failed_runs(project_root: Path, deployment: str | None = None, limit: int = 10) -> list[DraftCase]:
    base = project_root / ".modulus" / "runs"
    if not base.is_dir():
        return []
    dep_dirs = [base / deployment] if deployment else sorted(p for p in base.iterdir() if p.is_dir())
    records: list[tuple[float, str, dict[str, Any]]] = []
    for dep_dir in dep_dirs:
        if not dep_dir.is_dir():
            continue
        dep_name = dep_dir.name
        for path in dep_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            status = str(data.get("status") or "")
            pid = data.get("pid")
            if status == "running" and (not isinstance(pid, int) or not is_pid_alive(pid)):
                status = "interrupted"
            if status == "failed" or (status == "interrupted" and _error_text(data.get("error"))):
                merged = {**data, "status": status}
                mtime = float(data.get("updated") or data.get("started") or path.stat().st_mtime)
                records.append((mtime, dep_name, merged))
    records.sort(key=lambda item: item[0], reverse=True)
    drafts: list[DraftCase] = []
    for _, dep_name, data in records:
        draft = draft_from_run(data, deployment=dep_name)
        if draft is not None:
            drafts.append(draft)
            if len(drafts) >= limit:
                break
    return drafts


def collect_drafts(project_root: Path = Path("."), *, source: str = "all", limit: int = 10,
                   deployment: str | None = None, flow: str = "code",
                   crash_notes: list[CrashNote] | None = None) -> list[DraftCase]:
    """Collect draft eval cases from failed runs and/or crash logs, newest first."""
    if source not in VALID_SOURCES:
        raise EvalError(f"Unknown draft source {source!r}: choose from {', '.join(VALID_SOURCES)}")
    if limit <= 0:
        raise EvalError("limit must be a positive integer")
    drafts: list[DraftCase] = []
    if source in ("all", "runs"):
        drafts.extend(_load_failed_runs(project_root, deployment=deployment, limit=limit))
    if source in ("all", "crashes"):
        for crash in list_crashes(project_root, limit=limit):
            draft = draft_from_crash(crash, flow=deployment or flow)
            if draft is not None:
                drafts.append(draft)
            elif crash_notes is not None:
                crash_notes.append(_crash_note(crash))
    # Deduplicate case names and enforce the overall limit
    seen: set[str] = set()
    unique: list[DraftCase] = []
    for draft in drafts:
        name = draft.name
        suffix = 2
        while name in seen:
            name = f"{draft.name}_{suffix}"
            suffix += 1
        seen.add(name)
        if name != draft.name:
            draft = DraftCase(
                name=name, input=draft.input, source=draft.source, source_id=draft.source_id,
                flow=draft.flow, reason=draft.reason, timestamp=draft.timestamp,
            )
        unique.append(draft)
        if len(unique) >= limit:
            break
    return unique


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_draft_toml(drafts: list[DraftCase], *, flow: str | None = None,
                      max_cost: float = 1.0, max_total_cost: float | None = None,
                      crash_notes: list[CrashNote] | None = None) -> str:
    """Render draft cases as a commented eval TOML file marked `draft = true`."""
    if not drafts and not crash_notes:
        raise EvalError("No failed runs or crashes to draft.")
    target_flow = flow or (drafts[0].flow if drafts else "code") or "code"
    lines = [
        "# Draft eval generated from failed runs and/or crashes.",
        "# WARNING: drafted cases contain real user prompts (paths, names, hostnames) beyond secret scrubbing.",
        "# Review each case, add a real check (check / expect_contains / expect_regex), and remove `draft = true`.",
        "draft = true",
        f"flow = {_toml_str(target_flow)}",
    ]
    if target_flow == "code":
        lines.append('workspace = "clone"')
    lines.append(f"max_cost = {max_cost:g}")
    if max_total_cost is not None:
        lines.append(f"max_total_cost = {max_total_cost:g}")
    lines.append("")
    for draft in drafts:
        lines.append(f"# Drafted from {draft.reason}")
        lines.append("# TODO: add a real check (e.g. check = \"...\" or expect_contains = \"...\")")
        lines.append("[[case]]")
        lines.append(f"name = {_toml_str(draft.name)}")
        lines.append(f"input = {_toml_str(draft.input)}")
        lines.append('# expect_contains = "..."')
        lines.append("")
    for note in crash_notes or []:
        lines.append(f"# Crash without recoverable -p/--print prompt: {note.crash_id} ({note.timestamp})")
        if note.command:
            lines.append(f"#   command: {note.command}")
        lines.append(f"#   exception: {note.exception}")
        lines.append("")
    return "\n".join(lines)


def write_draft_eval(drafts: list[DraftCase], output_path: Path, *, flow: str | None = None,
                     max_cost: float = 1.0, max_total_cost: float | None = None,
                     crash_notes: list[CrashNote] | None = None) -> Path:
    """Write drafted eval cases to `output_path` and return the path."""
    content = render_draft_toml(
        drafts, flow=flow, max_cost=max_cost, max_total_cost=max_total_cost, crash_notes=crash_notes
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8")
    return output_path
