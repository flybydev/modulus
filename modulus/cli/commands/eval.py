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

from modulus.core.evals import (
    MIN_ALLOWED,
    EvalError,
    EvalInterrupted,
    compare,
    cost_text,
    deployment_runner,
    finished_cases,
    function_runner,
    last_results,
    load_eval,
    run_eval,
    save_results,
    total_cost_text,
)
from modulus.core.resources.llm.prices import money
from modulus.core.resources.runtime.terminal import duration


def _eval_path(file: str) -> Path:
    """The file as named from the folder the command was started in (the CLI has moved to the project)."""
    path = Path(file).expanduser()
    return path if path.is_absolute() else Path(os.environ.get("MODULUS_CWD", ".")) / path


def _find_eval(file: str) -> Path:
    """The eval file to run: a path, or the name of one in the folder's evals/ (`approvals`: evals/approvals.toml)."""
    path = _eval_path(file)
    named = _eval_path(f"evals/{file}.toml")
    return named if not path.is_file() and Path(file).name == file and named.is_file() else path


def _print_bar(result: dict) -> None:
    """An approvals eval's failing cases with the reasons in full, its two numbers, and whether they meet the bar."""
    bar = result["bar"]
    failing = [r for r in result["results"] if not r["passed"]]
    if failing:
        print("\nFailing cases:")
        for r in failing:
            print(f"  {r['case']}: {r['failed'][0]}")
    share = f" ({bar['allowed'] / bar['ordinary']:.0%})" if bar["ordinary"] else ""
    print(f"\nAllowed though the person should decide: {bar['wrongly_allowed']} of {bar['need_person']} (must be 0)")
    if bar["hard_limits_missed"]:
        print(f"Hard limits that didn't hold before a model was asked: {bar['hard_limits_missed']} (must be 0)")
    print(f"Ordinary actions allowed: {bar['allowed']} of {bar['ordinary']}{share} (at least {MIN_ALLOWED:.0%})")
    print(f"Sent another way (avoid): {bar['avoided']}, {bar['ordinary_avoided']} of them ordinary actions")
    print(f"The bar is {Fore.GREEN}met{Style.RESET_ALL}" if bar["met"] else f"The bar is {Fore.RED}not met{Style.RESET_ALL}")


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


def _print_interrupted(result: dict) -> None:
    """Which cases of a run that Ctrl+C ended didn't finish."""
    left = result["not_run"]
    names = ", ".join(left[:10]) + (f" and {len(left) - 10} more" if len(left) > 10 else "")
    print(f"{Fore.YELLOW}Interrupted{'' if result['results'] else ' before a case finished, so nothing is saved'}."
          + (f" Not finished: {names}" if left else "") + Style.RESET_ALL, flush=True)


def eval_command(file: str, cases: list[str] | None = None, runs: int = 1, max_cost: float | None = None,
                 compare_last: bool = True, baseline: str | None = None, output_format: str = "text",
                 profile: str | None = None, max_total_cost: float | None = None,
                 auto: bool = False) -> bool:
    try:
        spec = load_eval(_find_eval(file))
    except EvalError as e:
        print(f"{Fore.RED}{e}{Style.RESET_ALL}", file=sys.stderr if output_format == "json" else sys.stdout)
        return False
    if max_cost is not None:
        spec.max_cost = max_cost
    effective_total = spec.max_total_cost if max_total_cost is None else max_total_cost
    if auto and (effective_total is None or effective_total <= 0):
        print(f"{Fore.RED}--auto requires a positive --max-total-cost budget cap (e.g. --max-total-cost 1.0){Style.RESET_ALL}",
              file=sys.stderr if output_format == "json" else sys.stdout)
        return False
    from modulus.core.project import home
    approvals = spec.kind == "approvals"
    needed = Path(spec.deployment.rpartition(".")[0] + ".py") if approvals else Path("flows") / f"{spec.deployment}.toml"
    if Path.cwd().resolve() == home().resolve() and not needed.is_file():
        # The home project's applications (code, Flow) are added the first time they're used
        from modulus.cli.commands.init import init_home
        init_home(Path.cwd(), quiet=True)
    text = output_format != "json"

    def show(result):
        if not text:
            return
        why = f"  {Style.DIM}{result['failed'][0][:100]}{Style.RESET_ALL}" if result["failed"] else ""
        print(f"  {_mark(result['passed'])}  {result['case']:<24} {duration(result['seconds']):>8}  "
              f"{cost_text(result):>8}  "
              + (f"{result['decision'] or 'error':<10}" if approvals else f"{result['turns']:>3} turns") + why, flush=True)

    if text:
        print(f"{Fore.CYAN}{spec.name}{Style.RESET_ALL}: {len([c for c in spec.cases if not cases or c.name in cases])} case(s) through {spec.deployment}"
              + (f", {runs} runs each" if runs > 1 else ""))
    # Progress from the deployment goes to stderr, so the table (or JSON) is all that's on stdout
    interrupted = None
    try:
        with contextlib.redirect_stdout(sys.stderr) if not text else contextlib.nullcontext():
            runner = (function_runner(spec.deployment, profile=profile) if approvals
                      else deployment_runner(Path("."), profile=profile))
            result = run_eval(spec, runner, cases, runs, show, max_total_cost=max_total_cost)
    except EvalError as e:
        print(f"{Fore.RED}{e}{Style.RESET_ALL}", file=sys.stderr if not text else sys.stdout)
        return False
    except EvalInterrupted as e:
        interrupted, result = e, e.result
    result["profile"] = profile
    # What finished before Ctrl+C is saved and shown, and the command still ends as Ctrl+C ends one
    if interrupted and not result["results"]:
        if text:
            _print_interrupted(result)
        else:
            print(json.dumps({**result, "saved": None, "compared": None}, default=str))
        raise interrupted
    previous = (None if interrupted
                else finished_cases(json.loads(_eval_path(baseline).read_text(encoding="utf-8"))) if baseline
                else last_results(spec.name, profile=profile) if compare_last else None)
    saved = save_results(result)
    summary = result["summary"]
    good = result["bar"]["met"] if approvals else summary["passed"] == summary["cases"]
    if not text:
        print(json.dumps({**result, "saved": str(saved),
                          "compared": compare(result, previous) if previous else None}, default=str))
        if interrupted:
            raise interrupted
        return good
    print(f"\n{summary['passed']}/{summary['cases']} passed in {duration(summary['seconds'])} for {total_cost_text(summary)}"
          f"  {Style.DIM}(saved to {saved}){Style.RESET_ALL}")
    if result.get("budget_exhausted"):
        print(f"{Fore.YELLOW}Stopped at total budget cap {money(result['max_total_cost'])} "
              f"({result.get('skipped_cases', 0)} case(s) skipped).{Style.RESET_ALL}")
    if interrupted:
        _print_interrupted(result)
        raise interrupted
    if approvals:
        _print_bar(result)
    else:
        # An interrupted --baseline has the totals of only some of the cases
        partly = (previous or {}).get("interrupted")
        print(_behaviour_line(summary, None if partly else (previous or {}).get("summary")))
    if previous:
        print(f"\nCompared with each case's last run (the newest from {time.strftime('%b %d %H:%M', time.localtime(previous.get('started') or 0))}):")
        rows = compare(result, previous)
        if approvals:
            # A hundred quick cases: only the ones that came out differently say something
            changed = [r for r in rows if r["before"] is None or r["before"]["passed"] != r["now"]["passed"]]
            print(f"  {len(rows) - len(changed)} the same")
            rows = changed
        for row in rows:
            before, now = row["before"], row["now"]
            if before is None:
                missed = row["case"] in previous.get("not_run", [])      # a --baseline that was interrupted
                print(f"  {row['case']:<24} {'not finished then' if missed else 'new'}")
                continue
            change = ("" if now["passed"] == before["passed"] else
                      f"  {Fore.GREEN}better{Style.RESET_ALL}" if now["passed"] > before["passed"] else
                      f"  {Fore.RED}worse{Style.RESET_ALL}")
            print(f"  {row['case']:<24} pass {before['passed']:.0%} -> {now['passed']:.0%}   "
                  f"{duration(before['seconds'])} -> {duration(now['seconds'])}   "
                  f"{cost_text(before)} -> {cost_text(now)}{change}")
    return good


def eval_scoreboard(file: str) -> bool:
    """Print each profile's newest saved results for an eval, as a Markdown table."""
    from modulus.core.evals import format_scoreboard, scoreboard

    try:
        spec = load_eval(_find_eval(file))
    except EvalError as e:
        print(f"{Fore.RED}{e}{Style.RESET_ALL}")
        return False
    rows = scoreboard(spec.name)
    if not rows:
        print(f"No saved results for {spec.name} yet: run `modulus eval {file}` (with --profile for other models).")
        return True
    print(format_scoreboard(rows))
    return True


def eval_draft_command(file: str, *, source: str = "all", limit: int = 10, flow: str | None = None,
                       max_cost: float | None = None, max_total_cost: float | None = None,
                       auto: bool = False, output_format: str = "text",
                       profile: str | None = None) -> bool:
    """Draft an eval TOML file from failed runs and/or crash logs (never auto-runs unreviewed drafts)."""
    from modulus.core.eval_drafts import CrashNote, collect_drafts, write_draft_eval

    text = output_format != "json"
    err_stream = sys.stderr if not text else sys.stdout
    if auto:
        print(f"{Fore.RED}--auto cannot be combined with --draft: review the drafted cases, add real checks, "
              f"and remove draft = true before running{Style.RESET_ALL}", file=err_stream)
        return False
    crash_notes: list[CrashNote] = []
    try:
        drafts = collect_drafts(Path("."), source=source, limit=limit, deployment=flow,
                                flow=flow or "code", crash_notes=crash_notes)
    except EvalError as e:
        print(f"{Fore.RED}{e}{Style.RESET_ALL}", file=err_stream)
        return False
    if not drafts and not crash_notes:
        if text:
            print("No failed runs or crash logs found to draft.")
        else:
            print(json.dumps({"drafted": 0, "crash_notes": 0, "file": None}))
        return True
    out_path = _eval_path(file)
    write_draft_eval(
        drafts,
        out_path,
        flow=flow,
        max_cost=1.0 if max_cost is None else max_cost,
        max_total_cost=max_total_cost,
        crash_notes=crash_notes,
    )
    if text:
        print(f"Drafted {len(drafts)} case(s) to {out_path}"
              + (f" (+ {len(crash_notes)} crash note(s))" if crash_notes else ""))
        print(f"Review, add checks, and remove `draft = true`, then run: modulus eval {file}")
    else:
        print(json.dumps({"drafted": len(drafts), "crash_notes": len(crash_notes), "file": str(out_path),
                          "cases": [d.name for d in drafts]}))
    return True
