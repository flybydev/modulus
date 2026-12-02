"""Steps of the code flow that run without a model: the tests, before and after the change."""
import importlib.util
import json
import re
import shlex
import sys
from pathlib import Path

# Modulus loads this file by its path, so its neighbor is loaded the same way
_spec = importlib.util.spec_from_file_location("coder_workspace", Path(__file__).with_name("workspace.py"))
_workspace = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_workspace)
clip, run, workspace = _workspace.clip, _workspace.run, _workspace.workspace

# How each test runner names a failing test: pytest's summary ("FAILED tests/x.py::test_y - ..."),
# unittest's headers ("FAIL: test_y (test_x.Case.test_y)")
FAILED = [re.compile(r"^(?:FAILED|ERROR) (\S+)", re.M), re.compile(r"^(?:FAIL|ERROR): (\S+ \([^)]*\))", re.M)]
BASELINE_LINE = "Failing before the change:"


def _run_tests(ctx):
    command = str(ctx.vars.get("TEST_COMMAND") or "").strip()
    if not command:
        has_pytest = importlib.util.find_spec("pytest") is not None
        command = "python -m pytest -q" if has_pytest else "python -m unittest discover -s tests"
    args = shlex.split(command)
    if args[0] in ("python", "python3"):
        args[0] = sys.executable
    code, _, output = run(args).partition("\n")
    failing = sorted({m for pattern in FAILED for m in pattern.findall(output)})
    # pytest exits with 5 when it finds no tests: nothing failed
    passed = code in ("exit code 0", "exit code 5")
    if not passed and not failing:
        failing = ["(the test command failed: see its output)"]
    return command, passed, failing, output


def baseline(text, ctx):
    """
    Run the tests before anything changes (the first step of the flow), so the tests after the
    change can tell what this change broke from what was already broken. Its output, a note of
    what's failing, reaches the planner next to the request.
    """
    command, passed, failing, _ = _run_tests(ctx)
    ctx.log(f"before the change: {'all tests pass' if passed else f'{len(failing)} failing'}")
    if passed:
        return f"The tests pass before any change (`{command}`)."
    return f"{BASELINE_LINE} (`{command}`)\n" + "\n".join(f"- {name}" for name in failing)


def run_tests(text, ctx):
    """
    Run the tests after the coder's change. The output is JSON for the flow's edges to branch on:
    "passed" is true when nothing fails that wasn't already failing before the change (see baseline),
    so a bug the request isn't about doesn't hold every request back. "fixed" and "still_failing"
    tell the reviewer about the tests that were failing before.
    """
    command, _, failing, output = _run_tests(ctx)
    before_text = ctx.outputs.get("baseline", "")
    before = {line[2:].strip() for line in before_text.split(BASELINE_LINE, 1)[-1].splitlines()
              if line.startswith("- ")} if BASELINE_LINE in before_text else set()
    new = [name for name in failing if name not in before]
    result = {
        "passed": not new,
        "command": command,
        "new_failures": new,
        "still_failing": [name for name in failing if name in before],
        "fixed": sorted(before - set(failing)),
        "output": clip(output, 4000),
    }
    ctx.log(f"{command}: {'no new failures' if not new else f'{len(new)} new failure(s)'}")
    return json.dumps(result)
