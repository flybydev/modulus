"""Steps of the code flow that run without a model."""
import importlib.util
import json
import shlex
import sys
from pathlib import Path

# Modulus loads this file by its path, so its neighbor is loaded the same way
_spec = importlib.util.spec_from_file_location("coder_workspace", Path(__file__).with_name("workspace.py"))
_workspace = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_workspace)
clip, run, workspace = _workspace.clip, _workspace.run, _workspace.workspace


def run_tests(text, ctx):
    """
    Run the tests in the workspace (a function step: no model involved). The output is JSON,
    {"passed", "command", "output"}, so the flow's edges can branch on "passed".
    """
    command = str(ctx.vars.get("TEST_COMMAND") or "").strip()
    if not command:
        has_pytest = importlib.util.find_spec("pytest") is not None
        command = "python -m pytest -q" if has_pytest else "python -m unittest discover -s tests"
    args = shlex.split(command)
    if args[0] in ("python", "python3"):
        args[0] = sys.executable
    result = run(args)
    code, _, output = result.partition("\n")
    # pytest exits with 5 when it finds no tests: nothing failed
    passed = code in ("exit code 0", "exit code 5")
    ctx.log(f"{command}: {'passed' if passed else 'failed'}")
    return json.dumps({"passed": passed, "command": command, "workspace": str(workspace()), "output": clip(output, 4000)})
