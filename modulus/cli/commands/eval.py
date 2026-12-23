# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus eval`: run an eval file's cases through a deployment and compare with the last run (see modulus.core.evals)."""
import contextlib
import json
import os
import sys
import time
from pathlib import Path

from colorama import Fore, Style

from modulus.core.evals import EvalError, compare, deployment_runner, last_results, load_eval, run_eval, save_results
from modulus.core.resources.llm.prices import money
from modulus.core.resources.runtime.terminal import duration


def _eval_path(file: str) -> Path:
    """The file as named from the folder the command was started in (the CLI has moved to the project)."""
    path = Path(file).expanduser()
    return path if path.is_absolute() else Path(os.environ.get("MODULUS_CWD", ".")) / path


def _mark(passed: bool) -> str:
    return f"{Fore.GREEN}pass{Style.RESET_ALL}" if passed else f"{Fore.RED}FAIL{Style.RESET_ALL}"


def _behaviour_line(now: dict, before: dict | None) -> str:
    """The commands run, denied, and the workarounds among them (see `modulus insights`), with the last run's."""
    def counts(summary: dict) -> str:
        found = ", ".join(f"{name} {n}" for name, n in (summary.get("patterns") or {}).items()) or "no workarounds"
        return f"{summary.get('commands', 0)} commands, {summary.get('denied', 0)} denied, {found}"
    line = f"How: {counts(now)}"
    if before and "commands" in before:
        line += f"  {Style.DIM}(last run: {counts(before)}){Style.RESET_ALL}"
    return line


def eval_command(file: str, cases: list[str] | None = None, runs: int = 1, max_cost: float | None = None,
                 compare_last: bool = True, baseline: str | None = None, output_format: str = "text",
                 profile: str | None = None) -> bool:
    try:
        spec = load_eval(_eval_path(file))
    except EvalError as e:
        print(f"{Fore.RED}{e}{Style.RESET_ALL}")
        return False
    if max_cost is not None:
        spec.max_cost = max_cost
    from modulus.core.project import home
    if Path.cwd().resolve() == home().resolve() and not (Path("flows") / f"{spec.deployment}.toml").is_file():
        # The home project's applications (code, Flow) are added the first time they're used
        from modulus.cli.commands.init import init_home
        init_home(Path.cwd(), quiet=True)
    text = output_format != "json"

    def show(result):
        if not text:
            return
        why = f"  {Style.DIM}{result['failed'][0][:100]}{Style.RESET_ALL}" if result["failed"] else ""
        print(f"  {_mark(result['passed'])}  {result['case']:<24} {duration(result['seconds']):>8}  "
              f"{money(result['cost']):>8}  {result['turns']:>3} turns{why}", flush=True)

    if text:
        print(f"{Fore.CYAN}{spec.name}{Style.RESET_ALL}: {len([c for c in spec.cases if not cases or c.name in cases])} case(s) through {spec.deployment}"
              + (f", {runs} runs each" if runs > 1 else ""))
    # Progress from the deployment goes to stderr, so the table (or JSON) is all that's on stdout
    try:
        with contextlib.redirect_stdout(sys.stderr) if not text else contextlib.nullcontext():
            result = run_eval(spec, deployment_runner(Path("."), profile=profile), cases, runs, show)
        result["profile"] = profile
    except EvalError as e:
        print(f"{Fore.RED}{e}{Style.RESET_ALL}", file=sys.stderr if not text else sys.stdout)
        return False
    previous = (json.loads(_eval_path(baseline).read_text(encoding="utf-8")) if baseline
                else last_results(spec.name, profile=profile) if compare_last else None)
    saved = save_results(result)
    summary = result["summary"]
    if not text:
        print(json.dumps({**result, "saved": str(saved),
                          "compared": compare(result, previous) if previous else None}, default=str))
        return summary["passed"] == summary["cases"]
    print(f"\n{summary['passed']}/{summary['cases']} passed in {duration(summary['seconds'])} for {money(summary['cost'])}"
          f"  {Style.DIM}(saved to {saved}){Style.RESET_ALL}")
    print(_behaviour_line(summary, (previous or {}).get("summary")))
    if previous:
        print(f"\nCompared with each case's last run (the newest from {time.strftime('%b %d %H:%M', time.localtime(previous.get('started') or 0))}):")
        for row in compare(result, previous):
            before, now = row["before"], row["now"]
            if before is None:
                print(f"  {row['case']:<24} new")
                continue
            change = ("" if now["passed"] == before["passed"] else
                      f"  {Fore.GREEN}better{Style.RESET_ALL}" if now["passed"] > before["passed"] else
                      f"  {Fore.RED}worse{Style.RESET_ALL}")
            print(f"  {row['case']:<24} pass {before['passed']:.0%} -> {now['passed']:.0%}   "
                  f"{duration(before['seconds'])} -> {duration(now['seconds'])}   "
                  f"{money(before['cost'])} -> {money(now['cost'])}{change}")
    return summary["passed"] == summary["cases"]


def eval_scoreboard(file: str) -> bool:
    """Print each profile's newest saved results for an eval, as a Markdown table."""
    from modulus.core.evals import format_scoreboard, scoreboard

    try:
        spec = load_eval(_eval_path(file))
    except EvalError as e:
        print(f"{Fore.RED}{e}{Style.RESET_ALL}")
        return False
    rows = scoreboard(spec.name)
    if not rows:
        print(f"No saved results for {spec.name} yet: run `modulus eval {file}` (with --profile for other models).")
        return True
    print(format_scoreboard(rows))
    return True
