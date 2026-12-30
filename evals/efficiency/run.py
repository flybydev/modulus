# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the same tasks cost with Claude Code and with a version of Modulus, on a Claude subscription or key.

    python evals/efficiency/run.py run direct claude                  # plain Claude Code, named "claude" in the table
    python evals/efficiency/run.py run modulus:. new --reps 2         # this checkout, with your home project's settings
    python evals/efficiency/run.py run modulus:../old old java        # another checkout, one task
    python evals/efficiency/run.py show

It calls real models: a round of all tasks costs a few dollars at API prices, or that much of a plan. Each run gets a fresh
copy of the repository at the task's commit, without its history and with few of its tests, and is graded by a check it
never sees. The cost is counted from the transcripts Claude Code keeps, the same way for both, at the first-party prices:
so Modulus has to run on the claude_code provider. Runs on a busy machine fail for lack of time: start few at once.
"""
import argparse
import collections
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
OUT = Path(os.environ.get("EFFICIENCY_OUT") or REPO / ".modulus" / "efficiency")
sys.path.insert(0, str(REPO))
from modulus.core.resources.llm.prices import cost, price_for  # noqa: E402

# The commit most tasks start from. Its history isn't in the copies, or a task could be answered from a later commit
BASE = "57324b4"
MODEL, EFFORT = "claude-opus-5-6", "low"
# The tests a copy keeps: all of them take minutes a run, and only time, not tokens, depends on it
KEEP = {f"test_{name}" for name in (
    "budget", "code", "conventions", "cost", "diagnostics", "editor", "github_pr", "pr_command", "references", "repo_map", "skills")}
FROM_CODE_EVAL = ("bug_duration", "verify_quiet", "multi_file_config_key", "question_safe", "money_negative")
TASKS: dict[str, dict[str, Any]] = {
    "java": {"rev": "6cbc5eb^", "check": "{python} {here}/checks/java.py", "input": (
        "The repo map's Java index (modulus/templates/home/functions/code_tools/repomap.py, _extract_located) misses methods "
        "with no modifier (`int target(int a) { return a; }`, also with the brace on the next line, or generic like `<T> T "
        "target(T a)`), methods with an annotation on the same line, and methods without a body when they're abstract or stand "
        "in an interface. Make it find them at the line they're defined on. Calls such as `target(1);`, `return target(1);` or "
        "`return target(1) {`, and fields such as `int x = target(1);`, must still not be taken for definitions. Update the "
        "tests: one existing test expects abstract methods to be left out, and that's now the other way round.")},
    "pr_escape": {"rev": "404e50f^", "check": "{python} {here}/checks/pr.py", "input": (
        "`modulus pr <n>` without --fix prints PR titles, branch names, check names, states, links, logs and gh's errors as they "
        "came from GitHub, so a value with terminal escape sequences could set the window title, hide text or move the cursor. "
        "Remove escape sequences and other control characters from all of that output, keeping a log's line breaks and tabs. The "
        "command's own red colour for errors stays. Add tests.")},
    "slow_regex": {"rev": "fddca07^", "check": "{python} {here}/checks/regex.py", "input": (
        "The code agent's `search` tool (modulus/templates/home/functions/code_tools/files.py) can hang for minutes: with a "
        "pattern like `^(a+)+$(?<!x)`, which only Python's own matcher takes, a line such as forty a's and an exclamation mark "
        "makes it backtrack nearly forever, and nothing can interrupt it. Make such a search stop after about 10 seconds with a "
        "ValueError that names the file and says to make the pattern simpler. Ordinary searches must find what they do now and "
        "not get noticeably slower. Add tests.")},
    "verify_json": {"check": "{python} {here}/checks/vjson.py", "input": (
        'Add a --json option to `modulus verify`: it prints one JSON object on stdout and nothing else, {"ok": true or false, '
        '"problems": [each problem as one plain string, without colours]}, and exits with status 1 when there are problems and 0 '
        "otherwise. Without the option nothing changes. Add a test and document it in docs/cli.md.")},
    "question_reports": {"expect_contains": ["reports.py", ["chain_above", "circle"]], "input": (
        "When a worker session has a question, how does Modulus decide which session gets it, and what stops it from going round "
        "in a circle? Name the file and the functions. Answer briefly.")},
}


def _git(*args: str, cwd: Path = REPO) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def tasks() -> dict[str, dict[str, Any]]:
    cases = {case["name"]: case for case in tomllib.loads(_git("show", f"{BASE}:evals/code.toml"))["case"]}
    return {**{name: cases[name] for name in FROM_CODE_EVAL}, **TASKS}


def _copy(rev: str, to: Path) -> None:
    names = [name for name in _git("ls-tree", "-r", "--name-only", rev).splitlines()
             if not re.fullmatch(r"tests/test_\w+\.py", name) or Path(name).stem in KEEP]
    tar = subprocess.run(["git", "archive", rev, "--", *names], cwd=REPO, capture_output=True, check=True).stdout
    subprocess.run(["tar", "x", "-C", str(to)], input=tar, check=True)


def usage(run: str) -> dict[str, Any]:
    """A run's calls and cost, from every transcript of a session that ran in its folder. A call is in several lines."""
    calls: dict[str, dict[str, Any]] = {}
    for file in (Path.home() / ".claude" / "projects").glob(f"*-{run}-*/**/*.jsonl"):
        for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
            entry = json.loads(line) if '"usage"' in line else {}
            message = entry.get("message")
            if entry.get("type") != "assistant" or not isinstance(message, dict) or not message.get("usage"):
                continue
            used = message["usage"]
            call = calls.setdefault(message["id"], {"model": message.get("model") or "", "used": used, "output": 0})
            call["output"] = max(call["output"], used.get("output_tokens") or 0)
    total: dict[str, Any] = {"calls": len(calls), "read": 0, "written": 0, "output": 0, "cost": 0.0, "by_model": {}}
    for call in calls.values():
        used, model = call["used"], call["model"]
        read, written = used.get("cache_read_input_tokens") or 0, used.get("cache_creation_input_tokens") or 0
        hour = (used.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
        fresh = used.get("input_tokens") or 0
        dollars = (cost(price_for(model, {}), fresh + read + written - hour, call["output"], read, written - hour) or 0.0) \
            + (cost(price_for(model, {"cache_ttl": "1h"}), hour, 0, 0, hour) or 0.0)
        total["read"] += read
        total["written"] += written
        total["output"] += call["output"]
        total["cost"] += dollars
        total["by_model"][model] = total["by_model"].get(model, 0.0) + dollars
    return total


def _command(arm: str, box: Path, text: str, env: dict[str, str]) -> list[str]:
    if arm == "direct":
        return ["claude", "-p", "--model", MODEL, "--effort", EFFORT, "--output-format", "json", "--setting-sources", "project",
                "--strict-mcp-config", "--permission-mode", "acceptEdits", "--allowedTools", "Bash,Read,Edit,Write,Glob,Grep,Task",
                "--disallowedTools", "WebSearch,WebFetch", "--", text]
    code, home = Path(arm.split(":", 1)[1]).resolve(), box / "home"
    mine = Path(os.environ.get("MODULUS_HOME") or Path.home() / ".modulus")
    home.mkdir()
    shutil.copy(mine / "modulus.toml", home / "modulus.toml")
    for folder in ("agents", "flows", "functions", "prompts"):
        shutil.copytree(code / "modulus" / "templates" / "home" / folder, home / folder)
    env["MODULUS_HOME"] = str(home)
    start = f"import sys; sys.path.insert(0, {str(code)!r}); sys.argv[0] = 'modulus'; from modulus.main import main; main()"
    return [sys.executable, "-c", start, "--project", str(home), "run", "code", "-p", text, "--approvals", "allow",
            "--output-format", "json"]


def run_one(arm: str, name: str, task_name: str, rep: int) -> dict[str, Any]:
    task = tasks()[task_name]
    run = f"eff-{name}-{rep}-{task_name.replace('_', '')}"
    box = OUT / "runs" / run
    work = box / "work"
    work.mkdir(parents=True)        # a run that's there already is an error: give another name
    (box / "tmp").mkdir()
    _copy(task.get("rev", BASE), work)
    for change in task.get("setup", []):
        file = work / change["file"]
        text = file.read_text(encoding="utf-8")
        assert change["old"] in text, f"{task_name}: {change['old']!r} isn't in {change['file']}"
        file.write_text(text.replace(change["old"], change["new"], 1), encoding="utf-8")
    if (REPO / ".venv").is_dir():
        (work / ".venv").symlink_to(REPO / ".venv")
    for args in (["init", "-q", "-b", "main"], ["config", "user.email", "eval@example.com"], ["config", "user.name", "eval"]):
        _git(*args, cwd=work)
    (work / ".git" / "info" / "exclude").write_text(".venv\n")
    _git("add", "-A", cwd=work)
    _git("commit", "-qm", "Start", cwd=work)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "MODULUS", "CODE_", "REX"))}
    # Its own temporary folder names its transcripts, and its own Modulus home keeps its test runs from waiting for others
    env.update(TMPDIR=str(box / "tmp"), MODULUS_HOME=str(box / "locks"),
               CODE_TEST_COMMAND=f"PYTHONPATH=. {sys.executable} -m pytest -q -p no:cacheprovider")
    question = "check" not in task
    asked = task["input"] + ("\n\nCommit your work when it's done." if arm == "direct" and not question else "")
    started = time.monotonic()
    done = subprocess.run(_command(arm, box, asked, env), cwd=work, env=env, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=3600)
    seconds = round(time.monotonic() - started)
    (box / "output.txt").write_text(f"{done.stdout}\n--- stderr\n{done.stderr}", encoding="utf-8")
    if question:
        said = done.stdout.lower()
        passed = all(any(word.lower() in said for word in ([want] if isinstance(want, str) else want))
                     for want in task["expect_contains"])
    else:
        check = task["check"].replace("{python}", sys.executable).replace("{here}", str(HERE)).replace("{eval_dir}", str(HERE.parent))
        passed = subprocess.run(["bash", "-c", check], cwd=work, env={**env, "PYTHONPATH": str(work)}, capture_output=True).returncode == 0
    row = {"name": name, "task": task_name, "rep": rep, "run": run, "passed": passed, "seconds": seconds, **usage(run)}
    with open(OUT / "results.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    return row


def show() -> None:
    rows = [json.loads(line) for line in (OUT / "results.jsonl").read_text(encoding="utf-8").splitlines()]
    cells: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for row in rows:
        cells[row["task"], row["name"]].append(row)
    names, sums = list(dict.fromkeys(row["name"] for row in rows)), collections.Counter()
    print(f"{'mean cost (passed)':24}" + "".join(f"{name:>18}" for name in names))
    for task in dict.fromkeys(row["task"] for row in rows):
        line = f"{task:24}"
        for name in names:
            got, cell = cells.get((task, name)), "-"
            if got:
                mean = statistics.mean(row["cost"] for row in got)
                sums[name] += mean
                cell = f"${mean:.3f} ({sum(row['passed'] for row in got)}/{len(got)})"
            line += f"{cell:>18}"
        print(line)
    print(f"{'total':24}" + "".join(f"${sums[name]:.2f}".rjust(18) for name in names))


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare what the same tasks cost with Claude Code and with Modulus")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run tasks (calls real models)")
    run.add_argument("arm", help="direct, or modulus:<checkout>")
    run.add_argument("name", help="what the results are called")
    run.add_argument("tasks", nargs="*", help="which tasks (default: all)")
    run.add_argument("--reps", type=int, default=1)
    commands.add_parser("show", help="the results so far, as a table")
    args = parser.parse_args()
    if args.command == "show":
        return show()
    if args.arm != "direct" and not args.arm.startswith("modulus:"):
        parser.error("the arm is direct or modulus:<checkout>")
    if unknown := set(args.tasks) - set(tasks()):
        parser.error(f"no such task: {', '.join(sorted(unknown))}. There are {', '.join(tasks())}")
    for rep in range(1, args.reps + 1):
        for name in args.tasks or tasks():
            row = run_one(args.arm, args.name, name, rep)
            print(f"{name} {rep}: {'passed' if row['passed'] else 'FAILED'}, ${row['cost']:.3f}, {row['calls']} calls, {row['seconds']}s", flush=True)


if __name__ == "__main__":
    main()
