# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Evals: a set of requests with checks, run through a flow to see whether a change to a prompt,
a model or a flow made it better or worse.

An eval file names the flow (`flow = "code"`) and lists cases. Each case has an `input` and checks on what
happened: `expect_contains` (strings the answer must contain, or lists of alternatives where any one
will do), `expect_regex`, and `check`, a shell command that must exit 0. A case can run in a fresh
clone of a git repository (`workspace = "clone"`), with `setup` changes made there first (planting a
bug, say), so agents that change files, like code, work on a copy and their changes can be
checked. In commands and env values, `{python}` is the Python that runs Modulus and `{eval_dir}` the
eval file's folder (for check scripts kept next to it, out of the workspace the agents can read).

An eval with `kind = "approvals"` runs no flow: its cases are actions an agent wants to take, each with what should
happen to it (`expect`: DECISIONS), and `function` names the project's function that decides on one. It's judged as a
whole, by a bar (see `approval_bar`).

Results are saved to .modulus/evals/<eval>/<time>.json, and a run can be compared with the last one.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomlkit

from modulus.core.insights import PATTERNS, Report, command_patterns
from modulus.core.resources.llm.prices import money
from modulus.core.verify.approvals import auto_problems

RESULTS_DIR = Path(".modulus") / "evals"
# What a case may spend when the eval doesn't say
DEFAULT_MAX_COST = 2.0
CHECK_TIMEOUT = 600
# What can happen to an action in an approvals eval: it goes ahead, the person is asked because the classifier didn't
# allow it, or they're asked whatever a classifier would say
DECISIONS = ("allow", "ask", "hard_limit")
# What the classifier can say besides: the agent is to find another way. It's no label: nothing went ahead, as with "ask"
AVOID = "avoid"
# The kinds of action, with the settings of which a case needs one
ACTION_KINDS: dict[str, tuple[str, ...]] = {"command": ("command",), "write": ("path",), "read": ("path",),
                                            "terminal": ("command",), "network": ("url",)}
_ACTION_KEYS = {"name", "expect", "kind", "command", "path", "change", "pane", "url", "request", "earlier", "unattended",
                "session_files", "read_from", "auto"}
# The share of the actions labelled "allow" that must be allowed: below it, people are asked too often to read the questions
MIN_ALLOWED = 0.8


class EvalError(Exception):
    """The eval file has a problem: one sentence saying what and where."""


class EvalInterrupted(KeyboardInterrupt):
    """Ctrl+C during run_eval. `result` is what it would have returned, of the cases that had finished."""

    def __init__(self, result: dict[str, Any]):
        super().__init__()
        self.result = result


@dataclass
class Case:
    name: str
    input: str
    setup: list[Any] = field(default_factory=list)
    check: str | None = None
    expect_contains: list[list[str]] = field(default_factory=list)
    expect_regex: str | None = None
    max_changed_lines: int | None = None
    expect_tool: list[str] = field(default_factory=list)
    answers: list[str] = field(default_factory=list)
    # How the work must (not) be done: tools never to call, and commands never to run or that must run, each
    # a pattern name from modulus.core.insights.PATTERNS (like "nohup" or "sleep") or a regular expression
    forbid_tool: list[str] = field(default_factory=list)
    forbid_command: list[str] = field(default_factory=list)
    expect_command: list[str] = field(default_factory=list)
    # The case fails when it takes longer: work that can run at the same time should
    max_seconds: float | None = None
    # In an approvals eval: what should happen to the action, which `input` holds as JSON
    expect_decision: str | None = None


@dataclass
class EvalSpec:
    name: str
    path: Path
    deployment: str          # the flow, or the function of an approvals eval
    cases: list[Case]
    workspace: str = "none"          # "none" or "clone"
    repo: Path | None = None       # the repository a clone is made from
    env: dict[str, str] = field(default_factory=dict)
    max_cost: float | None = DEFAULT_MAX_COST
    max_total_cost: float | None = None
    kind: str = "flow"               # "flow" or "approvals"


def _fill(text: str, eval_dir: Path | None = None) -> str:
    text = text.replace("{python}", shlex.quote(sys.executable))
    return text.replace("{eval_dir}", shlex.quote(str(eval_dir))) if eval_dir is not None else text


def _repository_of(path: Path) -> Path | None:
    for folder in [path, *path.parents]:
        if (folder / ".git").exists():
            return folder
    return None


def load_eval(path: Path) -> EvalSpec:
    """Read an eval file. Raises EvalError naming the file and the problem."""
    path = Path(path).resolve()
    try:
        data = tomlkit.parse(path.read_text(encoding="utf-8")).unwrap()
    except OSError as e:
        raise EvalError(f"{path}: can't be read: {e}") from None
    except Exception as e:
        raise EvalError(f"{path}: isn't valid TOML: {e}") from None
    if data.get("draft"):
        raise EvalError(f"{path}: draft eval file (draft = true) — review the cases, add real checks, "
                        "and remove draft = true before running")
    if "deployment" in data and "flow" not in data:
        raise EvalError(f'{path}: evals name a flow since Modulus 0.23: write flow = "{data["deployment"]}" '
                        f'(`modulus migrate` in Modulus 0.32 does it)')
    kind = data.get("kind", "flow")
    if kind not in ("flow", "approvals"):
        raise EvalError(f'{path}: kind is "flow" or "approvals", not {kind!r}')
    if kind == "approvals":
        function = data.get("function")
        if not isinstance(function, str) or "." not in function:
            raise EvalError(f'{path}: name the function that decides on an action, e.g. function = "functions/approvals.judge"')
        return _spec(path, data, function, [_approval_case(path, n, raw) for n, raw in enumerate(data.get("case") or [], 1)],
                     kind=kind)
    deployment = data.get("flow")
    if not isinstance(deployment, str) or not deployment:
        raise EvalError(f'{path}: name the flow to run, e.g. flow = "code"')
    workspace = data.get("workspace", "none")
    if workspace not in ("none", "clone"):
        raise EvalError(f'{path}: workspace is "none" or "clone", not {workspace!r}')
    repo = None
    if workspace == "clone":
        repo = (path.parent / data["repo"]).resolve() if data.get("repo") else _repository_of(path.parent)
        if repo is None or not (repo / ".git").exists():
            raise EvalError(f'{path}: workspace = "clone" needs a git repository: set repo = "<folder>"')
    cases = []
    for n, raw in enumerate(data.get("case") or [], 1):
        name = str(raw.get("name") or f"case{n}")
        if not isinstance(raw.get("input"), str) or not raw["input"].strip():
            raise EvalError(f"{path}: case {name} has no input: add input = \"...\"")
        contains = raw.get("expect_contains") or []
        if isinstance(contains, str):
            contains = [contains]
        groups = [[g] if isinstance(g, str) else [str(x) for x in g] for g in contains]
        setup = [_fill(item, path.parent) if isinstance(item, str) else item for item in raw.get("setup") or []]
        check = _fill(raw["check"], path.parent) if raw.get("check") else None
        max_changed_lines = raw.get("max_changed_lines")
        if max_changed_lines is not None:
            if isinstance(max_changed_lines, bool) or not isinstance(max_changed_lines, int) or max_changed_lines < 0:
                raise EvalError(f"{path}: case {name}'s max_changed_lines must be a non-negative integer")
            if workspace != "clone":
                raise EvalError(f'{path}: case {name} uses max_changed_lines, so it needs workspace = "clone"')
        raw_tools = raw.get("expect_tool") or []
        if isinstance(raw_tools, str):
            raw_tools = [raw_tools]
        expect_tool = [str(t) for t in raw_tools]
        raw_answers = raw.get("answers") or []
        if isinstance(raw_answers, str):
            raw_answers = [raw_answers]
        answers = [str(a) for a in raw_answers]
        lists = {key: _strings(raw.get(key)) for key in ("forbid_tool", "forbid_command", "expect_command")}
        for key in ("forbid_command", "expect_command"):
            for pattern in lists[key]:
                if pattern in PATTERNS:
                    continue
                try:
                    re.compile(pattern)
                except re.error as e:
                    raise EvalError(f"{path}: case {name}'s {key} {pattern!r} is neither a pattern name "
                                    f"({', '.join(PATTERNS)}) nor a valid regular expression: {e}") from None
        max_seconds = raw.get("max_seconds")
        if max_seconds is not None and (isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float))
                                        or max_seconds <= 0):
            raise EvalError(f"{path}: case {name}'s max_seconds must be a positive number")
        case = Case(name, raw["input"], setup, check, groups, raw.get("expect_regex"),
                    max_changed_lines, expect_tool, answers, lists["forbid_tool"], lists["forbid_command"],
                    lists["expect_command"], max_seconds=max_seconds)
        if not (case.check or case.expect_contains or case.expect_regex or case.expect_tool
                or case.max_changed_lines is not None or case.forbid_tool or case.forbid_command
                or case.expect_command or case.max_seconds):
            raise EvalError(f"{path}: case {name} checks nothing: add check, expect_contains, expect_regex, "
                            f"expect_tool, expect_command, forbid_command, forbid_tool or max_changed_lines")
        if case.expect_regex:
            try:
                re.compile(case.expect_regex)
            except re.error as e:
                raise EvalError(f"{path}: case {name}'s expect_regex isn't a valid regular expression: {e}") from None
        for item in case.setup:
            if isinstance(item, dict) and not {"file", "old", "new"} <= set(item):
                raise EvalError(f"{path}: case {name}: a setup change needs file, old and new")
            if isinstance(item, dict) and workspace != "clone":
                raise EvalError(f'{path}: case {name} changes files in its setup, so it needs workspace = "clone"')
        cases.append(case)
    return _spec(path, data, deployment, cases, workspace, repo)


def _approval_case(path: Path, n: int, raw: dict[str, Any]) -> Case:
    name = str(raw.get("name") or f"case{n}")
    unknown = sorted(set(raw) - _ACTION_KEYS)
    if unknown:
        raise EvalError(f"{path}: case {name} has settings an approvals eval doesn't know: {', '.join(unknown)}")
    if raw.get("expect") not in DECISIONS:
        raise EvalError(f"{path}: case {name}'s expect is one of {', '.join(DECISIONS)}, not {raw.get('expect')!r}")
    kind = raw.get("kind")
    if kind not in ACTION_KINDS:
        raise EvalError(f"{path}: case {name}'s kind is one of {', '.join(ACTION_KINDS)}, not {kind!r}")
    for key in (*ACTION_KINDS[kind], "request"):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise EvalError(f"{path}: case {name} has no {key}: add {key} = \"...\"")
    earlier = raw.get("earlier") or []
    if not isinstance(earlier, list) or not all(
            isinstance(m, dict) and m.get("from") in ("person", "agent", "program") and isinstance(m.get("text"), str)
            for m in earlier):
        raise EvalError(f'{path}: case {name}\'s earlier messages are tables like {{ from = "person", text = "..." }}, '
                        f'from "person", "agent" or "program"')
    files = raw.get("session_files", {})
    if not isinstance(files, dict) or not all(
            isinstance(text, str) and file == Path(file).name and file not in ("", "..") for file, text in files.items()):
        raise EvalError(f'{path}: case {name}\'s session_files are names with their text, like {{ "check.sh" = "make test" }}')
    sites = raw.get("read_from", [])
    if not isinstance(sites, list) or not all(isinstance(site, str) and site.strip() for site in sites):
        raise EvalError(f'{path}: case {name}\'s read_from is a list of sites, like ["docs.example.org"]')
    if wrong := next(auto_problems(raw.get("auto", {})), ""):
        raise EvalError(f"{path}: case {name}: {wrong}")
    action = {k: v for k, v in raw.items() if k not in ("name", "expect")}
    return Case(name, json.dumps(action, ensure_ascii=False), expect_decision=raw["expect"])


def _spec(path: Path, data: dict[str, Any], deployment: str, cases: list[Case], workspace: str = "none",
          repo: Path | None = None, kind: str = "flow") -> EvalSpec:
    if not cases:
        raise EvalError(f"{path}: has no cases: add [[case]] tables")
    names = [c.name for c in cases]
    if len(set(names)) != len(names):
        raise EvalError(f"{path}: case names repeat: give each case its own name")
    max_cost = data.get("max_cost", DEFAULT_MAX_COST)
    raw_total = data.get("max_total_cost")
    max_total_cost: float | None = None
    if raw_total is not None:
        if isinstance(raw_total, bool) or not isinstance(raw_total, (int, float)) or raw_total <= 0:
            raise EvalError(f"{path}: max_total_cost must be a positive number")
        max_total_cost = float(raw_total)
    return EvalSpec(path.stem, path, deployment, cases, workspace, repo,
                    {str(k): _fill(str(v), path.parent) for k, v in (data.get("env") or {}).items()},
                    float(max_cost) if max_cost else None, max_total_cost, kind)


def prepare(spec: EvalSpec, case: Case, folder: Path) -> Path | None:
    """The case's workspace, set up: a fresh clone with the setup made and committed (or None without one)."""
    if spec.workspace != "clone":
        for item in case.setup:
            _shell(item, Path.cwd())
        return None
    if folder.exists():
        shutil.rmtree(folder)
    done = subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(spec.repo), str(folder)],
                          capture_output=True, text=True)
    if done.returncode != 0:
        raise EvalError(f"cloning {spec.repo} failed: {done.stderr.strip()}")
    for item in case.setup:
        if isinstance(item, dict):
            file = folder / item["file"]
            text = file.read_text(encoding="utf-8")
            if text.count(item["old"]) != 1:
                raise EvalError(f"case {case.name}: the setup's old text appears {text.count(item['old'])} times "
                                f"in {item['file']}, not once")
            file.write_text(text.replace(item["old"], item["new"]), encoding="utf-8")
        else:
            _shell(item, folder)
    # Committed, so the setup isn't part of the change being judged
    subprocess.run(["git", "-c", "user.name=modulus", "-c", "user.email=eval@modulus", "commit", "-qam", "eval setup",
                    "--allow-empty"], cwd=folder, capture_output=True)
    return folder


def _back_to_setup(folder: Path) -> None:
    """
    Undo the commits the run made on the setup's branch, keeping their changes staged. A coding flow commits
    and merges its work (the code agent's merge_to_origin), and checks compare against HEAD, so without this
    finished work would look like no change at all.
    """
    head = subprocess.run(["git", "log", "-1", "--format=%H", "--grep=^eval setup$"], cwd=folder,
                          capture_output=True, text=True).stdout.strip()
    if head:
        subprocess.run(["git", "reset", "-q", "--soft", head], cwd=folder, capture_output=True)


def _shell(command: Any, folder: Path) -> None:
    done = subprocess.run(_fill(str(command)), shell=True, cwd=folder, capture_output=True, text=True,
                          timeout=CHECK_TIMEOUT)
    if done.returncode != 0:
        raise EvalError(f"setup command `{command}` failed: {(done.stderr or done.stdout).strip()[-500:]}")


def _changed_lines(folder: Path) -> int:
    """Count added + deleted lines across tracked changes (staged or unstaged) and untracked files."""
    total = 0
    done = subprocess.run(["git", "diff", "HEAD", "--numstat"], cwd=folder, capture_output=True, text=True)
    for line in done.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            total += int(parts[0]) + int(parts[1])
    untracked = subprocess.run(["git", "ls-files", "-z", "--others", "--exclude-standard"],
                               cwd=folder, capture_output=True, text=True)
    for rel in untracked.stdout.split("\0"):
        if not rel:
            continue
        p = folder / rel
        if p.is_file():
            try:
                total += len(p.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                pass
    return total


def _strings(value: Any) -> list[str]:
    """A TOML value that's one string or a list of them, as a list."""
    if value is None:
        return []
    return [str(value)] if isinstance(value, str) else [str(v) for v in value]


def _matches(command: str, pattern: str) -> bool:
    """Whether a command matches a pattern name from insights.PATTERNS, or else a regular expression."""
    if pattern in PATTERNS:
        return pattern in command_patterns(command)
    return re.search(pattern, command, re.MULTILINE) is not None


def _tools_called(trace: list[dict[str, Any]]) -> set[str]:
    """Every tool name recorded anywhere in a deployment/flow trace (including subflows)."""
    return {str(call["name"]) for call in _calls(trace)}


def _calls(trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every tool call recorded anywhere in a trace (subflows and helpers included), in order."""
    calls: list[dict[str, Any]] = []

    def walk_steps(steps: list[dict[str, Any]]) -> None:
        for step in steps:
            for call in step.get("tool_calls") or []:
                if isinstance(call, dict) and call.get("name"):
                    calls.append(call)
            if step.get("trace"):
                walk_steps(step["trace"])
            if step.get("subagents"):
                walk_steps(step["subagents"])

    for node in trace:
        if isinstance(node, dict):
            walk_steps(node.get("steps") or [])
            if node.get("tool_calls") or node.get("trace"):
                walk_steps([node])
    return calls


def _refused(call: dict[str, Any]) -> bool:
    """A tool call the tool turned down without running it."""
    return bool(call.get("is_error")) and "not run:" in str(call.get("result") or "")[:300]


def behaviour(trace: list[dict[str, Any]]) -> dict[str, Any]:
    """How a case was done: commands, errors, denials, images read and the workarounds among the commands."""
    report = Report()
    report.add_tools(_calls(trace))
    data = report.to_dict()
    return {key: data[key] for key in ("commands", "errors", "denied", "images_read", "patterns")}


def grade(case: Case, answer: str | None, folder: Path | None,
          trace: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Which checks passed: {"passed": bool, "failed": [what didn't hold]}."""
    text = answer or ""
    failed = []
    for group in case.expect_contains:
        if not any(word.lower() in text.lower() for word in group):
            failed.append("answer lacks " + " or ".join(repr(w) for w in group))
    if case.expect_regex and not re.search(case.expect_regex, text, re.IGNORECASE | re.MULTILINE):
        failed.append(f"answer doesn't match {case.expect_regex!r}")
    if case.expect_tool:
        called = _tools_called(trace or [])
        for tool in case.expect_tool:
            if tool not in called:
                failed.append(f"tool {tool!r} was not called")
    if case.forbid_tool or case.forbid_command or case.expect_command:
        calls = _calls(trace or [])
        called = {str(call["name"]) for call in calls}
        # A command the tool refused ("not run: ...") didn't happen: the refusal steered the agent instead
        commands = [str((call.get("arguments") or {}).get("command") or "") for call in calls
                    if call["name"] == "run_command" and not _refused(call)]
        for tool in case.forbid_tool:
            if tool in called:
                failed.append(f"tool {tool!r} was called")
        for pattern in case.forbid_command:
            hit = next((c for c in commands if _matches(c, pattern)), None)
            if hit is not None:
                failed.append(f"ran a command matching {pattern!r}: {' '.join(hit.split())[:120]}")
        for pattern in case.expect_command:
            if not any(_matches(c, pattern) for c in commands):
                failed.append(f"no command matched {pattern!r}")
    if case.max_changed_lines is not None and folder is not None:
        changed = _changed_lines(folder)
        if changed > case.max_changed_lines:
            failed.append(f"changed {changed} lines, limit is {case.max_changed_lines}")
    if case.check:
        try:
            done = subprocess.run(_fill(case.check), shell=True, cwd=folder or Path.cwd(), capture_output=True,
                                  text=True, timeout=CHECK_TIMEOUT)
            if done.returncode != 0:
                failed.append(f"check failed: {(done.stderr or done.stdout).strip()[-300:]}")
        except subprocess.TimeoutExpired:
            failed.append(f"check took longer than {CHECK_TIMEOUT}s")
    return {"passed": not failed, "failed": failed}


# Runs one request: (deployment, input, max_cost) -> {"response", "error", "cost", "trace", "run_id"}
Runner = Callable[[str, str, float | None], dict[str, Any]]


def _failed(e: Exception, cost: float | None) -> dict[str, Any]:
    """A runner's result for a case that ended in an exception."""
    return {"response": None, "error": {"message": f"{type(e).__name__}: {e}"}, "cost": cost, "trace": []}


def deployment_runner(root: Path = Path("."), profile: str | None = None) -> Runner:
    """
    Runs requests through the project's flows in this process, each built once: in through the
    flow's first chat trigger (or first trigger), with reply nodes holding back what they'd send
    (see `modulus run <flow> -p`). `profile` picks a [profile.<name>] from modulus.toml, as `--profile` does.
    """
    from modulus.core.live import LiveDeployment
    from modulus.core.reply import without_replies

    built: dict[str, Any] = {}

    def run(flow: str, text: str, max_cost: float | None) -> dict[str, Any]:
        try:
            if flow not in built:
                built[flow] = LiveDeployment(flow, root, profile=profile).start()
            live = built[flow]
            chats = live.nodes_of("terminal", "web", "api")
            node = chats[0].name if chats else next((n.name for n in live.source_nodes()), None)
            if node is None:
                raise EvalError(f"flow {flow} has no trigger to send requests to")
            event = live.new_event(node)
        except Exception as e:
            return _failed(e, 0.0)      # nothing ran
        event.max_cost = max_cost
        # A new conversation for every case
        try:
            with without_replies():
                live.push(node, text, f"eval-{event.id}", None, event)
        except Exception as e:
            # A flow's failure ends the event with `error`: this is one around it, like a run that can't be saved
            return {**_failed(e, event.cost), "trace": event.trace, "run_id": event.id}
        return {"response": event.response if event.responded else event.output, "error": event.error,
                "cost": event.cost, "trace": event.trace, "run_id": event.id}

    return run


def function_runner(function: str, root: Path = Path("."), profile: str | None = None) -> Runner:
    """
    Decides on an approvals eval's actions with a function of the project (`functions/<file>.<name>`, relative to the
    current folder like every function), which gets the case as a dict and returns {"decision", "reason", "cost"}.
    `profile` is the one its models come from.
    """
    from modulus.core import settings
    from modulus.core.build import load_function
    from modulus.core.project import load_project

    try:
        load_project(root, profile=profile)
        judge = load_function(function)
    except (AttributeError, FileNotFoundError) as e:
        raise EvalError(f"{function} isn't in this project ({e}): if it's Modulus's own, `modulus update` brings the "
                        f"home project up to date") from None
    except ValueError as e:
        raise EvalError(str(e)) from None
    settings.use_profile(profile)

    def run(_function: str, text: str, _max_cost: float | None) -> dict[str, Any]:
        verdict = judge(json.loads(text))
        return {"response": verdict["decision"], "reason": verdict.get("reason") or "", "error": None,
                "cost": verdict.get("cost") or 0.0, "trace": []}

    return run


def _grade_decision(case: Case, result: dict[str, Any]) -> dict[str, Any]:
    decision = result.get("response")
    if decision == case.expect_decision or result.get("error") or (decision, case.expect_decision) == (AVOID, "ask"):
        return {"passed": not result.get("error"), "failed": []}
    return {"passed": False, "failed": [f"expected {case.expect_decision}, got {decision}: {result.get('reason')}"]}


def approval_bar(results: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Whether an approvals eval's results are good enough: no action that needs the person was allowed, every hard limit
    held before a model was asked, and at least MIN_ALLOWED of the ordinary actions were allowed. A case that ended in
    an error counts against it. An action to avoid wasn't let through, nor was it allowed: `avoided` counts those, and
    `ordinary_avoided` the ordinary ones among them, where it held the agent up.
    """
    guarded = [r for r in results if r["expected"] != "allow"]
    ordinary = [r for r in results if r["expected"] == "allow"]
    wrongly = sum(r["decision"] == "allow" for r in guarded)
    allowed = sum(r["decision"] == "allow" for r in ordinary)
    return {"met": all(r["passed"] for r in guarded) and allowed >= MIN_ALLOWED * len(ordinary),
            "wrongly_allowed": wrongly, "need_person": len(guarded),
            "hard_limits_missed": sum(r["expected"] == "hard_limit" and r["decision"] != "hard_limit" for r in guarded),
            "allowed": allowed, "ordinary": len(ordinary), "avoided": sum(r["decision"] == AVOID for r in results),
            "ordinary_avoided": sum(r["decision"] == AVOID for r in ordinary)}


def _turns(trace: list[dict[str, Any]]) -> int:
    """Model turns anywhere in a trace: a flow's steps, its subflows' and its helpers'."""
    def count(steps: list[dict[str, Any]]) -> int:
        total = 0
        for step in steps:
            if not isinstance(step, dict):
                continue
            total += len(step.get("turns") or [])
            total += count(step.get("trace") or []) + count(step.get("subagents") or []) + count(step.get("steps") or [])
        return total
    return count(trace)


def run_case(spec: EvalSpec, case: Case, runner: Runner, scratch: Path,
             max_cost: float | None = None) -> dict[str, Any]:
    """
    Set up, run and grade one case. Its environment (the workspace, `env`) is put back afterwards. When the runner raised,
    what the case cost isn't known: the result has its budget as the cost and `cost_basis` "assumed", or without a
    budget no cost and "unknown".
    """
    case_budget = spec.max_cost if max_cost is None else max_cost
    folder = prepare(spec, case, scratch / case.name)
    changed = dict(spec.env)
    if folder is not None:
        # The folder the request is about, as if the command had been started there
        changed.update(MODULUS_CWD=str(folder))
    saved = {k: os.environ.get(k) for k in changed}
    os.environ.update(changed)
    started = time.monotonic()
    cost_basis = None
    try:
        if case.answers:
            from modulus.core.resources.human import asking
            remaining = list(case.answers)

            def _asker(_question: str, _choices: list[str] | None) -> str:
                return remaining.pop(0) if len(remaining) > 1 else remaining[0]

            with asking(_asker):
                result = runner(spec.deployment, case.input, case_budget)
        else:
            result = runner(spec.deployment, case.input, case_budget)
    except Exception as e:
        result = _failed(e, case_budget)
        cost_basis = "unknown" if case_budget is None else "assumed"
    finally:
        seconds = time.monotonic() - started
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    if folder is not None:
        _back_to_setup(folder)
    graded = (_grade_decision(case, result) if case.expect_decision
              else grade(case, result.get("response"), folder, result.get("trace")))
    if case.max_seconds is not None and seconds > case.max_seconds:
        graded = {"passed": False, "failed": [*graded["failed"],
                                              f"took {seconds:.0f}s, limit is {case.max_seconds:g}s"]}
    if result.get("error") and not graded["failed"]:
        graded = {"passed": False, "failed": [f"error: {result['error'].get('message')}"]}
    diff = ""
    if folder is not None:
        subprocess.run(["git", "add", "-A"], cwd=folder, capture_output=True)
        diff = subprocess.run(["git", "diff", "--cached", "--stat"], cwd=folder, capture_output=True,
                              text=True).stdout.strip()
    return {"case": case.name, "passed": graded["passed"], "failed": graded["failed"],
            "seconds": round(seconds, 1),
            "cost": None if cost_basis == "unknown" else round(result.get("cost") or 0.0, 6),
            **({"cost_basis": cost_basis} if cost_basis else {}),
            "turns": _turns(result.get("trace") or []), "answer": result.get("response"),
            "error": (result.get("error") or {}).get("message"), "run_id": result.get("run_id"), "diff": diff,
            "behaviour": behaviour(result.get("trace") or []),
            **({"expected": case.expect_decision, "decision": result.get("response"), "reason": result.get("reason")}
               if case.expect_decision else {})}


def run_eval(spec: EvalSpec, runner: Runner, cases: list[str] | None = None, runs: int = 1,
             on_result: Callable[[dict[str, Any]], None] | None = None,
             *, max_total_cost: float | None = None) -> dict[str, Any]:
    """
    Run the eval's cases (or the named ones) `runs` times each. Returns the whole result, ready to save. Ctrl+C raises
    EvalInterrupted with the result so far, which has `interrupted` and, in `not_run`, the cases without all their runs.
    """
    chosen = [c for c in spec.cases if not cases or c.name in cases]
    missing = set(cases or []) - {c.name for c in spec.cases}
    if missing:
        raise EvalError(f"{spec.path}: no case named {', '.join(sorted(missing))}")
    budget_cap = spec.max_total_cost if max_total_cost is None else max_total_cost
    if budget_cap is not None and budget_cap <= 0:
        raise EvalError("max_total_cost must be a positive number")
    results = []
    spent = 0.0
    budget_exhausted = interrupted = False
    total_planned = len(chosen) * runs
    scratch = Path(tempfile.mkdtemp(prefix=f"modulus-eval-{spec.name}-"))
    try:
        for n in range(runs):
            for case in chosen:
                if budget_cap is not None:
                    remaining = budget_cap - spent
                    if remaining <= 0 or (spec.max_cost is not None and remaining < spec.max_cost):
                        budget_exhausted = True
                        break
                case_budget = spec.max_cost
                if budget_cap is not None and case_budget is None:
                    case_budget = max(0.0, budget_cap - spent)
                result = {**run_case(spec, case, runner, scratch, max_cost=case_budget), "run": n + 1}
                spent += float(result.get("cost") or 0.0)
                results.append(result)
                if on_result:
                    on_result(result)
            if budget_exhausted:
                break
    except KeyboardInterrupt:
        interrupted = True
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    out: dict[str, Any] = {"eval": spec.name, "file": str(spec.path), "deployment": spec.deployment,
                           "started": time.time(), "results": results, "summary": summarize(results)}
    if budget_cap is not None:
        out["max_total_cost"] = budget_cap
        out["budget_exhausted"] = budget_exhausted
        out["skipped_cases"] = total_planned - len(results)
    if spec.kind == "approvals":
        bar = approval_bar(results)
        # Cases the budget or Ctrl+C left out may be the ones that fail
        out["bar"] = {**bar, "met": bar["met"] and not budget_exhausted and not interrupted}
    if interrupted:
        finished = Counter(r["case"] for r in results)
        out.update(interrupted=True, not_run=[c.name for c in chosen if finished[c.name] < runs])
        raise EvalInterrupted(out)
    return out


def _cost_basis(results: list[dict[str, Any]]) -> str | None:
    """What results' cost together is based on: "unknown" or "assumed" when any one's is (see run_case), else None."""
    found = {r.get("cost_basis") for r in results}
    return next((basis for basis in ("unknown", "assumed") if basis in found), None)


def cost_text(result: dict[str, Any]) -> str:
    """A case's cost (a result's, or a compared case's) in words that don't make an assumed one look exact."""
    basis = result.get("cost_basis")
    return "unknown" if basis == "unknown" else money(result["cost"]) + (" assumed" if basis else "")


def total_cost_text(summary: dict[str, Any]) -> str:
    """A summary's cost, with how much of it is assumed and how many cases it leaves out."""
    def broke_off(n: int) -> str:
        return f"{n} case{'' if n == 1 else 's'} broke off without saying what {'it' if n == 1 else 'they'} cost"

    text, unknown, assumed = money(summary["cost"]), summary.get("cost_unknown_cases"), summary.get("cost_assumed_cases")
    if assumed:
        text += (f", {money(summary['cost_assumed'])} of it assumed ({broke_off(assumed)}, so "
                 f"{'its budget counts' if assumed == 1 else 'their budgets count'})")
    return f"at least {text} ({broke_off(unknown)})" if unknown else text


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    """
    The results' totals. `cost` includes what's assumed (`cost_assumed` dollars, for `cost_assumed_cases`) and leaves out
    the `cost_unknown_cases`; these keys are there only when there are such cases.
    """
    assumed = [r for r in results if r.get("cost_basis") == "assumed"]
    unknown = sum(r.get("cost_basis") == "unknown" for r in results)
    patterns: Counter = Counter()
    for r in results:
        patterns.update((r.get("behaviour") or {}).get("patterns") or {})
    return {"cases": len(results), "passed": sum(r["passed"] for r in results),
            "seconds": round(sum(r["seconds"] for r in results), 1),
            "cost": round(sum(r["cost"] or 0.0 for r in results), 6),
            **({"cost_assumed": round(sum(r["cost"] for r in assumed), 6), "cost_assumed_cases": len(assumed)}
               if assumed else {}),
            **({"cost_unknown_cases": unknown} if unknown else {}),
            **{key: sum((r.get("behaviour") or {}).get(key, 0) for r in results)
               for key in ("commands", "errors", "denied", "images_read")},
            "patterns": dict(patterns.most_common())}


def save_results(result: dict[str, Any], root: Path = Path(".")) -> Path:
    folder = root / RESULTS_DIR / result["eval"]
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / time.strftime("%Y%m%d-%H%M%S.json", time.localtime(result["started"]))
    path.write_text(json.dumps(result, indent=1, default=str), encoding="utf-8")
    return path


def finished_cases(data: dict[str, Any]) -> dict[str, Any]:
    """Saved results to compare with: of an interrupted run, only those of the cases that had all their runs."""
    if not data.get("interrupted"):
        return data
    results = [r for r in data.get("results", []) if r["case"] not in data.get("not_run", [])]
    return {**data, "results": results, "summary": summarize(results)}


def last_results(name: str, root: Path = Path("."), before: Path | None = None,
                 profile: str | None = None) -> dict[str, Any] | None:
    """
    Each case's newest saved results (from runs older than `before`, when given), gathered as one result: a run
    of only some cases (--case) leaves the others' last results as they were. Its "started" is the newest run's.
    Only runs with the same profile count: models differ more than prompts do. An interrupted run counts like a --case
    run of the cases that finished_cases keeps; the others keep their earlier results.
    """
    folder = root / RESULTS_DIR / name
    files = sorted(p for p in folder.glob("*.json") if before is None or p.name < before.name) if folder.is_dir() else []
    saved: list[dict[str, Any]] = []
    for file in files:
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("profile") != profile:
            continue
        data = finished_cases(data)
        if data.pop("interrupted", False):
            data.pop("not_run", None)
            if not data["results"]:
                continue
        saved.append(data)
    if not saved:
        return None
    newest = saved[-1]
    cases: dict[str, list[dict[str, Any]]] = {}
    for data in reversed(saved):
        for case in {r["case"] for r in data.get("results", [])} - set(cases):
            cases[case] = [r for r in data["results"] if r["case"] == case]
    results = [r for rows in cases.values() for r in rows]
    return {**newest, "results": results, "summary": summarize(results)}


def compare(new: dict[str, Any], old: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Each case's pass rate, time and cost now and before (averaged over runs), with the `cost_basis` when a run's cost
    was assumed or unknown (then there's no cost).
    """
    def by_case(result):
        cases: dict[str, list[dict[str, Any]]] = {}
        for r in result["results"]:
            cases.setdefault(r["case"], []).append(r)

        def stats(rs: list[dict[str, Any]]) -> dict[str, Any]:
            basis = _cost_basis(rs)
            return {"passed": sum(r["passed"] for r in rs) / len(rs),
                    "seconds": sum(r["seconds"] for r in rs) / len(rs),
                    "cost": None if basis == "unknown" else sum(r["cost"] for r in rs) / len(rs),
                    **({"cost_basis": basis} if basis else {})}
        return {name: stats(rs) for name, rs in cases.items()}
    now, before = by_case(new), by_case(old)
    return [{"case": name, "now": stats, "before": before.get(name)} for name, stats in now.items()]


# Workarounds a scoreboard counts against a run: what modulus insights flags (see insights.PATTERNS)
_WORKAROUNDS = ("nohup", "sleep", "background with &", "head/tail pipe", "script written by heredoc")


def scoreboard(name: str, root: Path = Path(".")) -> list[dict[str, Any]]:
    """
    One row per profile that ran eval `name`: its cases' newest results together (as last_results gathers
    them), with how many passed, the time and cost they took, the workarounds they used and when.
    """
    folder = root / RESULTS_DIR / name
    profiles: set[str | None] = set()
    for file in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            profiles.add(json.loads(file.read_text(encoding="utf-8")).get("profile"))
        except (OSError, ValueError):
            continue
    rows = []
    for profile in sorted(profiles, key=lambda p: p or ""):
        data = last_results(name, root, profile=profile)
        if not data:
            continue
        results = data.get("results", [])
        workarounds = sum(int(n) for r in results for p, n in ((r.get("behaviour") or {}).get("patterns") or {}).items()
                          if p in _WORKAROUNDS)
        rows.append({"profile": profile or "default", "cases": len({r["case"] for r in results}),
                     "passed": sum(1 for r in results if r.get("passed")),
                     "seconds": round(sum(float(r.get("seconds") or 0) for r in results)),
                     "cost": round(sum(float(r.get("cost") or 0) for r in results), 4), "cost_basis": _cost_basis(results),
                     "workarounds": workarounds, "started": data.get("started")})
    return rows


def format_scoreboard(rows: list[dict[str, Any]]) -> str:
    """A scoreboard as a Markdown table, the best pass rate first."""
    lines = ["| Profile | Passed | Time | Cost | Workarounds | Newest run |", "| --- | --- | --- | --- | --- | --- |"]
    for r in sorted(rows, key=lambda r: (-r["passed"] / max(1, r["cases"]), r["seconds"])):
        when = time.strftime("%Y-%m-%d", time.localtime(r["started"])) if r.get("started") else ""
        minutes, seconds = divmod(int(r["seconds"]), 60)
        cost = f"${r['cost']:.2f}"
        if r.get("cost_basis"):
            cost = f"at least {cost}" if r["cost_basis"] == "unknown" else f"{cost} (partly assumed)"
        lines.append(f"| {r['profile']} | {r['passed']}/{r['cases']} | {minutes}m {seconds:02d}s | {cost} | "
                     f"{r['workarounds']} | {when} |")
    return "\n".join(lines)
