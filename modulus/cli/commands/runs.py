# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus runs`, `modulus resume` and `modulus replay`: the runs a deployment kept (see modulus.core.runs),
to look at what happened, carry on one that stopped, or run one again after a change.
"""
import getpass
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from colorama import Fore, Style

from modulus.cli.output import print_error
from modulus.cli.pick import choose_flow, runnable_flows
from modulus.core.crash import scrub_value
from modulus.core.project import load_project
from modulus.core.resources.llm.prices import money
from modulus.core.runs import RESUMABLE, RunRecord, RunStore
from modulus.core.text import start_of, whole_number

if TYPE_CHECKING:
    from modulus.core.serving.live import LiveDeployment

STATUS_COLORS = {"done": Fore.GREEN, "failed": Fore.RED, "paused": Fore.YELLOW, "interrupted": Fore.YELLOW,
                 "running": Fore.CYAN, "waiting": Fore.MAGENTA}


def _store(project, name: str) -> RunStore:
    flow = project.flows.get(name)
    return RunStore(Path("."), name, flow.params.get("keep_runs") if flow is not None else None)


def _served(project) -> list[str]:
    """What has runs: the flows with triggers, and anything else runs were recorded under (.modulus/runs/<name>)."""
    folder = Path(".modulus") / "runs"
    recorded = {p.name for p in folder.iterdir() if p.is_dir()} if folder.is_dir() else set()
    return sorted(set(runnable_flows(project)) | recorded)


def _elapsed(record: RunRecord) -> float | None:
    end = record.data.get("finished") or record.data.get("updated")
    return end - record.data["started"] if end and record.data.get("started") else None


def _listed(store: RunStore, all_: bool, failed: bool) -> list[RunRecord]:
    """The runs `modulus runs` lists: unfinished ones, failed ones, or all of them (numbered in this order)."""
    records = store.list()
    if failed:
        return [r for r in records if r.status == "failed"]
    return records if all_ else [r for r in records if r.status in RESUMABLE or r.status == "waiting"]


def _find(project, wanted: str, deployment: str | None = None) -> tuple[str, RunRecord] | None:
    """A run by id or the start of one: in the deployment named (where a number counts down its runs), or in any."""
    if deployment:
        record = _store(project, deployment).lookup(wanted)
        return (deployment, record) if record is not None else None
    for name in _served(project):
        record = next((r for r in _store(project, name).list() if r.id.startswith(wanted)), None)
        if record is not None:
            return name, record
    return None


def delete_runs(project, deployment: str | None, run_id: str | None, all_: bool, failed: bool) -> bool:
    """
    `modulus runs --delete`: remove one run (`<id>` or `<flow> <id|number>`), or with a flow and no
    run, every run its list would show (unfinished; --all every kept one; --failed the failed ones).
    """
    if deployment and deployment not in _served(project) and run_id is None:
        found = _find(project, deployment)
        doomed = [found[1]] if found else []
    elif deployment and run_id is not None:
        store = _store(project, deployment)
        record = store.lookup(run_id, _listed(store, all_, failed))
        doomed = [record] if record is not None else []
    elif deployment:
        doomed = _listed(_store(project, deployment), all_, failed)
    else:
        print_error("Say which runs to delete: a run's id, or a flow (`modulus runs <flow> --delete`)")
        return False
    # status reads "running" only while the owning process is alive: deleting that file would be undone
    # by its next checkpoint.
    live = [r for r in doomed if r.status == "running"]
    doomed = [r for r in doomed if r.status != "running"]
    if live:
        print(f"Kept {len(live)} run{'s' if len(live) != 1 else ''} that {'are' if len(live) != 1 else 'is'} still running")
    if not doomed:
        if not live:
            print_error("No matching runs to delete: `modulus runs --all` lists them")
        return False
    for record in doomed:
        record.remove()
    print(f"Deleted {len(doomed)} run{'s' if len(doomed) != 1 else ''}")
    return True


_WORKTREE_PATH_RE = re.compile(
    r"(?:/private)?(?:/var/folders/[^\s\"'`:,)}\]\\]+|/tmp)/modulus-flow-[A-Za-z0-9_.-]+"
)
_VAR_FOLDERS_RE = re.compile(r"(?:/private)?/var/folders/[^\s\"'`:,)}\]\\]+")
_HOME_PATH_RE = re.compile(r"(?:/Users/|/home/)[^/\s\"'`:,)}\]\\]+")
_TILDE_PREFIX_RE = re.compile(r"(?:(?<=^)|(?<=[\s\"'`:=(,]))~(?=/|$)")


def _current_usernames() -> list[str]:
    names: list[str] = []
    for candidate in (getpass.getuser(), Path.home().name):
        if candidate and candidate not in names:
            names.append(candidate)
    return names


def _scrub_paths(value: Any, replacements: list[tuple[str, str]]) -> Any:
    """Replace local filesystem paths with portable placeholders so exported runs contain no user paths."""
    if isinstance(value, str):
        out = _WORKTREE_PATH_RE.sub("<worktree>", value)
        for src, dst in replacements:
            if src:
                out = out.replace(src, dst)
        out = _VAR_FOLDERS_RE.sub("<tmp>", out)
        out = _HOME_PATH_RE.sub("<home>", out)
        out = _TILDE_PREFIX_RE.sub("<home>", out)
        for user in _current_usernames():
            out = out.replace(f"pytest-of-{user}", "pytest-of-<user>")
            out = re.sub(rf"(?<![A-Za-z0-9_]){re.escape(user)}(?![A-Za-z0-9_])", "<user>", out)
        return out
    if isinstance(value, list):
        return [_scrub_paths(item, replacements) for item in value]
    if isinstance(value, dict):
        return {k: _scrub_paths(v, replacements) for k, v in value.items()}
    return value


def _path_replacements(data: dict[str, Any]) -> list[tuple[str, str]]:
    """Build ordered (path, placeholder) pairs, most specific first."""
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(raw: str | Path | None, placeholder: str) -> None:
        if not raw:
            return
        for candidate in (str(raw), str(Path(raw).resolve()) if os.path.isabs(str(raw)) else ""):
            cleaned = candidate.rstrip("/")
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                pairs.append((cleaned, placeholder))

    # Explicit worktree/origin paths recorded in flow state.
    flows = data.get("flows")
    if isinstance(flows, dict):
        for state in flows.values():
            if isinstance(state, dict):
                add(state.get("worktree_path"), "<worktree>")
                add(state.get("origin_path"), "<repo>")

    home_resolved = str(Path.home().resolve()).rstrip("/")
    for env_repo in (os.environ.get("MODULUS_CWD"), str(Path.cwd())):
        if env_repo:
            resolved = str(Path(env_repo).resolve()).rstrip("/")
            if resolved != home_resolved:
                add(env_repo, "<repo>")

    add(Path.home(), "<home>")
    tmp_dir = tempfile.gettempdir()
    add(tmp_dir, "<tmp>")
    add(os.path.realpath(tmp_dir), "<tmp>")
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    return pairs


def export_run_test(deployment: str, record: RunRecord, target_dir: Path) -> bool:
    """Write a scrubbed run record JSON and an offline replay assertion stub into `target_dir`."""
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{deployment}_{record.id[:12]}"
    json_path = target_dir / f"{stem}.json"
    py_path = target_dir / f"{stem}.py"

    payload = {"deployment": deployment, **record.data}
    scrubbed = _scrub_paths(scrub_value(payload), _path_replacements(record.data))
    json_path.write_text(json.dumps(scrubbed, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")

    stub = f'''# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Offline replay assertions for {deployment} run {record.id[:12]}."""

from pathlib import Path
from typing import Any


def assert_replay(result: Any, record: dict[str, Any], workspace: Path) -> None:
    """Assert harness behavior (routes, tools, checkpoints, completion) — not model wording."""
    assert result is not None
    assert record.get("deployment") == {deployment!r}
    assert workspace.is_dir()
'''
    if not py_path.exists():
        py_path.write_text(stub, encoding="utf-8")
    print(f"Exported replay test to {json_path} and {py_path}")
    return True


def runs(deployment: str | None = None, run_id: str | None = None, all_: bool = False,
         failed: bool = False, output_format: str = "text", delete: bool = False,
         export_test: Path | None = None) -> bool:
    """
    List runs: the unfinished ones (to resume), or every kept one with --all, or the failed ones. With an id
    (`modulus runs <id>` or `modulus runs <flow> <id|number>`), show one run. With --delete, remove them.
    With --export-test <dir>, write a scrubbed record and assertion stub for offline replay testing.
    """
    project = load_project(".")
    if delete:
        return delete_runs(project, deployment, run_id, all_, failed)
    if deployment and deployment not in _served(project) and run_id is None:
        # `modulus runs <id>`
        found = _find(project, deployment)
        if found is None:
            print_error(f"No flow or run {deployment!r}: `modulus runs --all` lists the runs")
            return False
        if export_test is not None:
            return export_run_test(*found, export_test)
        return show_run(*found, output_format=output_format)
    if run_id is not None:
        # The command line takes the run after the flow, so a run id always comes with one
        assert deployment is not None
        store = _store(project, deployment)
        record = store.lookup(run_id, _listed(store, all_, failed))
        if record is None and (whole_number(run_id) is None or len(run_id) >= 4):
            record = store.lookup(run_id)
        if record is None:
            print_error(f"No run {run_id!r} in {deployment}: `modulus runs {deployment} --all` lists them")
            return False
        if export_test is not None:
            return export_run_test(deployment or "", record, export_test)
        return show_run(deployment, record, output_format=output_format)
    if export_test is not None:
        print_error("Say which run to export: `modulus runs <flow> <id> --export-test <dir>`")
        return False

    names = [deployment] if deployment else _served(project)
    found = False
    for name in names:
        records = _listed(_store(project, name), all_, failed)
        if not records:
            continue
        found = True
        print(f"{Fore.CYAN}{name}{Style.RESET_ALL}")
        for n, record in enumerate(records, 1):
            info = record.describe()
            when = time.strftime("%b %d %H:%M", time.localtime(info["started"] or 0))
            step = f" at {info['step']}" if info.get("step") and info["status"] != "done" else ""
            color = STATUS_COLORS.get(info["status"], "")
            cost = f"  {money(info['cost'])}" if info.get("cost") else ""
            wait = info.get("wait")
            if info["status"] == "waiting" and isinstance(wait, dict) and wait.get("question"):
                snippet = f"? {wait['question']}"
            else:
                snippet = info["text"]
            print(f"  {n}. {record.id[:8]}  {color}{info['status']}{Style.RESET_ALL}{step}  {when}{cost}  "
                  f"{Style.DIM}{' '.join(snippet.split())[:70]}{Style.RESET_ALL}")
    what = "failed runs" if failed else "runs" if all_ else "unfinished runs"
    if not found:
        print(f"No {what}" + (f" in {deployment}" if deployment else "")
              + ("" if all_ or failed else " (--all lists finished ones too)"))
    else:
        print(f"{Style.DIM}modulus runs <id> shows one; modulus resume <flow> [number or id] carries one on; "
              f"modulus replay <id> runs one again{Style.RESET_ALL}")
    return True


def _steps(steps: list[dict[str, Any]], depth: int = 0):
    """Every step, with how deeply it's nested (a flow step's flow has steps of its own)."""
    for step in steps:
        yield depth, step
        if step.get("trace"):
            yield from _steps(step["trace"], depth + 1)


def show_run(deployment: str, record: RunRecord, output_format: str = "text") -> bool:
    """One run: its request, each step with its time, cost, tool calls and output, and the answer."""
    from modulus.terminal import duration

    data = record.data
    if output_format == "json":
        print(json.dumps({"deployment": deployment, **data}, default=str))
        return True
    color = STATUS_COLORS.get(record.status, "")
    elapsed = _elapsed(record)
    print(f"{Fore.CYAN}{deployment}{Style.RESET_ALL} run {record.id}  {color}{record.status}{Style.RESET_ALL}  "
          f"{time.strftime('%b %d %H:%M:%S', time.localtime(data.get('started') or 0))}"
          + (f"  {duration(elapsed)}" if elapsed is not None else "")
          + (f"  {money(data['cost'])}" if data.get("cost") else ""))
    print(f"\n{Style.BRIGHT}Request{Style.RESET_ALL}\n{data.get('text', '')}\n")
    for depth, step in _steps([s for node in data.get("trace") or [] for s in node.get("steps") or []]):
        if not step.get("step"):
            continue
        indent = "  " * (depth + 1)
        who = f" ({step['agent']}, {step.get('model')})" if step.get("agent") else f" ({step.get('type')})"
        bits = [duration(step["elapsed"]) if step.get("elapsed") is not None else None,
                money(step["cost"]) if step.get("cost") else None,
                f"{len(step.get('turns') or [])} turns" if step.get("turns") else None,
                f"round {step['round']}" if (step.get("round") or 1) > 1 else None]
        line = f"{indent}{Style.BRIGHT}{step['step']}{Style.RESET_ALL}{who}  {Style.DIM}{'  '.join(b for b in bits if b)}{Style.RESET_ALL}"
        print(line)
        for call in step.get("tool_calls") or []:
            arguments = json.dumps(call.get("arguments"), ensure_ascii=False)
            mark = f"{Fore.RED}x{Style.RESET_ALL}" if call.get("is_error") else "-"
            print(f"{indent}  {mark} {call['name']}({start_of(arguments, 100)})"
                  + (f"  {Style.DIM}{call['purpose']}{Style.RESET_ALL}" if call.get("purpose") else ""))
        if step.get("route"):
            print(f"{indent}  route: {step['route'].get('label')} -> {step['route'].get('to')}")
        for warning in step.get("warnings") or []:
            print(f"{indent}  {Fore.YELLOW}warning: {warning}{Style.RESET_ALL}")
        if step.get("error"):
            print(f"{indent}  {Fore.RED}error: {step['error']}{Style.RESET_ALL}")
        elif step.get("output"):
            print(f"{indent}  {Style.DIM}{' '.join(str(step['output']).split())[:160]}{Style.RESET_ALL}")
    if isinstance(data.get("wait"), dict) and data["wait"].get("question"):
        wait = data["wait"]
        print(f"\n{Style.BRIGHT}Waiting{Style.RESET_ALL}\n{wait['question']}")
        if wait.get("choices"):
            print(f"{Style.DIM}Choices: {', '.join(wait['choices'])}{Style.RESET_ALL}")
    if data.get("error"):
        print(f"\n{Fore.RED}{data['error']}{Style.RESET_ALL}")
    if data.get("output") is not None:
        print(f"\n{Style.BRIGHT}Answer{Style.RESET_ALL}\n{data['output']}")
    return True


def _started(name: str) -> "LiveDeployment | None":
    """Flow `name`, built to carry on or repeat a run without its triggers. None, and says why, when it can't be."""
    from modulus.core.serving.live import LiveDeployment, ReloadError
    live = LiveDeployment(name, Path("."))
    try:
        live.start()
    except (ReloadError, ValueError) as e:
        print_error(f"Flow {name} can't start: {e}")
        return None
    return live


def replay(run_id: str, deployment: str | None = None) -> bool:
    """Run a kept run's request again against the files as they are now, and show both answers."""
    from modulus.cli.serve import running
    from modulus.terminal import duration

    project = load_project(".")
    found = _find(project, run_id, deployment)
    if found is None:
        print_error(f"No run {run_id!r}: `modulus runs --all` lists the runs")
        return False
    name, record = found
    started_flow = _started(name)
    if started_flow is None:
        return False
    live = running(started_flow)
    node = record.data.get("node")
    if node not in live.config.nodes:
        node = next((n.name for n in live.nodes_of("terminal", "web", "api")), None)
    print(f"Replaying run {record.id[:8]} of {name}: {' '.join(record.data.get('text', '').split())[:80]}")
    started = time.monotonic()
    if node is None:
        node = next((n.name for n in live.source_nodes()), None)
    if node is None:
        print_error(f"Flow {name} has no trigger to replay run {record.id[:8]} through")
        return False
    event = live.new_event(node)
    # A conversation of its own: it shouldn't add to (or depend on) the chat the run came from
    live.push(node, record.data.get("text", ""), f"replay-{event.id}", None, event)
    seconds = time.monotonic() - started
    old_elapsed = _elapsed(record)
    print(f"\n{Style.BRIGHT}Before{Style.RESET_ALL}  {record.status}"
          + (f"  {duration(old_elapsed)}" if old_elapsed is not None else "")
          + (f"  {money(record.data['cost'])}" if record.data.get("cost") else "")
          + f"\n{record.data.get('output') or record.data.get('error') or '(no answer)'}")
    status = "failed" if event.error else "done"
    print(f"\n{Style.BRIGHT}Now{Style.RESET_ALL}  {status}  {duration(seconds)}"
          + (f"  {money(event.cost)}" if event.cost else "") + f"  (run {event.id[:8]})"
          + f"\n{event.response if event.error is None else event.error.get('message')}")
    return event.error is None


def resume(deployment: str | None = None, run_id: str | None = None, max_cost: float | None = None) -> bool:
    """
    Carry on with a run from the step it was on, showing its progress like the terminal chat. `max_cost` replaces
    the run's limit, and what it spent before counts.
    """
    from modulus.terminal import TerminalChat

    project = load_project(".")
    name = choose_flow(project, deployment, "resume")
    if name is None:
        return False
    record = RunStore(Path("."), name).find(run_id)
    if record is None:
        print_error(f"No unfinished run {run_id or ''} in {name}: `modulus runs {name}` lists them")
        return False
    live = _started(name)
    if live is None:
        return False
    chat = TerminalChat(live, record.data["node"])
    chat.request_limit = max_cost
    event = chat.resume(record.id)
    return event is not None and event.error is None
