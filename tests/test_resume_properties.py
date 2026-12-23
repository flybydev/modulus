# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Crash-consistency tests for checkpoints, resume, worktree isolation, and RunRecord.save().
"""
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from modulus.cli.commands.runs import resume as cli_resume
from modulus.core.live import LiveDeployment
from modulus.core.nodes import NodeType, NodeTypes
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import WORKSPACE_OVERRIDE
from modulus.core.resources.flow import Flow, FlowError
from modulus.core.runs import Checkpoint, RunStore
from modulus.core.worktree import _flow_worktree, merge_flow_branch


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@modulus.local"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Modulus Test"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)


def _cleanup_worktrees(repo: Path) -> None:
    """Remove any leftover git worktrees created for `repo` so tests never leak temp dirs."""
    res = subprocess.run(
        ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
        capture_output=True, text=True,
    )
    if res.returncode != 0:
        return
    repo_resolved = repo.resolve()
    for line in res.stdout.splitlines():
        if line.startswith("worktree "):
            wt = Path(line.split(" ", 1)[1].strip())
            if wt.resolve() != repo_resolved:
                subprocess.run(
                    ["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)],
                    capture_output=True,
                )
                shutil.rmtree(wt, ignore_errors=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "prune"], capture_output=True)


def _make_node_types(handlers: dict) -> NodeTypes:
    types = NodeTypes()
    for name, fn in handlers.items():
        types.types[name] = NodeType(name=name, folder=Path("."), _module=SimpleNamespace(run=fn))
    return types


def test_worktree_stop_and_resume_preserves_uncommitted_work(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("MODULUS_CWD", str(repo))

    def write_file(text, cfg, ctx):
        ws = Path(WORKSPACE_OVERRIDE.get() or repo)
        (ws / "draft.txt").write_text("uncommitted work", encoding="utf-8")
        return "wrote"

    def read_file(text, cfg, ctx):
        ws = Path(WORKSPACE_OVERRIDE.get() or repo)
        draft = ws / "draft.txt"
        return draft.read_text(encoding="utf-8") if draft.exists() else "MISSING"

    flow_toml = """
[flow]
isolation = "worktree"

[node.writer]
type = "writer"
next = ["reader"]

[node.reader]
type = "reader"
"""
    node_types = _make_node_types({"writer": write_file, "reader": read_file})
    flow = Flow(TomlParser().parse_flow_text("wt_flow", flow_toml), {}, node_types=node_types)
    record = RunStore(tmp_path, "d").create("run-wt", "chat", "go", None)
    cancel = threading.Event()

    def stop_after_writer(event):
        if event["event"] == "step_done" and event["step"] == "writer":
            cancel.set()

    try:
        with pytest.raises(FlowError) as exc:
            flow.run("go", on_event=stop_after_writer, cancel=cancel, checkpoint=record.checkpoint("wt_flow"))
        assert exc.value.stopped

        resumed = flow.run("go", checkpoint=record.checkpoint("wt_flow"))
        assert resumed.output == "uncommitted work"
    finally:
        _cleanup_worktrees(repo)


_REC_NODE_PY = """
import json
import os
import time
from pathlib import Path

from modulus.core.resources.agent import WORKSPACE_OVERRIDE


def run(text, config, ctx):
    tag = config.get("tag", "step")
    delay = float(config.get("sleep") or 0)
    if delay > 0:
        time.sleep(delay)
    log_path = os.environ.get("MODULUS_CALL_LOG")
    if log_path:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"tag": tag, "input": text}) + "\\n")
    mode = config.get("mode", "append")
    if mode == "write_ws":
        ws = Path(WORKSPACE_OVERRIDE.get() or os.environ.get("MODULUS_CWD") or ".")
        p = ws / config.get("filename", "draft.txt")
        prev = p.read_text(encoding="utf-8") if p.exists() else ""
        p.write_text(prev + config.get("content", tag), encoding="utf-8")
        return f"{text}|{tag}"
    if mode == "read_ws":
        ws = Path(WORKSPACE_OVERRIDE.get() or os.environ.get("MODULUS_CWD") or ".")
        p = ws / config.get("filename", "draft.txt")
        return p.read_text(encoding="utf-8") if p.exists() else "MISSING"
    if mode == "loop_check":
        count = text.count("body")
        return "done" if count >= 2 else "again"
    return f"{text}|{tag}"
"""


def _write_project(root: Path, flows: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "modulus.toml").write_text("", encoding="utf-8")
    node_dir = root / "nodes" / "rec"
    node_dir.mkdir(parents=True, exist_ok=True)
    (node_dir / "node.toml").write_text(
        '[node]\nname = "rec"\nlabel = "Recorder"\n'
        '[[field]]\nkey = "tag"\nkind = "string"\n'
        '[[field]]\nkey = "mode"\nkind = "string"\n'
        '[[field]]\nkey = "filename"\nkind = "string"\n'
        '[[field]]\nkey = "content"\nkind = "string"\n'
        '[[field]]\nkey = "sleep"\nkind = "string"\n',
        encoding="utf-8",
    )
    (node_dir / "node.py").write_text(_REC_NODE_PY, encoding="utf-8")

    flows_dir = root / "flows"
    flows_dir.mkdir(exist_ok=True)
    for name, body in flows.items():
        (flows_dir / f"{name}.toml").write_text(body, encoding="utf-8")

    (flows_dir / "app.toml").write_text(
        """
[node.chat]
type = "terminal.chat"
next = ["main"]

[node.main]
flow = "main"
next = ["answer"]

[node.answer]
type = "terminal.reply"
""",
        encoding="utf-8",
    )
    return root


def _read_calls(log_path: Path) -> list[str]:
    if not log_path.exists():
        return []
    return [json.loads(line)["tag"] for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _saved_steps_count(record_data: dict) -> int:
    return sum(
        len(f.get("trace", []))
        for f in record_data.get("flows", {}).values()
        if isinstance(f, dict)
    )


def _trace_steps(record_data: dict) -> dict[str, list[str]]:
    return {
        key: [entry["step"] for entry in flow_state.get("trace", [])]
        for key, flow_state in record_data.get("flows", {}).items()
        if isinstance(flow_state, dict)
    }


def _assert_crash_consistent(tmp_path: Path, monkeypatch, flows: dict[str, str], *, is_worktree: bool = False):
    project_dir = _write_project(tmp_path / "proj", flows)
    monkeypatch.chdir(project_dir)

    repo = None
    if is_worktree:
        repo = tmp_path / "repo"
        _init_git_repo(repo)
        monkeypatch.setenv("MODULUS_CWD", str(repo))

    real_save = Checkpoint.save

    try:
        # 1. Baseline uninterrupted run to capture expected output, trace, call counts, and save points.
        base_log = tmp_path / "calls_base.jsonl"
        monkeypatch.setenv("MODULUS_CALL_LOG", str(base_log))
        expected_steps_at_save: list[int] = []

        def record_saves(self, state):
            real_save(self, state)
            if not state.get("done") and state.get("trace"):
                expected_steps_at_save.append(_saved_steps_count(self.record.data))

        monkeypatch.setattr(Checkpoint, "save", record_saves)
        dep = LiveDeployment("app", project_dir).start()
        base_ev = dep.push("chat", "go", "s-base")
        monkeypatch.setattr(Checkpoint, "save", real_save)

        assert base_ev.error is None
        base_rec = RunStore(project_dir, "app").get(base_ev.id)
        assert base_rec is not None and base_rec.status == "done"
        expected_output = base_ev.response
        expected_calls = sorted(_read_calls(base_log))
        expected_traces = _trace_steps(base_rec.data)
        assert len(expected_steps_at_save) >= 1

        # 2. Stop right after the k-th checkpoint save returns, verify on-disk progress, and resume
        #    through cli/commands/runs.py.
        for k, expected_done in enumerate(expected_steps_at_save, start=1):
            call_log = tmp_path / f"calls_k{k}.jsonl"
            monkeypatch.setenv("MODULUS_CALL_LOG", str(call_log))
            dep = LiveDeployment("app", project_dir).start()
            ev = dep.new_event("chat")
            saves_seen = [0]

            def stop_after_kth_save(self, state, _seen=saves_seen, _ev=ev, _k=k):
                real_save(self, state)
                if not state.get("done") and state.get("trace"):
                    _seen[0] += 1
                    if _seen[0] >= _k:
                        _ev.cancel.set()

            monkeypatch.setattr(Checkpoint, "save", stop_after_kth_save)
            dep.push("chat", "go", f"s-{k}", event=ev)
            monkeypatch.setattr(Checkpoint, "save", real_save)

            assert ev.error is not None, f"Expected stop at save k={k}"
            stopped_rec = RunStore(project_dir, "app").get(ev.id)
            assert stopped_rec is not None
            assert _saved_steps_count(stopped_rec.data) == expected_done, (
                f"Expected {expected_done} steps saved on disk at k={k}, "
                f"got {_saved_steps_count(stopped_rec.data)}"
            )

            ok = cli_resume("app", ev.id)
            assert ok is True, f"cli_runs.resume failed at k={k}"

            rec = RunStore(project_dir, "app").get(ev.id)
            assert rec is not None and rec.status == "done"
            assert rec.data["output"] == expected_output, f"Output mismatch at k={k}"
            assert _trace_steps(rec.data) == expected_traces, (
                f"Trace mismatch at k={k}: {_trace_steps(rec.data)} vs {expected_traces}"
            )
            assert sorted(_read_calls(call_log)) == expected_calls, (
                f"Side-effecting nodes did not run once at k={k}: {_read_calls(call_log)} vs {expected_calls}"
            )
    finally:
        monkeypatch.setattr(Checkpoint, "save", real_save)
        if repo is not None:
            _cleanup_worktrees(repo)


def test_crash_consistency_linear(tmp_path, monkeypatch):
    flows = {
        "main": """
[node.a]
type = "rec"
tag = "a"
next = ["b"]

[node.b]
type = "rec"
tag = "b"
next = ["c"]

[node.c]
type = "rec"
tag = "c"
"""
    }
    _assert_crash_consistent(tmp_path, monkeypatch, flows)


def test_crash_consistency_parallel(tmp_path, monkeypatch):
    flows = {
        "main": """
[node.start]
type = "rec"
tag = "start"
next = ["left", "right"]

[node.left]
type = "rec"
tag = "left"
next = ["join"]

[node.right]
type = "rec"
tag = "right"
next = ["join"]

[node.join]
type = "rec"
tag = "join"
"""
    }
    _assert_crash_consistent(tmp_path, monkeypatch, flows)


def test_crash_consistency_loop(tmp_path, monkeypatch):
    flows = {
        "main": """
[flow]
max_rounds = 4

[node.init]
type = "rec"
tag = "init"
next = ["body"]

[node.body]
type = "rec"
tag = "body"
next = ["check"]

[node.check]
type = "rec"
tag = "check"
mode = "loop_check"
routes = [
  { label = "done", to = "finish" },
  { label = "again", to = "body" },
]

[node.finish]
type = "rec"
tag = "finish"
"""
    }
    _assert_crash_consistent(tmp_path, monkeypatch, flows)


def test_crash_consistency_subflow(tmp_path, monkeypatch):
    flows = {
        "sub": """
[node.s1]
type = "rec"
tag = "s1"
next = ["s2"]

[node.s2]
type = "rec"
tag = "s2"
""",
        "main": """
[node.before]
type = "rec"
tag = "before"
next = ["sub_step"]

[node.sub_step]
type = "flow"
flow = "sub"
next = ["after"]

[node.after]
type = "rec"
tag = "after"
""",
    }
    _assert_crash_consistent(tmp_path, monkeypatch, flows)


def test_crash_consistency_worktree(tmp_path, monkeypatch):
    flows = {
        "main": """
[flow]
isolation = "worktree"

[node.writer]
type = "rec"
tag = "writer"
mode = "write_ws"
filename = "draft.txt"
content = "part1-"
next = ["modifier"]

[node.modifier]
type = "rec"
tag = "modifier"
mode = "write_ws"
filename = "draft.txt"
content = "part2"
next = ["reader"]

[node.reader]
type = "rec"
tag = "reader"
mode = "read_ws"
filename = "draft.txt"
"""
    }
    _assert_crash_consistent(tmp_path, monkeypatch, flows, is_worktree=True)


def test_run_record_save_os_replace_fault(tmp_path, monkeypatch):
    """If os.replace raises once during RunRecord.save(), the prior file stays intact and no .tmp leaks."""
    store = RunStore(tmp_path, "app")
    rec = store.create("r1", "chat", "hello", "s1")
    rec.set(step="v1")
    before = json.loads(rec.path.read_text(encoding="utf-8"))
    assert before["step"] == "v1"

    real_replace = os.replace
    raised = [False]

    def flaky_replace(src, dst):
        if not raised[0]:
            raised[0] = True
            raise OSError("simulated os.replace failure")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)

    with pytest.raises(OSError, match="simulated os.replace failure"):
        rec.set(step="v2")

    # Previous valid checkpoint on disk is untouched and no temp file is left behind.
    after_fail = json.loads(rec.path.read_text(encoding="utf-8"))
    assert after_fail["step"] == "v1"
    leftovers = [p for p in rec.path.parent.iterdir() if p.suffix == ".tmp"]
    assert leftovers == []

    # Subsequent save succeeds cleanly.
    rec.save()
    after_retry = json.loads(rec.path.read_text(encoding="utf-8"))
    assert after_retry["step"] == "v2"


def test_run_record_save_lock_held_across_replace(tmp_path, monkeypatch):
    """RunRecord.save() holds its lock across the temp write and os.replace so concurrent saves stay ordered."""
    store = RunStore(tmp_path, "app")
    rec = store.create("r2", "chat", "hello", "s1")

    real_replace = os.replace
    lock_states: list[bool] = []

    def checking_replace(src, dst):
        lock_states.append(rec._lock.locked())
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", checking_replace)
    rec.set(step="v1")

    assert lock_states == [True]


def test_worktree_normal_give_up_commits_uncommitted_work(tmp_path, monkeypatch, capsys):
    """A worktree flow that finishes normally (e.g. via give_up) commits uncommitted work to its branch."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("MODULUS_CWD", str(repo))

    flows = {
        "main": """
[flow]
isolation = "worktree"

[node.writer]
type = "rec"
tag = "writer"
mode = "write_ws"
filename = "wip.txt"
content = "uncommitted work from give_up run"
next = ["give_up"]

[node.give_up]
type = "template"
template = "gave up cleanly"
"""
    }
    project_dir = _write_project(tmp_path / "proj", flows)
    monkeypatch.chdir(project_dir)
    monkeypatch.setenv("MODULUS_CALL_LOG", str(tmp_path / "calls.jsonl"))

    try:
        dep = LiveDeployment("app", project_dir).start()
        ev = dep.push("chat", "go", "s-giveup")
        assert ev.error is None
        assert ev.response == "gave up cleanly"

        err = capsys.readouterr().err
        assert "[modulus] warning: preserved uncommitted work on branch " in err

        branches = subprocess.run(
            ["git", "-C", str(repo), "branch", "--list", "modulus/main-*", "--format=%(refname:short)"],
            capture_output=True, text=True, check=True,
        ).stdout.strip().splitlines()
        assert len(branches) == 1
        branch = branches[0]
        assert branch in err

        content = subprocess.run(
            ["git", "-C", str(repo), "show", f"{branch}:wip.txt"],
            capture_output=True, text=True, check=True,
        ).stdout
        assert content == "uncommitted work from give_up run"
    finally:
        _cleanup_worktrees(repo)


def test_run_record_remove_cleans_up_kept_worktree(tmp_path, monkeypatch):
    """Deleting a stopped run (or pruning old runs) removes its kept worktree directory."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("MODULUS_CWD", str(repo))

    flows = {
        "main": """
[flow]
isolation = "worktree"

[node.writer]
type = "rec"
tag = "writer"
mode = "write_ws"
filename = "draft.txt"
content = "hello"
next = ["after"]

[node.after]
type = "rec"
tag = "after"
"""
    }
    project_dir = _write_project(tmp_path / "proj", flows)
    monkeypatch.chdir(project_dir)
    monkeypatch.setenv("MODULUS_CALL_LOG", str(tmp_path / "calls.jsonl"))

    try:
        dep = LiveDeployment("app", project_dir).start()
        ev = dep.new_event("chat")

        def stop_after_first(event):
            if event.get("event") == "step_done":
                ev.cancel.set()

        dep.push("chat", "go", "s-rm", on_event=stop_after_first, event=ev)
        assert ev.error is not None

        rec = RunStore(project_dir, "app").get(ev.id)
        assert rec is not None
        wt_info = rec.data.get("worktree")
        assert isinstance(wt_info, dict)
        wt_path = Path(wt_info["path"])
        assert wt_path.is_dir()

        rec.remove()
        assert not wt_path.exists()
    finally:
        _cleanup_worktrees(repo)


def test_worktree_merge_deleted_branch_clean_and_dirty(tmp_path, monkeypatch, capsys):
    """After merge_flow_branch(..., delete_branch=True), clean exit does not warn and dirty exit reattaches."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("MODULUS_CWD", str(repo))

    def merge_clean(text, cfg, ctx):
        ws = Path(WORKSPACE_OVERRIDE.get() or repo)
        fname = cfg.get("file", "merged.txt")
        (ws / fname).write_text(f"{fname}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(ws), "add", fname], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(ws), "commit", "-m", f"add {fname}"], check=True, capture_output=True)
        br = subprocess.run(
            ["git", "-C", str(ws), "rev-parse", "--abbrev-ref", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        ok, msg = merge_flow_branch(str(repo), "main", br, worktree=str(ws), delete_branch=True)
        assert ok, msg
        return br

    def merge_then_dirty(text, cfg, ctx):
        br = merge_clean(text, {"file": "merged2.txt"}, ctx)
        ws = Path(WORKSPACE_OVERRIDE.get() or repo)
        (ws / "leftover.txt").write_text("dirty after merge", encoding="utf-8")
        return br

    clean_toml = """
[flow]
isolation = "worktree"

[node.do_merge]
type = "merge_clean"
"""
    dirty_toml = """
[flow]
isolation = "worktree"

[node.do_merge]
type = "merge_dirty"
"""
    node_types = _make_node_types({"merge_clean": merge_clean, "merge_dirty": merge_then_dirty})

    try:
        # (a) Clean exit after merge_flow_branch deleted the branch: no warning, worktree popped on disk.
        store = RunStore(tmp_path, "d")
        rec_clean = store.create("run-merge-clean", "chat", "go", None)
        flow_clean = Flow(TomlParser().parse_flow_text("wt_clean", clean_toml), {}, node_types=node_types)
        res_clean = flow_clean.run("go", checkpoint=rec_clean.checkpoint("wt_clean"))
        err_clean = capsys.readouterr().err
        assert "kept branch" not in err_clean
        assert "preserved uncommitted" not in err_clean
        reloaded = store.get("run-merge-clean")
        assert reloaded is not None and "worktree" not in reloaded.data
        branch_check = subprocess.run(
            ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{res_clean.output}"],
            capture_output=True,
        )
        assert branch_check.returncode != 0

        # (b) Dirty file written after merge_flow_branch deleted the branch: reattached and committed.
        rec_dirty = store.create("run-merge-dirty", "chat", "go", None)
        flow_dirty = Flow(TomlParser().parse_flow_text("wt_dirty", dirty_toml), {}, node_types=node_types)
        res_dirty = flow_dirty.run("go", checkpoint=rec_dirty.checkpoint("wt_dirty"))
        err_dirty = capsys.readouterr().err
        assert f"preserved uncommitted work on branch {res_dirty.output}" in err_dirty
        content = subprocess.run(
            ["git", "-C", str(repo), "show", f"{res_dirty.output}:leftover.txt"],
            check=True, capture_output=True, text=True,
        ).stdout
        assert content == "dirty after merge"
    finally:
        _cleanup_worktrees(repo)


def test_worktree_resume_prunes_stale_worktree_when_dir_deleted(tmp_path, monkeypatch):
    """If a kept worktree directory is deleted externally, resume prunes git's stale entry and recreates it."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("MODULUS_CWD", str(repo))

    def write_file(text, cfg, ctx):
        ws = Path(WORKSPACE_OVERRIDE.get() or repo)
        (ws / "draft.txt").write_text("survived deletion", encoding="utf-8")
        return "wrote"

    def read_file(text, cfg, ctx):
        ws = Path(WORKSPACE_OVERRIDE.get() or repo)
        draft = ws / "draft.txt"
        return draft.read_text(encoding="utf-8") if draft.exists() else "MISSING"

    flow_toml = """
[flow]
isolation = "worktree"

[node.writer]
type = "writer"
next = ["reader"]

[node.reader]
type = "reader"
"""
    node_types = _make_node_types({"writer": write_file, "reader": read_file})
    flow = Flow(TomlParser().parse_flow_text("wt_prune", flow_toml), {}, node_types=node_types)
    record = RunStore(tmp_path, "d").create("run-prune", "chat", "go", None)
    cancel = threading.Event()

    def stop_after_writer(event):
        if event["event"] == "step_done" and event["step"] == "writer":
            cancel.set()

    try:
        with pytest.raises(FlowError) as exc:
            flow.run("go", on_event=stop_after_writer, cancel=cancel, checkpoint=record.checkpoint("wt_prune"))
        assert exc.value.stopped

        wt_path = Path(record.data["worktree"]["path"])
        assert wt_path.is_dir()
        # Externally delete the directory without telling git, leaving a stale worktree entry.
        shutil.rmtree(wt_path)
        assert not wt_path.exists()

        resumed = flow.run("go", checkpoint=record.checkpoint("wt_prune"))
        assert resumed.output == "survived deletion"
    finally:
        _cleanup_worktrees(repo)


def test_parallel_cancel_mid_batch_resumes_without_duplicate_side_effects(tmp_path, monkeypatch):
    """Cancelling while a slow parallel sibling is running waits a grace period and checkpoints finished steps."""
    import time

    flow_toml = """
[node.fast]
type = "rec"
tag = "fast"
next = ["join"]

[node.slow]
type = "rec"
tag = "slow"
sleep = "0.15"
next = ["join"]

[node.join]
type = "rec"
tag = "join"
"""
    project_dir = _write_project(tmp_path / "proj", {"main": flow_toml})
    monkeypatch.chdir(project_dir)

    # 1. Baseline uninterrupted run.
    base_log = tmp_path / "calls_base.jsonl"
    monkeypatch.setenv("MODULUS_CALL_LOG", str(base_log))
    dep = LiveDeployment("app", project_dir).start()
    base_ev = dep.push("chat", "go", "s-base")
    assert base_ev.error is None
    expected_output = base_ev.response
    expected_calls = sorted(_read_calls(base_log))
    assert expected_calls == ["fast", "join", "slow"]

    # 2. Cancel while `slow` is still sleeping (after `fast` has completed).
    call_log = tmp_path / "calls_cancel.jsonl"
    monkeypatch.setenv("MODULUS_CALL_LOG", str(call_log))
    dep = LiveDeployment("app", project_dir).start()
    ev = dep.new_event("chat")

    def trigger_cancel():
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if "fast" in _read_calls(call_log):
                break
            time.sleep(0.01)
        ev.cancel.set()

    threading.Thread(target=trigger_cancel, daemon=True).start()
    dep.push("chat", "go", "s-cancel", event=ev)
    assert ev.error is not None

    # 3. Resume through cli_resume and verify each step ran exactly once and output matches.
    ok = cli_resume("app", ev.id)
    assert ok is True
    rec = RunStore(project_dir, "app").get(ev.id)
    assert rec is not None and rec.status == "done"
    assert rec.data["output"] == expected_output
    assert sorted(_read_calls(call_log)) == expected_calls


def test_parallel_cancel_abandons_step_past_grace_period_and_warns(tmp_path, monkeypatch, capsys):
    """Steps still running after CANCEL_GRACE_SECONDS are abandoned, named in FlowError and warning, while finished siblings are saved."""
    import modulus.core.resources.flow.engine as engine_mod

    monkeypatch.setattr(engine_mod, "CANCEL_GRACE_SECONDS", 0.05)

    fast_started = threading.Event()
    stuck_started = threading.Event()
    stuck_release = threading.Event()
    calls: list[str] = []

    def fast_node(text, cfg, ctx):
        calls.append("fast")
        fast_started.set()
        return "fast-ok"

    def stuck_node(text, cfg, ctx):
        calls.append("stuck")
        stuck_started.set()
        stuck_release.wait(timeout=2.0)
        return "stuck-ok"

    flow_toml = """
[node.fast]
type = "fast"
next = ["join"]

[node.stuck]
type = "stuck"
next = ["join"]

[node.join]
type = "fast"
"""
    node_types = _make_node_types({"fast": fast_node, "stuck": stuck_node})
    flow = Flow(TomlParser().parse_flow_text("par_grace", flow_toml), {}, node_types=node_types)
    record = RunStore(tmp_path, "d").create("run-grace", "chat", "go", None)
    cancel = threading.Event()

    def trigger_cancel():
        fast_started.wait(timeout=2.0)
        stuck_started.wait(timeout=2.0)
        cancel.set()

    threading.Thread(target=trigger_cancel, daemon=True).start()
    try:
        with pytest.raises(FlowError) as exc:
            flow.run("go", cancel=cancel, checkpoint=record.checkpoint("par_grace"))
        assert exc.value.stopped
        assert "stuck" in str(exc.value)
        err = capsys.readouterr().err
        assert "[modulus] warning:" in err
        assert "stuck" in err
        # Finished sibling `fast` was checkpointed; `stuck` was put back in pending.
        saved = record.data["flows"]["par_grace"]
        assert "stuck" in saved["pending"]
        assert "fast" not in saved["pending"]
    finally:
        stuck_release.set()


def test_parallel_cancel_cooperatively_stopped_sibling_resumes(tmp_path):
    """A parallel sibling that cooperatively stops on cancel is put back in pending and runs on resume."""
    import time

    from modulus.core.resources.agent import Stopped

    fast_done = threading.Event()
    coop_started = threading.Event()
    calls: list[str] = []
    cancel = threading.Event()

    def fast_node(text, cfg, ctx):
        calls.append("fast")
        fast_done.set()
        return "fast-ok"

    def coop_node(text, cfg, ctx):
        calls.append("coop")
        coop_started.set()
        if cancel.wait(timeout=0.5):
            raise Stopped()
        return "coop-ok"

    def join_node(text, cfg, ctx):
        calls.append("join")
        return f"joined:{text}"

    flow_toml = """
[node.fast]
type = "fast"
next = ["join"]

[node.coop]
type = "coop"
next = ["join"]

[node.join]
type = "join"
"""
    node_types = _make_node_types({"fast": fast_node, "coop": coop_node, "join": join_node})
    flow = Flow(TomlParser().parse_flow_text("par_coop", flow_toml), {}, node_types=node_types)
    record = RunStore(tmp_path, "d").create("run-coop", "chat", "go", None)

    def trigger_cancel():
        fast_done.wait(timeout=2.0)
        coop_started.wait(timeout=2.0)
        # Let `fast` return and record its outcome before cancelling `coop`.
        time.sleep(0.05)
        cancel.set()

    threading.Thread(target=trigger_cancel, daemon=True).start()
    with pytest.raises(FlowError) as exc:
        flow.run("go", cancel=cancel, checkpoint=record.checkpoint("par_coop"))
    assert exc.value.stopped

    saved = record.data["flows"]["par_coop"]
    assert "coop" in saved["pending"]
    assert "fast" not in saved["pending"]

    # Resume with a fresh (unset) cancel event: fast must NOT re-run; coop and join must run.
    cancel.clear()
    resumed = flow.run("go", cancel=cancel, checkpoint=record.checkpoint("par_coop"))
    assert calls.count("fast") == 1
    assert calls.count("join") == 1
    assert "fast-ok" in resumed.output
    assert "coop-ok" in resumed.output


def test_a_new_request_after_a_restart_reattaches_to_the_sessions_worktree(tmp_path, monkeypatch):
    """The process died mid-request: the session's next message works where that one was, uncommitted files included."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    flow = "[flow]\nisolation = \"worktree\"\n\n[node.where]\ntype = \"rec\"\ntag = \"where\"\n"
    project_dir = _write_project(tmp_path / "proj", {"main": flow})
    monkeypatch.chdir(project_dir)
    monkeypatch.setenv("MODULUS_CALL_LOG", str(tmp_path / "calls.jsonl"))
    kept = tmp_path / "kept"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "modulus/main-dead", str(kept)], cwd=repo, check=True)
    (kept / "draft.txt").write_text("half done")
    try:
        dep = LiveDeployment("app", project_dir).start()
        old = dep.run_store.create("old", "chat", "go", "s")
        old.data.update(pid=2 ** 22 + 1, worktree={"path": str(kept), "branch": "modulus/main-dead",
                                                   "repo_root": str(repo.resolve()), "origin_branch": "main"})
        old.save()
        assert dep.push("chat", "carry on", "s").error is None
        # Kept for the request after that one too, since it still isn't merged
        assert _git_out(repo, "show", "modulus/main-dead:draft.txt") == "half done"
        assert _git_out(repo, "branch", "--list", "modulus/*", "--format=%(refname:short)") == "modulus/main-dead"
    finally:
        _cleanup_worktrees(repo)


def _git_out(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def _killed_run(repo: Path, project_dir: Path, kept: Path):
    """A deployment whose session "s" has a run that was killed with an uncommitted file in its worktree."""
    subprocess.run(["git", "worktree", "add", "-q", "-b", "modulus/main-dead", str(kept)], cwd=repo, check=True)
    (kept / "draft.txt").write_text("half done")
    dep = LiveDeployment("app", project_dir).start()
    old = dep.run_store.create("old", "chat", "go", "s")
    old.data.update(pid=2 ** 22 + 1, worktree={"path": str(kept), "branch": "modulus/main-dead",
                                               "repo_root": str(repo.resolve()), "origin_branch": "main"})
    old.save()
    return dep


def test_unmerged_work_waits_while_the_person_is_on_another_branch(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    flow = "[flow]\nisolation = \"worktree\"\n\n[node.where]\ntype = \"rec\"\ntag = \"where\"\n"
    project_dir = _write_project(tmp_path / "proj", {"main": flow})
    monkeypatch.chdir(project_dir)
    monkeypatch.setenv("MODULUS_CALL_LOG", str(tmp_path / "calls.jsonl"))
    kept = tmp_path / "kept"
    try:
        dep = _killed_run(repo, project_dir, kept)
        subprocess.run(["git", "checkout", "-q", "-b", "dev"], cwd=repo, check=True)
        assert dep.push("chat", "something else", "s").error is None
        assert (kept / "draft.txt").read_text() == "half done"
        subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True)
        assert dep.push("chat", "carry on", "s").error is None
        assert _git_out(repo, "show", "modulus/main-dead:draft.txt") == "half done"
    finally:
        _cleanup_worktrees(repo)


def test_an_isolated_flow_doesnt_start_on_anothers_unmerged_branch(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    record = RunStore(tmp_path, "d").create("r", "chat", "go", "s")
    with _flow_worktree("a", checkpoint=record.checkpoint("a")):
        (Path(WORKSPACE_OVERRIDE.get()) / "rejected.txt").write_text("x")
    with _flow_worktree("b", checkpoint=record.checkpoint("b")):
        assert not (Path(WORKSPACE_OVERRIDE.get()) / "rejected.txt").exists()


def test_leftover_work_that_cant_be_committed_stops_the_request_and_is_kept(tmp_path, monkeypatch):
    """Such as a lock file of the git command that was killed too: unseen work must not reach the checks as old."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    kept = tmp_path / "kept"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "modulus/main-dead", str(kept)], cwd=repo, check=True)
    (kept / "draft.txt").write_text("half done")
    lock = Path(_git_out(kept, "rev-parse", "--absolute-git-dir")) / "index.lock"
    lock.write_text("")
    left = {"path": str(kept), "branch": "modulus/main-dead", "repo_root": str(repo.resolve()),
            "origin_branch": "main", "carried": True}
    record = RunStore(tmp_path, "d").create("r", "chat", "go", "s")
    record.set(worktree=left)
    with pytest.raises(RuntimeError, match="earlier request left"), _flow_worktree("main", record.checkpoint("main")):
        pytest.fail("the request ran")
    assert (kept / "draft.txt").read_text() == "half done"
    assert record.data["worktree"]["path"] == str(kept)
    lock.unlink()
    record.set(worktree=left)
    with _flow_worktree("main", record.checkpoint("main")):
        assert _git_out(kept, "status", "--porcelain") == ""
