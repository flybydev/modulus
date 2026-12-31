# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
An eval's results: their totals, saving them to .modulus/evals/<eval>/<time>.json, gathering the newest of each case to
compare a run with, and the scoreboard of the profiles that ran it.
"""
import json
import time
from collections import Counter
from pathlib import Path
from typing import Any

from modulus.core.resources.llm.prices import money

RESULTS_DIR = Path(".modulus") / "evals"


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
        # Not the terminal's duration(): minutes and two digits of seconds in each row, so that a column compares
        minutes, seconds = divmod(int(r["seconds"]), 60)
        cost = f"${r['cost']:.2f}"
        if r.get("cost_basis"):
            cost = f"at least {cost}" if r["cost_basis"] == "unknown" else f"{cost} (partly assumed)"
        lines.append(f"| {r['profile']} | {r['passed']}/{r['cases']} | {minutes}m {seconds:02d}s | {cost} | "
                     f"{r['workarounds']} | {when} |")
    return "\n".join(lines)
