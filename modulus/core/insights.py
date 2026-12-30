# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What agents did in past sessions, counted, so the code agent's prompts and tools can be tuned by
measurement instead of by impression.

Sessions are read from the conversations agents keep on disk (`persist = true`:
`.modulus/memory/conversations/<memory>/<agent or shared>/<session>-<hash>.json`), whose turns list
every tool call with its arguments and result. A command is matched against PATTERNS: the
workarounds an agent reaches for when it doesn't use a built-in way (`nohup ... &` and `sleep`
instead of a background command with a wake-up, `| tail` instead of reading saved output). The same
Report is used by `modulus eval` to score how a case was done, not only whether it passed.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Any

from modulus.core.allow_rules import Suggestion

# Where a command word can start: the beginning, after a separator, or inside a quoted remote command
_START = r"(?:^|[;&|(\n'\"]|\b(?:then|do|else)\b)\s*"

# name: (regex over the command, what to use instead)
PATTERNS: dict[str, tuple[str, str]] = {
    "nohup": (_START + r"nohup\b",
              "run_command(background=true, notify=true) keeps it running with an id, a log and a wake-up"),
    "background with &": (r"(?<![&>|<])&(?![&>])\s*(?:$|[;)\n'\"])",
                          "run_command(background=true) instead of a shell `&`"),
    "sleep": (_START + r"sleep\s+\d",
              "end the reply after starting a background command with notify=true, or schedule_wakeup"),
    "head/tail pipe": (r"\|\s*(?:head|tail)\b", "long output is saved to a file the agent can read in parts"),
    "tail of a file": (r"(?:^|[;&(\n'\"])\s*tail\s", "read_process for a background command's output, or read_file with offset"),
    "cut": (r"\bcut\s+-[cdf]", "long output is saved to a file the agent can read in parts"),
    "ssh": (r"(?:^|[;&|(\n\s'\"])ssh\s", "a host in modulus.toml, with its own approvals"),
    "copy to a host": (r"\b(?:rsync|scp)\b", "a host's code sync"),
    "script written by heredoc": (r"\bcat\s*>\s*\S+\s*<<", "edit_file or multi_edit, which need no approval"),
    "python -c or script": (r"\bpython3?\s+(?:-c\b|-\s*<<|/tmp/)", "edit tools for edits; run_tests for checks"),
}
_COMPILED = {name: re.compile(regex, re.MULTILINE) for name, (regex, _) in PATTERNS.items()}
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")

# Pipes that only trim output, dropped when asking whether a command was run again
_TRIM = re.compile(r"\s*\|\s*(?:head|tail|cut|grep|sort|uniq|wc)\b[^|;&]*$")
_VERIFY = re.compile(r"\b(?:pytest|ruff|pyright|mypy|tsc|eslint|jest|vitest|cargo\s+(?:test|check|clippy|build)|"
                     r"go\s+(?:test|vet|build)|npm\s+(?:test|run\s+(?:test|lint|build|check))|make\s+(?:test|check)|"
                     r"scripts/check\.sh|node\s+--check)\b")
_LOOK = re.compile(r"^(?:grep|egrep|rg|ag|find|ls|cat|head|tail|sed\s+-n|wc|tree|file|stat|git\s+(?:log|show|"
                   r"status|diff|grep|blame|ls-files))\b")
NAVIGATION = {"search", "read_file", "list_files", "outline", "repo_map", "definition", "references"}
TOOL_KINDS = {
    "navigation": {*NAVIGATION, "find_files"},
    "verification": {"run_tests", "check"},
    "edits": {"edit_file", "multi_edit", "write_file", "undo", "rewind"},
    "planning": {"todo_write", "load_skill", "remember", "recall", "note", "notes", "ask_user", "schedule_wakeup"},
    "git and merging": {"merge_to_origin", "update_branch", "commit"},
}


# Why a tool call failed, from the start of its error: the first that matches names the cause
ERROR_CAUSES: list[tuple[str, str]] = [
    ("the classifier said to avoid it", r"the model that checks actions advises against this"),
    ("needed approval, no one to give it", r"needs a person's approval, and no one can approve"),
    ("left a question for the person, who was away", r"The question is waiting for them"),
    ("edit without reading the file first", r"with read_file before changing it"),
    ("file changed since it was read", r"changed since you read it"),
    ("edit text not found or not unique", r"didn't apply|isn't in |appears \d+ times|no match for old"),
    ("arguments of the wrong shape", r"invalid arguments|start each item with|one item in progress"),
    ("tool not loaded or unknown", r"unknown tool|isn't loaded yet"),
    ("outside the workspace", r"outside the workspace"),
    ("file or target missing", r"doesn't exist|not found|No such file"),
    ("the person said no", r"didn't run it|declined|didn't allow|said: no"),
    ("no one to ask", r"no one can answer"),
    ("timed out or stopped", r"timed out|stopped after"),
    ("blocked or rate-limited", r"blocked|rate limit|CAPTCHA|HTTP 4\d\d|HTTP 5\d\d"),
]
_ERROR_CAUSES = [(name, re.compile(regex)) for name, regex in ERROR_CAUSES]


# How a call's result starts when the classifier had the agent look for another way (code_tools.avoiding.ADVISED)
AVOIDED = re.compile(r"(?:Error: )?not done: the model that checks actions advises against this")
# How many of the commands that followed one are kept, to look them up
MOST_WORKAROUNDS = 5


def error_cause(result: str) -> str:
    """The cause of a failed tool call (ERROR_CAUSES), or "other"."""
    head = result[:300]
    return next((name for name, regex in _ERROR_CAUSES if regex.search(head)), "other")


def command_kind(command: str) -> str:
    """What a shell command was for: verification, navigation, git and merging, or running commands."""
    if _VERIFY.search(command):
        return "verification"
    parts = [p.strip() for p in re.split(r"&&|\|\||;|\n|\|", command) if p.strip()]
    parts = [re.sub(r"^cd\s+\S+$", "", p) for p in parts]
    parts = [p for p in parts if p]
    if parts and all(_LOOK.match(re.sub(r"^(?:\w+=\S+\s+)+", "", p)) for p in parts):
        return "navigation"
    if parts and parts[0].startswith("git "):
        return "git and merging"
    return "running commands"


def tool_kind(name: str, arguments: dict[str, Any] | None = None) -> str:
    """The activity a tool call belongs to, for where the cost went."""
    if name == "run_command":
        return command_kind(str((arguments or {}).get("command") or ""))
    for kind, names in TOOL_KINDS.items():
        if name in names:
            return kind
    return "other tools"


def command_patterns(command: str) -> list[str]:
    """The PATTERNS a shell command matches, in PATTERNS' order."""
    return [name for name, regex in _COMPILED.items() if regex.search(command)]


def _example(command: str, pattern: str) -> str:
    """The part of a command around where it matches a pattern, on one line."""
    match = _COMPILED[pattern].search(command)
    if match is None:
        return ""
    start = max(0, match.start() - 60)
    text = " ".join(command[start:match.end() + 100].split())
    return ("..." if start else "") + text[:160]


@dataclass
class Report:
    """Tool calls and the workarounds among them, over any number of turns and sessions."""
    sessions: int = 0
    turns: int = 0
    commands: int = 0
    errors: int = 0
    denied: int = 0
    images_read: int = 0
    # Failed tool calls by cause (error_cause), with an example of each
    error_causes: Counter = field(default_factory=Counter)
    error_examples: dict[str, str] = field(default_factory=dict)
    # Commands run again in the same request, the same apart from a trimming pipe: the first output wasn't enough
    reruns: int = 0
    # Where model calls' cost went, from run traces: kind -> [turns, dollars] (see add_runs)
    spend: dict[str, list[float]] = field(default_factory=dict)
    # Their tokens, split the same way: kind -> [new input, input read from the provider's cache, output]
    tokens: dict[str, list[float]] = field(default_factory=dict)
    # Model calls that were priced, unpriced (tokens but no cost, as on a subscription), without_tokens (failed,
    # stopped, or from an older run), and turns that carried_on a call (see _count_call)
    calls: Counter = field(default_factory=Counter)
    # New input by the kind of tool whose result the call carried: kind -> [calls, new input] (see _count_carried)
    carried: dict[str, list[float]] = field(default_factory=dict)
    # Calls left out of the tokens, as nothing was recorded of their cache (see _without_cache_data)
    no_cache_data: int = 0
    # The run with the most new tokens: (new input and output, its id, when it started)
    largest_run: tuple[float, str, float] = (0.0, "", 0.0)
    runs: int = 0
    # The provider's prompt cache by model: [prompt tokens, read from the cache], and its misses by cause
    # (see add_runs): cause -> [misses, prompt tokens sent again]
    cache: dict[str, list[int]] = field(default_factory=dict)
    cache_misses: dict[str, list[int]] = field(default_factory=dict)
    # Where the time went, from run traces (0.42 and later): seconds in model calls, in each kind of tool call,
    # and waiting for the person's answers
    seconds: dict[str, float] = field(default_factory=dict)
    # How long requests took to start, by the route they took (see _startup): one entry per run
    startup: dict[str, list[dict[str, float]]] = field(default_factory=dict)
    tools: Counter = field(default_factory=Counter)
    patterns: Counter = field(default_factory=Counter)
    examples: dict[str, str] = field(default_factory=dict)
    # Decisions on actions that needed approval, by what happened (see add_decisions)
    approvals: Counter = field(default_factory=Counter)
    # The sessions with a logged decision: how many questions each put to the person
    asked_by_session: Counter = field(default_factory=Counter)
    # Calls the classifier said to avoid after which the agent did something else, and the last few: what was refused, and
    # what followed it
    went_another_way: int = 0
    workarounds: list[dict[str, str]] = field(default_factory=list)
    # Allow rules the decisions suggest (allow_rules.suggestions)
    suggested_rules: list[Suggestion] = field(default_factory=list)

    def add_decisions(self, decisions: list[dict[str, Any]]) -> None:
        """
        Count the lines of the decisions log (see load_decisions). The classifier and the person agree when it said
        ask and they didn't say yes: a no, or an answer in their own words ("other", which declines the action too).
        Any yes is a disagreement. A classifier that gave no usable answer ("none") is counted apart, not in the rate.
        A question left for a person who was away ("pending") is a decision once they answer it, in a line of its own
        with the same question id. An action the agent was sent another way for ("avoided") is no decision: only its
        second try is, once someone answered it. The rate leaves out every `avoid`, also one that became a question at
        once, as the classifier didn't say what the person should.
        """
        left = {str(line.get("question")) for line in decisions if line.get("outcome") == "pending"}
        answered = {str(line.get("question")) for line in decisions if line.get("outcome") != "pending"}
        self.approvals["pending"] += len(left)
        self.approvals["pending_unanswered"] += len(left - answered)
        for line in decisions:
            classifier = line.get("classifier")
            said = classifier.get("answer") if isinstance(classifier, dict) else None
            # A question that waited has two lines: the first counts. One that's "waiting" is judged again when it's answered
            if said == "avoid" and line.get("outcome") != "waiting" and (
                    line.get("outcome") == "pending" or not line.get("question")):
                self.approvals["avoided_again" if line.get("again") else "avoided"] += 1
            if line.get("outcome") == "pending":
                continue
            if line.get("outcome") == "avoided":
                self.approvals["sent_another_way"] += 1
                continue
            if line.get("outcome") == "waiting":
                # Asked somewhere an answer comes later: the decision is logged again, with the answer, when it does
                self.approvals["waiting"] += 1
                continue
            if line.get("scope"):
                # Decided once, by the @scope of the person's request: each use of it is logged
                self.approvals["scope_allowed"] += 1
                continue
            if (by := line.get("by")) in ("rule", "mode"):
                # Nobody decided on it then: a saved rule or the mode `allow` let it through
                self.approvals[f"{by}_allowed"] += 1
                continue
            person, session = line.get("person"), line.get("session")
            self.approvals["decisions"] += 1
            if session:
                self.asked_by_session[str(session)] += 1 if person else 0
            if said == "allow" and not person and line.get("outcome") == "allowed":
                self.approvals["classifier_allowed"] += 1
                if line.get("unattended"):
                    self.approvals["classifier_allowed_unattended"] += 1
            if said == "none":
                self.approvals["classifier_no_answer"] += 1
            if not person:
                continue
            self.approvals["asked_person"] += 1
            if line.get("hard_limit"):
                self.approvals["hard_limits"] += 1
            if person == "other":
                self.approvals["person_other"] += 1
            if said in ("allow", "ask"):
                self.approvals["both_answered"] += 1
                self.approvals["agreed"] += (said == "allow") == str(person).startswith("yes")

    def _approvals(self) -> dict[str, Any]:
        names = ("decisions", "classifier_allowed", "classifier_allowed_unattended", "classifier_no_answer",
                 "asked_person", "hard_limits", "person_other", "both_answered", "agreed", "waiting", "pending",
                 "pending_unanswered", "scope_allowed", "rule_allowed", "mode_allowed", "avoided", "sent_another_way",
                 "avoided_again")
        both, sessions = self.approvals["both_answered"], len(self.asked_by_session)
        return {**{name: self.approvals[name] for name in names},
                "agreement": round(self.approvals["agreed"] / both, 3) if both else None,
                "sessions": sessions,
                "questions_per_session": round(sum(self.asked_by_session.values()) / sessions, 2) if sessions else None,
                "suggested_rules": [rule.to_dict() for rule in self.suggested_rules]}

    def approvals_summary(self) -> str:
        """The decisions as text, "" when there are none."""
        a = self._approvals()
        if not any(a[name] for name in ("decisions", "waiting", "pending", "scope_allowed", "rule_allowed", "mode_allowed",
                                        "avoided")):
            return ""
        lines = ["Approvals (every project's, from the home project's log):",
                 f"  {a['decisions']} decisions: the classifier allowed {a['classifier_allowed']} without asking, "
                 f"{a['asked_person']} reached the person ({a['hard_limits']} of them hard limits)"]
        if a["classifier_allowed_unattended"]:
            lines.append(f"  {a['classifier_allowed_unattended']} of those the classifier allowed were in automatic turns, "
                         "with nobody watching")
        if a["both_answered"]:
            lines.append(f"  Where the classifier and the person both answered, they agreed on {a['agreed']} of "
                         f"{a['both_answered']} ({100 * a['agreement']:.0f}%; a yes to what it wouldn't allow is a "
                         "disagreement, a no or an answer in the person's own words isn't)")
        if a["classifier_no_answer"]:
            lines.append(f"  The classifier gave no usable answer {a['classifier_no_answer']} times (not in the rate)")
        if a["sessions"]:
            lines.append(f"  {a['questions_per_session']:g} questions per session, over {a['sessions']} sessions with "
                         "a decision")
        if a["waiting"]:
            lines.append(f"  {a['waiting']} questions were left waiting for an answer from elsewhere (not in the decisions)")
        if a["pending"]:
            lines.append(f"  {a['pending']} questions waited for the person to be back, {a['pending_unanswered']} of them "
                         "without an answer so far (not in the decisions)")
        if a["avoided"]:
            lines.append(f"  {a['avoided']} times the classifier said to avoid an action: {a['sent_another_way']} times "
                         f"the agent was told to find another way, and {a['avoided_again']} times it tried the same again, "
                         "which asks the person (not in the rate)")
        if a["scope_allowed"]:
            lines.append(f"  {a['scope_allowed']} actions went ahead under a request's @scope (not in the decisions)")
        if a["rule_allowed"] or a["mode_allowed"]:
            lines.append(f"  {a['rule_allowed']} actions went ahead by a saved rule and {a['mode_allowed']} by the mode "
                         "allow (not in the decisions)")
        if self.suggested_rules:
            lines.append("  Allowed each time, so an allow rule would save the questions:")
            lines += [f"    {rule.pattern}   {rule.count} times, {rule.spread}, "
                      f"{f'all in {rule.where}' if rule.where else 'in several workspaces'}"
                      for rule in self.suggested_rules]
        return "\n".join(lines)

    def add_tools(self, calls: list[dict[str, Any]]) -> None:
        for call in calls:
            name = str(call.get("name") or "")
            arguments = call.get("arguments") or {}
            result = str(call.get("result") or "")
            self.tools[name] += 1
            if call.get("is_error"):
                self.errors += 1
                cause = error_cause(result)
                self.error_causes[cause] += 1
                self.error_examples.setdefault(cause, f"{name}: {_one_line(result)[:110]}")
            if result.startswith("not run") or "denied" in result[:200].lower():
                self.denied += 1
            if name == "read_file" and str(arguments.get("path", "")).lower().endswith(IMAGE_SUFFIXES):
                self.images_read += 1
            if name == "run_command":
                self.commands += 1
                command = str(arguments.get("command") or "")
                if arguments.get("background"):
                    self.patterns["background=true"] += 1
                for pattern in command_patterns(command):
                    self.patterns[pattern] += 1
                    if pattern not in self.examples:
                        self.examples[pattern] = _example(command, pattern)
            # A helper's own calls, when they were recorded with the call that started it
            nested = call.get("calls")
            if isinstance(nested, list):
                self.add_tools(nested)

    def add_turns(self, turns: list[dict[str, Any]]) -> None:
        for turn in turns:
            self.turns += 1
            self.add_tools(turn.get("tools") or [])
            self._count_reruns(turn.get("tools") or [])
            self._count_workarounds(turn.get("tools") or [])
            for helper in turn.get("helpers") or []:
                self.add_tools(helper.get("calls") or [])
                self._count_reruns(helper.get("calls") or [])
                self._count_workarounds(helper.get("calls") or [])

    def _count_reruns(self, calls: list[dict[str, Any]]) -> None:
        seen: set[str] = set()
        for call in calls:
            if call.get("name") != "run_command":
                continue
            arguments = call.get("arguments") or {}
            command = _TRIM.sub("", str(arguments.get("command") or "").strip()) if isinstance(arguments, dict) else ""
            if not command:
                continue
            if command in seen:
                self.reruns += 1
            seen.add(command)

    def _count_workarounds(self, calls: list[dict[str, Any]]) -> None:
        """
        What one agent did right after a call it was told to avoid, past looking and planning. Only a person can tell
        whether that got around the advice or followed it.
        """
        for at, call in enumerate(calls):
            if not AVOIDED.match(str(call.get("result") or "")):
                continue
            refused = _call_text(call)
            after = next((text for later in calls[at + 1:] if _acts(later) and (text := _call_text(later))), "")
            if after and after != refused:
                self.went_another_way += 1
                self.workarounds = [*self.workarounds, {"avoided": refused, "then": after}][-MOST_WORKAROUNDS:]

    def add_runs(self, records: list[dict[str, Any]]) -> None:
        """
        Where the usage went: each model call's cost and tokens from the runs' traces, split evenly over the kinds of
        the tool calls it made (a call that made none wrote an answer).
        """
        for record in records:
            self.runs += 1
            before = self._new_tokens()
            if (began := _startup(record)) is not None:
                self.startup.setdefault(began[0], []).append(began[1])
            for step in _steps(record.get("trace")):
                self._count_cache(step)
                self._count_time(step)
                self._count_carried(step)
                calls = step.get("tool_calls") or []
                own = {id(t) for t in _with_prompt(step)}
                for turn in step.get("turns") or []:
                    if not isinstance(turn, dict):
                        continue
                    dollars = float(turn.get("cost") or 0)
                    repeated = bool(turn.get("input_tokens")) and id(turn) not in own
                    unknown = not repeated and _without_cache_data(turn)
                    self.no_cache_data += unknown
                    used = [0, 0, 0] if repeated or unknown else _tokens(turn)
                    self._count_call(turn, repeated)
                    kinds = _kinds(turn, calls) or ["answers"]
                    for kind in kinds:
                        entry = self.spend.setdefault(kind, [0.0, 0.0])
                        entry[0] += 1 / len(kinds)
                        entry[1] += dollars / len(kinds)
                        split = self.tokens.setdefault(kind, [0.0, 0.0, 0.0])
                        for k, n in enumerate(used):
                            split[k] += n / len(kinds)
            self.largest_run = max(self.largest_run, (self._new_tokens() - before, str(record.get("id") or "?"),
                                                      float(record.get("started") or record.get("updated") or 0)))

    def _count_carried(self, step: dict[str, Any]) -> None:
        """
        Each model call's new input, split evenly over the kinds of the tool calls since the call before it, whose results
        it was the first to carry. Turns without a prompt of their own (failed, or only carrying on a call) pass theirs on.
        """
        calls, own = step.get("tool_calls") or [], {id(t) for t in _with_prompt(step)}
        first, kinds = True, []
        for turn in step.get("turns") or []:
            if not isinstance(turn, dict):
                continue
            if id(turn) in own:
                if not _without_cache_data(turn):
                    kinds = [FIRST_CALL] if first else kinds or [NO_RESULT]
                    for kind in kinds:
                        entry = self.carried.setdefault(kind, [0.0, 0.0])
                        entry[0] += 1 / len(kinds)
                        entry[1] += _tokens(turn)[0] / len(kinds)
                first, kinds = False, []
            kinds += _kinds(turn, calls)

    def _new_tokens(self) -> float:
        return sum(new + output for new, _, output in self.tokens.values())

    def _dominant_run(self) -> dict[str, Any] | None:
        """The run that holds more than DOMINANT of the new tokens, if one does."""
        (tokens, run, started), total = self.largest_run, self._new_tokens()
        if not total or tokens / total <= DOMINANT:
            return None
        return {"id": run, "share": round(tokens / total, 3),
                "date": time.strftime("%Y-%m-%d", time.localtime(started)) if started else None}

    def _count_call(self, turn: dict[str, Any], repeated: bool) -> None:
        # A turn that only carries on a call, through Claude Code, has no prompt of its own, or repeats the call's
        if repeated or turn.get("input_tokens") == 0:
            self.calls["carried_on"] += 1
            return
        counted = turn.get("input_tokens") is not None or turn.get("output_tokens") is not None
        if not counted:
            self.calls["without_tokens"] += 1
        if turn.get("cost"):
            self.calls["priced"] += 1
        elif counted:
            self.calls["unpriced"] += 1

    def to_dict(self) -> dict[str, Any]:
        per = {name: round(100 * n / self.commands, 1) for name, n in self.patterns.items()} if self.commands else {}
        return {"sessions": self.sessions, "turns": self.turns, "commands": self.commands, "errors": self.errors,
                "error_causes": dict(self.error_causes.most_common()), "reruns": self.reruns, "runs": self.runs,
                "cache": {m: {"prompt_tokens": p, "cached_tokens": c} for m, (p, c) in self.cache.items()},
                "cache_misses": {k: {"calls": n, "tokens": t} for k, (n, t) in self.cache_misses.items()},
                "seconds": {k: round(v, 1) for k, v in self.seconds.items()},
                "startup": {route: {"runs": len(runs), **_medians(runs)} for route, runs in self.startup.items()},
                "spend": {kind: {"turns": round(t, 1), "cost": round(c, 4),
                                 **{name: round(n) for name, n in zip(TOKEN_KINDS, self.tokens[kind])}}
                          for kind, (t, c) in self._spend_order()},
                "spend_calls": {name: self.calls[name] for name in ("priced", "unpriced", "without_tokens", "carried_on")},
                "new_input_by_result": {kind: {"calls": round(n, 1), "new_input_tokens": round(new)}
                                        for kind, (n, new) in self._carried_order()},
                "calls_without_cache_data": self.no_cache_data, "dominant_run": self._dominant_run(),
                "denied": self.denied, "images_read": self.images_read, "tools": dict(self.tools.most_common()),
                "patterns": dict(self.patterns.most_common()), "per_100_commands": per,
                "examples": self.examples, "went_another_way": self.went_another_way, "workarounds": self.workarounds,
                "approvals": self._approvals()}

    def summary(self) -> str:
        sessions = f"{self.sessions} session{'' if self.sessions == 1 else 's'}"
        lines = [f"{sessions}, {self.turns} requests, {sum(self.tools.values())} tool calls, "
                 f"{self.commands} commands ({self.errors} errors, {self.denied} denied; {self.reruns} commands run "
                 "again in the same request with only a trimming pipe changed)"]
        if self.seconds:
            total_s = sum(self.seconds.values())
            lines.append("")
            lines.append(f"Where the time went ({total_s / 60:.0f} minutes; tool calls side by side each count, and a "
                         "helper's time is also in the call that started it):")
            for kind, secs in sorted(self.seconds.items(), key=lambda item: -item[1]):
                lines.append(f"  {kind:<26} {100 * secs / total_s if total_s else 0:5.1f}%  {secs / 60:7.1f} min")
        if self.startup:
            lines.append("")
            lines.append("How long requests took to start, by route (medians, in seconds; the worktree is part of the "
                         "time to the route agent's first model call):")
            lines.append(f"  {'route':<8} {'runs':>5} {'first model call':>17} {'route agent':>12} {'worktree':>9} "
                         f"{'tidying':>8} {'snapshot':>9}")
            for route, runs in sorted(self.startup.items()):
                m = _medians(runs)
                tidy = f"{m['tidy']:.2f}" if "tidy" in m else "-"
                lines.append(f"  {route:<8} {len(runs):>5} {m['first_model_call']:>17.2f} {m['route_agent']:>12.2f} "
                             f"{m['worktree']:>9.2f} {tidy:>8} {m['snapshot']:>9.2f}")
        if self.cache:
            lines.append("")
            lines.append("Prompt cache (the share of prompt tokens read from it, which cost about a tenth):")
            for model, (prompt, cached) in sorted(self.cache.items(), key=lambda item: -item[1][0]):
                lines.append(f"  {model:<36} {100 * cached / prompt if prompt else 0:5.1f}% of {prompt / 1e6:.1f}M tokens")
            for cause, (n, tokens) in sorted(self.cache_misses.items(), key=lambda item: -item[1][1]):
                lines.append(f"  missed: {cause:<44} {n:>4} calls, {tokens / 1e6:6.2f}M tokens sent again")
        if self.error_causes:
            lines.append("")
            lines.append("Why tool calls failed:")
            for cause, n in self.error_causes.most_common():
                lines.append(f"  {cause:<36} {n:>5}   e.g. {self.error_examples.get(cause, '')}")
        if self.spend:
            lines += ["", *self._spend_lines()]
        if approvals := self.approvals_summary():
            lines += ["", approvals]
        if self.went_another_way:
            lines += ["", f"After the classifier said to avoid an action, the agent went on with another one "
                          f"{self.went_another_way} times in this project's sessions. The last of them, to see whether it got "
                          "around the advice:"]
            lines += [f"  {_one_line(w['avoided'])[:100]}\n    -> {_one_line(w['then'])[:100]}" for w in self.workarounds]
        if self.tools:
            lines.append("")
            lines.append("Tools: " + ", ".join(f"{name} {n}" for name, n in self.tools.most_common(12)))
            # All of them: that one is hardly used is what to look for
            lines.append("Navigation: " + ", ".join(f"{name} {self.tools[name]}" for name in sorted(
                NAVIGATION, key=lambda name: (-self.tools[name], name))))
        lines.append("")
        lines.append("Workarounds (per 100 commands), and what to use instead:")
        shown = [(name, n) for name, n in self.patterns.most_common() if name in PATTERNS]
        if not shown:
            lines.append("  none")
        for name, n in shown:
            share = 100 * n / self.commands if self.commands else 0
            lines.append(f"  {name:<26} {n:>5}  {share:5.1f}   {PATTERNS[name][1]}")
            if self.examples.get(name):
                lines.append(f"  {'':<26}        e.g. {self.examples[name]}")
        lines.append(f"\nBuilt-in ways used: background=true {self.patterns['background=true']}, "
                     f"images read {self.images_read}")
        return "\n".join(lines)


    def _count_time(self, step: dict[str, Any]) -> None:
        calls = [c for c in step.get("tool_calls") or [] if isinstance(c, dict) and c.get("elapsed") is not None]
        if not calls:
            return
        add = lambda kind, value: self.seconds.__setitem__(kind, self.seconds.get(kind, 0.0) + max(0.0, value))  # noqa: E731
        add("model calls", sum(float(t.get("elapsed") or 0) for t in step.get("turns") or [] if isinstance(t, dict)))
        for call in calls:
            waited = float(call.get("waited") or 0)
            add("waiting for the person", waited)
            add(tool_kind(str(call.get("name") or ""), _arguments(call)), float(call["elapsed"]) - waited)

    def _count_cache(self, step: dict[str, Any]) -> None:
        """
        How much of each model call's prompt came from the provider's cache, and why a call read little of it when
        the call before had written it: the cache expired in a long gap, the tools or system prompt changed, another
        model answered, or the history was rewritten (compaction). Models whose calls never read the cache are left out.
        Turns that only carry on a call are too: they have no prompt of their own, or repeat the call's usage (runs
        through Claude Code from before 0.63).
        """
        turns = _with_prompt(step)
        if not any(t.get("cached_input_tokens") for t in turns):
            return
        model = str(step.get("model") or "?")
        totals = self.cache.setdefault(model, [0, 0])
        for k, turn in enumerate(turns):
            prompt, cached = int(turn.get("input_tokens") or 0), int(turn.get("cached_input_tokens") or 0)
            totals[0] += prompt
            totals[1] += cached
            if k == 0:
                continue
            before = turns[k - 1]
            if cached >= 0.5 * int(before.get("input_tokens") or 0):
                continue
            cause = _miss_cause(before, turn)
            entry = self.cache_misses.setdefault(cause, [0, 0])
            entry[0] += 1
            entry[1] += prompt - cached

    def _share_of(self, kind: str) -> float:
        """What a kind's share is measured in: dollars, or new tokens (all but cached input) once a call had no price."""
        new, _, output = self.tokens[kind]
        return new + output if self.calls["unpriced"] else self.spend[kind][1]

    def _carried_order(self) -> list[tuple[str, list[float]]]:
        return sorted(self.carried.items(), key=lambda item: -item[1][1])

    def _spend_order(self) -> list[tuple[str, list[float]]]:
        return sorted(self.spend.items(), key=lambda item: (-self._share_of(item[0]), -item[1][1]))

    def _spend_lines(self) -> list[str]:
        priced, unpriced = self.calls["priced"], self.calls["unpriced"]
        dollars = f"${sum(c for _, c in self.spend.values()):.2f}"
        split = "is split over the tools it called"
        by_tokens = "shares are of new input and output, as cached input costs far less"
        if priced and unpriced:
            lines = [f"Where the model calls' usage went ({self.runs} runs, {dollars} for the {priced} calls with a price, "
                     f"{unpriced} calls had none; {by_tokens}; a call's usage {split}):"]
        elif unpriced:
            lines = [f"Where the model calls' tokens went ({self.runs} runs, no call had a price; {by_tokens}; a call's "
                     f"usage {split}):"]
        elif priced:
            lines = [f"Where the model calls' cost went ({self.runs} runs, {dollars}; a call's cost {split}):"]
        else:
            lines = [f"What the model calls were for ({self.runs} runs, without prices or token counts):"]
        cost = f" {'cost':>10}" if priced else ""
        lines.append(f"  {'':<26} {'share':>6}{cost} {'new input':>10} {'cached':>8} {'output':>8} {'calls':>7}")
        total = sum(self._share_of(kind) for kind in self.spend)
        for kind, (turns, spent) in self._spend_order():
            share = f"{100 * self._share_of(kind) / total:.1f}%" if total else "-"
            cost = f" {f'${spent:.2f}' if spent else '-':>10}" if priced else ""
            new, cached, output = (_short(n) for n in self.tokens[kind])
            lines.append(f"  {kind:<26} {share:>6}{cost} {new:>10} {cached:>8} {output:>8} {turns:>7.0f}")
        if more := self.calls["carried_on"]:
            lines.append(f"  {more} of the turns under calls only carry on a call (through Claude Code): its tokens are counted "
                         "once, most of its output under answers")
        if missing := self.calls["without_tokens"]:
            lines.append(f"  {missing} calls have no token counts (failed, stopped, or from an older run) and aren't in the "
                         "tokens")
        if self.no_cache_data:
            lines.append(f"  {self.no_cache_data} calls from before 0.42 aren't in the tokens: nothing was recorded of their "
                         "cache, so all their input would count as new")
        if run := self._dominant_run():
            lines.append(f"  One run holds {100 * run['share']:.0f}% of the new input and output: {run['id']}"
                         + (f" ({run['date']})" if run["date"] else ""))
        if total := sum(new for _, new in self.carried.values()):
            lines += ["", "Where the new input came from (by the tool whose result a call was the first to carry; the table above "
                          "goes by the tool the call used. What a missed cache sent again is in it too):",
                      f"  {'':<26} {'share':>6} {'new input':>10} {'calls':>7}"]
            lines += [f"  {kind:<26} {f'{100 * new / total:.1f}%':>6} {_short(new):>10} {n:>7.0f}"
                      for kind, (n, new) in self._carried_order()]
        return lines


# A call's tokens as Report.tokens keeps them apart
TOKEN_KINDS = ("new_input_tokens", "cached_input_tokens", "output_tokens")
# What a call's new input is counted under when it carried no tool's result (Report.carried)
FIRST_CALL = "first call of a step"
NO_RESULT = "no tool result"
# The share of the new tokens above which one run is named, as it can mislead about all the others
DOMINANT = 0.25


def _tokens(turn: dict[str, Any]) -> list[int]:
    """A turn's TOKEN_KINDS: its `input_tokens` are the whole prompt, on every backend. 0 for what wasn't recorded."""
    prompt, cached, output = (int(turn.get(k) or 0) for k in ("input_tokens", "cached_input_tokens", "output_tokens"))
    return [max(0, prompt - cached), cached, output]


def _before_042(turn: dict[str, Any]) -> bool:
    """Whether a turn is from a run before 0.42, which didn't record when each call started."""
    return not turn.get("at")


def _without_cache_data(turn: dict[str, Any]) -> bool:
    """
    Whether a call has tokens but its run, from before 0.42, recorded nothing of the cache. In a newer run, that's a
    provider without a cache: all its input is new.
    """
    return (bool(turn.get("input_tokens")) and _before_042(turn)
            and turn.get("cached_input_tokens") is None and turn.get("cache_write_tokens") is None)


def _kinds(turn: dict[str, Any], calls: list[Any]) -> list[str]:
    """The kind of each tool call a turn made, of its step's `calls`."""
    picked = [calls[i] for i in turn.get("calls") or [] if isinstance(i, int) and 0 <= i < len(calls)]
    return [tool_kind(str(c.get("name") or ""), _arguments(c)) for c in picked if isinstance(c, dict)]


def _with_prompt(step: dict[str, Any]) -> list[dict[str, Any]]:
    """A step's turns with a prompt of their own, without those that repeat the usage of the one before."""
    turns = [t for t in step.get("turns") or [] if isinstance(t, dict) and t.get("input_tokens")]
    usage = [[t.get(k) for k in ("input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens")]
             for t in turns]
    return [t for k, t in enumerate(turns) if k == 0 or usage[k] != usage[k - 1]]


def _short(n: float) -> str:
    """A token count in a few characters: 950, 12.3k, 4.5M."""
    if n < 999.5:
        return f"{n:.0f}"
    return f"{n / 1e3:.1f}k" if n < 999_950 else f"{n / 1e6:.1f}M"


# How long a provider keeps a prompt cache entry without use (Anthropic's default; Gemini's implicit cache is similar)
CACHE_LIFETIME = 300


def _miss_cause(before: dict[str, Any], turn: dict[str, Any]) -> str:
    """Why a model call read little of the cache the call before it wrote (see Report._count_cache)."""
    if turn.get("served_by") or before.get("served_by"):
        return "another model answered (a fallback)"
    if int(turn.get("input_tokens") or 0) < 0.8 * int(before.get("input_tokens") or 0):
        return "the history was rewritten (compaction)"
    if turn.get("prompt") and before.get("prompt") and turn["prompt"] != before["prompt"]:
        return "the tools or system prompt changed"
    if _before_042(turn) or _before_042(before):
        return "unknown (a run from before 0.42)"
    gap = float(turn["at"]) - float(before["at"]) - float(before.get("elapsed") or 0)
    return "the cache expired (a gap over 5 minutes)" if gap > CACHE_LIFETIME else "unexplained"


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _arguments(call: dict[str, Any]) -> dict[str, Any]:
    arguments = call.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return {}
    return arguments if isinstance(arguments, dict) else {}


def _acts(call: dict[str, Any]) -> bool:
    """Whether a tool call may do what an earlier one was to: not one that looks around, plans or runs the checks."""
    name = str(call.get("name") or "")
    return tool_kind(name, _arguments(call)) not in ("navigation", "planning", "verification")


def _call_text(call: dict[str, Any]) -> str:
    """A tool call as one text: a command by itself, any other call as its tool's name with the arguments that matter."""
    arguments = {k: v for k, v in _arguments(call).items() if k != "purpose"}
    if call.get("name") == "run_command":
        return str(arguments.get("command") or "").strip()
    return f"{call.get('name') or ''} {json.dumps(arguments, ensure_ascii=False)}"


def _startup(record: dict[str, Any]) -> tuple[str, dict[str, float]] | None:
    """
    The route a run took and how long it took to start, in seconds from when it was sent: to its first model call (the
    triage agent's, unless a prefix picked the route), to the first one of the agent the route leads to, and how much
    of that was making its worktree. Tidying up after earlier flows was part of that until 0.60; since then it goes on in
    the background and isn't timed. None for a run without a route or from before the worktree was timed.
    """
    took, started = record.get("worktree_seconds"), record.get("started")
    steps = _routed(record.get("trace"))
    if not isinstance(took, dict) or not started or steps is None:
        return None
    at = next(i for i, step in enumerate(steps) if step.get("step") == "route")
    try:
        route = json.loads(steps[at].get("output") or "")["route"]
    except (ValueError, KeyError, TypeError):
        return None

    def calls(some: list[dict[str, Any]]) -> list[float]:
        return [float(t["at"]) - float(started) for step in _steps(some) for t in step["turns"]
                if isinstance(t, dict) and t.get("at")]
    every, own = calls(steps), calls(steps[at + 1:])
    if not own:
        return None
    return str(route), {"first_model_call": min(every), "route_agent": min(own),
                        "worktree": float(took.get("total") or 0),
                        **({"tidy": float(took["tidy"])} if took.get("tidy") is not None else {}),
                        "snapshot": float(took.get("snapshot") or 0)}


def _routed(trace: Any) -> list[dict[str, Any]] | None:
    """The steps of the flow in a run's trace that has a step named "route" (the coding flow), or None."""
    if isinstance(trace, dict):
        trace = list(trace.values())
    elif isinstance(trace, list) and any(isinstance(s, dict) and s.get("step") == "route" for s in trace):
        return [s for s in trace if isinstance(s, dict)]
    for item in trace if isinstance(trace, list) else []:
        if isinstance(item, (dict, list)) and (found := _routed(item)) is not None:
            return found
    return None


def _medians(runs: list[dict[str, float]]) -> dict[str, float]:
    """The median of each figure, over the runs that have it."""
    keys = dict.fromkeys(key for run in runs for key in run)
    return {key: round(median(run[key] for run in runs if key in run), 3) for key in keys}


def _steps(trace: Any) -> list[dict[str, Any]]:
    """Every step in a run's trace with model turns, subflows' steps included."""
    found: list[dict[str, Any]] = []
    stack = [trace]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if isinstance(item.get("turns"), list):
                found.append(item)
            stack.extend(v for k, v in item.items() if k not in ("turns", "tool_calls"))
        elif isinstance(item, list):
            stack.extend(item)
    return found


def _in_range(since_days: float | None, until_days: float | None) -> Callable[[float], bool]:
    """Whether a time is at most `since_days` and at least `until_days` ago (None: no limit)."""
    now = time.time()
    first = now - since_days * 86400 if since_days is not None else float("-inf")
    last = now - until_days * 86400 if until_days is not None else float("inf")
    return lambda at: first <= at <= last


def load_runs(project: Path, since_days: float | None = None, until_days: float | None = None) -> list[dict[str, Any]]:
    """The project's saved runs (`.modulus/runs/<deployment>/<id>.json`), for where their cost went."""
    root = Path(project) / ".modulus" / "runs"
    in_range = _in_range(since_days, until_days)
    found = []
    for file in root.glob("*/*.json") if root.is_dir() else []:
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if not in_range(float(data.get("updated") or data.get("started") or 0)):
            continue
        found.append(data)
    return found


def decision_logs(home: Path) -> list[Path]:
    """
    The home project's logs of approvals, which the code agent's decision_log.py writes: the decisions, then what went
    ahead by a saved rule or the mode `allow` (the older file first). The decisions may hold such lines (`by`) too, from
    before they had a file of their own.
    """
    return [home / ".modulus" / name for name in ("approvals.jsonl", "allowed.1.jsonl", "allowed.jsonl")]


def load_decisions(file: Path, since_days: float | None = None, session: str | None = None,
                   tail: int | None = None, until_days: float | None = None) -> list[dict[str, Any]]:
    """
    The approval decisions logged in `file` (one JSON object per line), optionally only recent ones, one session's
    (by prefix), or those in its last `tail` bytes. A line that can't be read is skipped, and a missing file holds none.
    """
    in_range = _in_range(since_days, until_days)
    try:
        with file.open("rb") as log:
            start = max(0, log.seek(0, os.SEEK_END) - tail) if tail is not None else 0
            log.seek(start)
            data = log.read() if tail is None else log.read(tail)
        if start:
            data = data.partition(b"\n")[2]    # the first line was cut
        # Not splitlines: an action's text may hold other line breaks (U+2028), which JSON leaves as they are
        lines = data.decode("utf-8", errors="replace").split("\n")
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("at"), (int, float)) or "outcome" not in data:
            continue
        if not in_range(data["at"]):
            continue
        if session and not str(data.get("session") or "").startswith(session):
            continue
        found.append(data)
    return found


@dataclass
class Session:
    session_id: str
    path: Path
    turns: list[dict[str, Any]]

    @property
    def last_at(self) -> float:
        return max((float(t.get("at") or 0) for t in self.turns), default=0.0)


def load_sessions(project: Path, since_days: float | None = None, session: str | None = None,
                  until_days: float | None = None) -> list[Session]:
    """
    The project's saved conversations, newest first, optionally only those last active in a range of days or one
    session (by prefix).
    """
    root = Path(project) / ".modulus" / "memory" / "conversations"
    found: list[Session] = []
    in_range = _in_range(since_days, until_days)
    for file in root.glob("*/*/*.json") if root.is_dir() else []:
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("turns"), list):
            continue
        sid = str(data.get("session_id") or file.stem.rsplit("-", 1)[0])
        if session and not sid.startswith(session):
            continue
        item = Session(sid, file, [t for t in data["turns"] if isinstance(t, dict)])
        if not in_range(item.last_at):
            continue
        found.append(item)
    return sorted(found, key=lambda s: s.last_at, reverse=True)


def report_for(sessions: list[Session]) -> Report:
    report = Report()
    for item in sessions:
        report.sessions += 1
        report.add_turns(item.turns)
    return report
