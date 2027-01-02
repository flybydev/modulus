# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Allow rules for actions that need approval: how a rule matches a command, and which rules the log of decisions
suggests, because the person said yes to the same thing each time. Suggesting is all this does: a rule is only saved
when the person chooses it.
"""
from __future__ import annotations

import fnmatch
import os
import re
import time
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from modulus.core.resources.human import PERSON

# A rule is suggested after this many approvals, in this many sessions or on this many days
MIN_APPROVALS = 3
MIN_SPREAD = 2

# The programs that can run or change anything: a rule that names one and not what it runs or changes is broad (`broad`).
# This is the only such list: auto mode, the choices of a question and the suggestions all go by it
_INTERPRETERS = re.compile(r"python[\d.]*|node|ruby|perl|php|lua|Rscript|osascript|[gmn]?awk|source|(?:ba|z|da|k|c|tc|fi)?sh")
# Programs that run the command after them, with their one-letter options that take a value
_WRAPPERS = {"sudo": "ugCDRThprtU", "doas": "uC", "env": "uCSP", "xargs": "nILPsEdaJRS", "timeout": "sk", "nice": "n",
             "time": "of", "stdbuf": "ioe", "exec": "a", "eval": "", "nohup": "", "setsid": "", "command": "", "builtin": "",
             "npx": "pc", "uvx": "p", "bunx": "", "caffeinate": "tw", "busybox": "", "parallel": "jSaNLnI", "watch": "n",
             "ionice": "cnpPu", "chronic": "", "unbuffer": "", "strace": "opesPEuaSXIbO", "arch": "e", "entr": "",
             "gtimeout": "sk", "taskset": "p", "flock": "wE", "chroot": "ugG"}
# Of these, the ones that take a word of their own before the command (a file, a folder, processors)
_WORD_FIRST = {"taskset", "flock", "chroot"}
# Tools that do many things, with their subcommands that run a script of the project or any program
_SCRIPTS = {"run", "run-script"}
_TOOLS: dict[str, set[str]] = {
    "git": set(), "gh": set(), "rex": set(), "modulus": set(), "cargo": {"run"}, "go": {"run"}, "deno": {"run", "eval"},
    "npm": {*_SCRIPTS, "exec", "x"}, "pnpm": {*_SCRIPTS, "exec", "dlx"}, "yarn": {*_SCRIPTS, "exec", "dlx"},
    "bun": {*_SCRIPTS, "x"}, "uv": {"run"}, "poetry": {"run"}, "pdm": {"run"}, "hatch": {"run"}, "pipenv": {"run"},
    "pipx": {"run"}, "conda": {"run"}, "docker": {"run", "exec"}, "podman": {"run", "exec"}, "kubectl": {"run", "exec"}}
_BUILDERS = {"make", "gmake", "just"}
# Programs that change the files they're given, with how many arguments it takes to say which (a mode comes before the file)
_CHANGERS = {"rm": 1, "rmdir": 1, "unlink": 1, "shred": 1, "truncate": 1, "mv": 1, "cp": 1, "ln": 1, "dd": 1, "tee": 1,
             "rsync": 1, "install": 1, "find": 1, "sed": 2, "chmod": 2, "chown": 2, "chgrp": 2}
# Options with their value in the next word, for the programs above
_WITH_VALUE = {"-C", "-c", "-f", "-p", "-w", "-W", "-X", "-r", "-I", "--git-dir", "--work-tree", "--require", "--import", "--with",
               "--with-requirements", "--python", "--extra", "--group", "--directory", "--project", "--package", "--env-file",
               "--index", "--cwd", "--prefix", "--workspace", "--filter"}
_PATTERN = re.compile(r"[*?\[]")
_SETTING = re.compile(r"[A-Za-z_]\w*=")


def _named(words: list[str], values: Collection[str] = frozenset(_WITH_VALUE)) -> list[str]:
    """The words from the first that isn't an option, an option's value or a NAME=value setting."""
    while words:
        if words[0] == "--":
            return words[1:]
        if words[0].startswith("-"):
            words = words[2 if words[0] in values else 1:]
        elif _SETTING.match(words[0]):
            words = words[1:]
        else:
            break
    return words


def _says(words: list[str]) -> bool:
    """Whether the first word says what is meant. The start of a name does (`test*`), a `*` or a letter before one doesn't."""
    return bool(words) and (not (found := _PATTERN.search(words[0])) or found.start() >= 3)


def broad(rule: str) -> str:
    """
    Why an allow rule is broad, or "": it names a program that can run or change anything, and not what. `python3`,
    `git *`, `rm -rf` and `npm run` are; `python3 scripts/build.py`, `git push`, `rm -rf build` and `npm run test` aren't.
    It goes by what the rule names, never by an action. Rules for folders, sites and panes aren't about programs.
    """
    words = rule.split()
    while words and _SETTING.match(words[0]):
        if _PATTERN.search(words[0]):
            return "its pattern covers any command after a setting"    # a `*` goes over spaces too
        words = words[1:]
    if not words:
        return ""
    if _PATTERN.match(words[0]):
        return "its pattern covers programs that can run or change anything"
    if words[0] == "ssh":
        host, _, remote = " ".join(words[1:]).partition(": ")
        if not host or host.startswith(("-", "*", "?", "[")):
            return "it covers any command on any host"
        return broad(remote)
    name, rest = os.path.basename(words[0]), words[1:]
    if found := _PATTERN.search(name):
        known = [*_WRAPPERS, *_TOOLS, *_BUILDERS, *_CHANGERS, "python", "python3", "node", "ruby", "perl", "bash", "sh", "zsh"]
        start = name[:found.start()]
        if not start or _INTERPRETERS.fullmatch(start) or any(fnmatch.fnmatchcase(program, name) for program in known):
            return "its pattern covers programs that can run or change anything"
        return ""
    if _INTERPRETERS.fullmatch(name):
        return "" if _names_code(name, rest) else f"`{name}` runs any code"
    if name in _WRAPPERS:
        words = _named(rest, {f"-{letter}" for letter in _WRAPPERS[name]} | _WITH_VALUE - {"-c", "-r", "-f", "-w", "-X"} | {
            "--user", "--unset", "--chdir", "--signal", "--kill-after", "--adjustment", "--max-args", "--max-procs", "--jobs", "--interval"})
        if name in _WORD_FIRST or name in ("timeout", "gtimeout") and words and re.fullmatch(r"[\d.]+[smhd]?", words[0]):
            words = _named(words[1:])
        # What comes after `parallel :::` is run too
        return broad(" ".join(words)) if words and not words[0].startswith(":::") else f"`{name}` runs any command"
    if name in _BUILDERS:
        return "" if _says(_named(rest)) else f"`{name}` runs any of the project's targets"
    if name in _TOOLS:
        words = _named(rest)
        if not _says(words):
            return f"it covers all that `{name}` can do"
        if words[0] not in _TOOLS[name]:
            return ""
        runs = f"{name} {words[0]}"
        given = _named(words[1:])
        if not _says(given):
            return f"`{runs}` runs anything"
        # A script of the project's can have a program's name
        return "" if words[0] in _SCRIPTS and _SCRIPTS <= _TOOLS[name] else broad(" ".join(given))
    if name in _CHANGERS:
        files = [word for word in rest if not word.startswith("-")]
        return "" if len(files) >= _CHANGERS[name] and all(map(_says, ([f] for f in files))) else (
            f"`{name}` changes any file" if name != "find" else "`find` can delete files and run any command")
    return ""


def _names_code(program: str, args: list[str]) -> bool:
    """Whether an interpreter's arguments in a rule say which script, module or code it runs."""
    for i, arg in enumerate(args):
        if re.fullmatch(r"-\w*[cem]", arg) or arg in ("--eval", "--command"):
            return bool(args[i + 1:]) and not _PATTERN.search(args[i + 1])
        if arg == "-":
            return False
    words = _named(args)
    # Awk's first argument is its program. A pattern in a script's name (`scripts/*`) doesn't say which script
    return bool(words) and not _PATTERN.search(words[0].removesuffix("*") if "." in words[0][-4:] else words[0])


def matches(command: str, pattern: str) -> bool:
    """
    Whether a rule covers a command. A pattern without * matches the command and the command with more arguments;
    * matches anything. A pattern names the program by its last path part (`check.sh` covers `scripts/check.sh`,
    `./check.sh`), unless it has a path itself, which matches as written.
    """
    command, pattern = " ".join(command.split()), " ".join(pattern.split())
    head, _, rest = command.partition(" ")
    if "/" in head and "/" not in pattern.split(" ")[0]:
        command = os.path.basename(head) + (" " + rest if rest else "")
    if "*" in pattern or "?" in pattern:
        return fnmatch.fnmatchcase(command, pattern)
    return command == pattern or command.startswith(pattern + " ")


def matches_pane(key: str, written: str, pattern: str) -> bool:
    """
    Whether a rule covers a terminal pane's `key`, which has its ID, or `written`, the same with the label the agent used
    ("": it used the ID). A pattern for labels (`rex:send b*`) isn't about the ID that a label leads to.
    """
    if not written:
        return matches(key, pattern)
    return matches(written, pattern) or ("block:" in pattern and matches(key, pattern))


@dataclass
class Suggestion:
    """A rule the person's answers suggest."""
    pattern: str
    count: int = 0
    # The one workspace (its path) it was allowed in, or None when there were several: the rule is for everywhere
    workspace: str | None = None
    sessions: set[str] = field(default_factory=set)
    days: set[str] = field(default_factory=set)

    @property
    def where(self) -> str | None:
        """The workspace as a person knows it: its folder's name."""
        return Path(self.workspace).name if self.workspace else None

    @property
    def spread(self) -> str:
        """`in 2 sessions`, or `on 2 days` when that's what there is."""
        n, what = (len(self.sessions), "session") if len(self.sessions) >= MIN_SPREAD else (len(self.days), "day")
        return f"{'in' if what == 'session' else 'on'} {n} {what}{'' if n == 1 else 's'}"

    def to_dict(self) -> dict[str, Any]:
        return {"pattern": self.pattern, "count": self.count, "sessions": len(self.sessions), "days": len(self.days),
                "workspace": self.workspace}


def _day(at: Any) -> str | None:
    """The day of a logged time, or None for one that isn't a time."""
    try:
        return time.strftime("%Y-%m-%d", time.localtime(float(at)))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def suggestions(decisions: Iterable[dict[str, Any]],
                covered: Callable[[str, str | None], bool] = lambda pattern, workspace: False) -> list[Suggestion]:
    """
    The rules a log of decisions suggests, the most used first: what the person allowed at least MIN_APPROVALS times,
    in MIN_SPREAD sessions or on as many days, and nobody declined. Yeses to hard limits and to destructive actions
    don't count, nor do those that can't be saved, nor one that isn't known to be the person's own (`answered_by`: a
    coordinator's, or a line from before the log said). A no counts whoever gave it: a rule would allow without a
    question what someone with a reason refused, and without a suggestion they're only asked again. `covered(pattern, workspace)` says a saved rule allows it already.
    A workspace is its whole path.
    """
    found: dict[str, Suggestion] = {}
    where: dict[str, set[str]] = {}
    declined: set[str] = set()
    for line in decisions:
        person = line.get("person")
        keys = line.get("keys")
        # What a rule or a mode let through (`by`) is nobody's answer
        if not person or line.get("by") or not isinstance(keys, list):
            continue
        # A cut or scrubbed key doesn't say what was allowed
        keys = {k for k in keys if isinstance(k, str) and k and "<redacted>" not in k and not k.endswith("...")}
        if not str(person).startswith("yes") or line.get("outcome") != "allowed":
            declined |= keys
            continue
        if line.get("hard_limit") or line.get("destructive") or not line.get("lasting") or line.get("answered_by") != PERSON:
            continue
        workspace, day = str(line.get("workspace") or ""), _day(line.get("at"))
        if not os.path.isabs(workspace) or day is None:
            continue
        for key in keys:
            if broad(key):
                continue
            item = found.setdefault(key, Suggestion(key))
            item.count += 1
            if line.get("session"):
                item.sessions.add(str(line["session"]))
            item.days.add(day)
            where.setdefault(key, set()).add(workspace)
    result = []
    for key, item in found.items():
        if key in declined or item.count < MIN_APPROVALS or max(len(item.sessions), len(item.days)) < MIN_SPREAD:
            continue
        item.workspace = next(iter(where[key])) if len(where[key]) == 1 else None
        if not covered(key, item.workspace):
            result.append(item)
    return sorted(result, key=lambda s: (-s.count, s.pattern))


def covered_by(file: Path) -> Callable[[str, str | None], bool]:
    """
    Whether the rules in a permissions.toml cover a pattern, for `suggestions` where the workspace isn't open: its
    [workspace."<root>"] rules count for a pattern from that workspace.
    """
    import tomlkit
    try:
        data = tomlkit.parse(file.read_text(encoding="utf-8")).unwrap() if file.is_file() else {}
    except Exception:
        data = {}
    scoped = data.get("workspace")
    scoped = scoped if isinstance(scoped, dict) else {}

    def covered(pattern: str, workspace: str | None) -> bool:
        tables = [data, scoped.get(workspace) if workspace else None]
        return any(rule == pattern or matches(pattern, str(rule))
                   for table in tables if isinstance(table, dict) for rule in table.get("allow") or [])
    return covered
