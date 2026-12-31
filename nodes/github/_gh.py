# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the github pack's nodes and tools share: calling gh, the pull request a run is about, and making text from GitHub
safe to read and text for GitHub safe to post.

gh does the signing in. No token is read, stored or shown here.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import unicodedata
from collections.abc import Iterable
from datetime import datetime
from typing import Any, NamedTuple

from modulus.core.crash import scrub_secrets

TIMEOUT = 60.0
# These change where a command goes, or make gh print its traffic, the token with it
UNSET_ENV = ("GH_REPO", "GH_DEBUG", "DEBUG", "GH_FORCE_TTY", "CLICOLOR_FORCE")
SET_ENV = {"GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1"}

REPO = re.compile(r"(?!\.)[A-Za-z0-9_.-]+/(?!\.{1,2}$)[A-Za-z0-9_.-]+")
COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# GitHub never lets a comment be longer than 65,536 characters; ten thousand is more than anyone reads
MAX_COMMENT = 10_000
FAILED = {"failure", "timed_out", "startup_failure"}

# Shapes scrub_secrets doesn't know, that turn up in build logs
_MORE_SECRETS = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|"
    r"\bglpat-[\w-]{16,}|\bnpm_[A-Za-z0-9]{30,}|\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]+|(?<=://)[^/\s:@]+:[^/\s@]+(?=@)", re.S)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_LOG_TIME = re.compile(r"(?m)^\d{4}-\d\d-\d\dT[\d:.]+Z ")
# Letters and marks that show nothing, which their category doesn't tell: fillers, joiners and variation selectors
_UNSEEN = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0\U000e0000-\U000e0fff]")
# An invisible character that keeps GitHub from seeing a mention, a command or a tag, and that people don't notice
_BREAK = "\u200b"


class GitHubError(RuntimeError):
    """gh failed. The message is scrubbed."""


class RateLimited(GitHubError):
    """GitHub asked to wait."""


class TimedOut(GitHubError):
    """gh didn't answer in time, so what it was asked to do may have happened."""


def scrub(text: str) -> str:
    """The text without anything that looks like a secret."""
    return _MORE_SECRETS.sub("<redacted>", scrub_secrets(text))


def gh(*args: str, body: Any = None) -> str:
    """What gh prints for a command. `body` goes in as JSON on standard input."""
    what = " ".join(["gh", *args[:2]])
    env = {**{k: v for k, v in os.environ.items() if k not in UNSET_ENV}, **SET_ENV}
    try:
        done = subprocess.run(["gh", *args], input=None if body is None else json.dumps(body), env=env, text=True,
                              stdin=subprocess.DEVNULL if body is None else None, capture_output=True, timeout=TIMEOUT,
                              check=False, start_new_session=True, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        raise GitHubError("gh isn't installed, or isn't on PATH (https://cli.github.com)") from None
    except subprocess.TimeoutExpired:
        raise TimedOut(f"{what} took longer than {TIMEOUT:g} seconds") from None
    if done.returncode:
        problem = scrub(" ".join((done.stderr or done.stdout).split()))[:500] or f"exit code {done.returncode}"
        limited = "rate limit" in problem.lower() or "HTTP 429" in problem
        raise (RateLimited if limited else GitHubError)(f"{what} failed: {problem}")
    return done.stdout


def gh_json(*args: str, body: Any = None) -> Any:
    """What gh prints, read as JSON. Pages printed one after another become one list."""
    text = gh(*args, body=body).strip()
    pages, at = [], 0
    try:
        while at < len(text):
            page, at = json.JSONDecoder().raw_decode(text, at)
            pages.append(page)
            at += len(text[at:]) - len(text[at:].lstrip())
    except ValueError:
        raise GitHubError(f"gh {args[0]} {args[1]} didn't answer in JSON") from None
    if len(pages) > 1 and all(isinstance(page, list) for page in pages):
        return [item for page in pages for item in page]
    return pages[0] if pages else None


def login() -> str:
    """The account gh is signed in as."""
    name = gh("api", "user", "--jq", ".login").strip()
    if not name:
        raise GitHubError("gh is signed in, but GitHub didn't say as whom")
    return name


class Target(NamedTuple):
    """The pull request a run is about, from its reply_to."""
    repo: str
    number: int
    head: str
    key: str

    @property
    def path(self) -> str:
        return f"repos/{self.repo}/pulls/{self.number}"


def target(reply_to: Any) -> Target | None:
    """The pull request a github.pull_requests trigger started the run for; None for any other run."""
    if not isinstance(reply_to, dict) or reply_to.get("source") != "github":
        return None
    repo, number, head, key = (reply_to.get(name) for name in ("repo", "number", "head", "key"))
    if not (isinstance(repo, str) and REPO.fullmatch(repo) and type(number) is int and number > 0
            and isinstance(head, str) and COMMIT.fullmatch(head)
            and isinstance(key, str) and key.startswith(f"{repo.lower()}#{number}/")):
        return None
    return Target(repo, number, head, key)


class Checks(NamedTuple):
    """What GitHub Actions and the commit statuses say about one commit."""
    failed_runs: list[dict[str, Any]]
    failed_statuses: list[dict[str, Any]]
    pending: bool
    times: list[float]          # when each result came
    failed_times: list[float]

    @property
    def names(self) -> list[str]:
        return [str(r.get("workflowName") or r.get("name") or "a workflow") for r in self.failed_runs] \
            + [str(s.get("context") or "a status") for s in self.failed_statuses]


def _time(text: Any) -> float:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def checks(repo: str, head: str) -> Checks:
    """The checks of a commit: the newest run of each workflow, and the newest status of each context."""
    newest: dict[tuple[Any, Any], dict[str, Any]] = {}
    for run in gh_json("run", "list", "-R", repo, "--commit", head, "--limit", "100", "--json",
                       "databaseId,name,workflowName,event,status,conclusion,createdAt,updatedAt") or []:
        which = (run.get("workflowName") or run.get("name"), run.get("event"))
        if which not in newest or _time(run.get("createdAt")) > _time(newest[which].get("createdAt")):
            newest[which] = run
    runs = list(newest.values())
    statuses = (gh_json("api", f"repos/{repo}/commits/{head}/status?per_page=100") or {}).get("statuses") or []
    failed_runs = [r for r in runs if r.get("status") == "completed" and r.get("conclusion") in FAILED]
    failed_statuses = [s for s in statuses if s.get("state") in ("failure", "error")]
    return Checks(
        failed_runs, failed_statuses,
        pending=any(r.get("status") != "completed" for r in runs) or any(s.get("state") == "pending" for s in statuses),
        times=[_time(r.get("updatedAt")) for r in runs] + [_time(s.get("updated_at")) for s in statuses],
        failed_times=[_time(r.get("updatedAt")) for r in failed_runs] + [_time(s.get("updated_at")) for s in failed_statuses])


def one_line(text: Any, limit: int = 300) -> str:
    """
    A title or a name from GitHub: one line, and not longer than `limit`. Here and in shorten() without
    core/text.py, which packs don't import: they keep to the public modules.
    """
    line = scrub(" ".join(visible(str(text or "")).split()))
    return line if len(line) <= limit else line[:limit - 1] + "…"


def visible(text: str) -> str:
    """The text without colours, and without characters that people don't see and a model does."""
    text = _UNSEEN.sub("", _ANSI.sub("", text.replace("\r\n", "\n")))
    return "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf", "Co", "Cn", "Cs"))


def fenced(text: str) -> str:
    """The text in a fence that's longer than any in it, so it can't end it."""
    text = scrub(visible(text))
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    return f"{fence}\n{text}\n{fence}"


def shorten(text: str, limit: int, end: bool = False) -> str:
    """The start of a long text, or its `end`. Scrubbed first: half a secret isn't recognised as one."""
    text = scrub(visible(text))
    if len(text) <= limit:
        return text
    left = f"({len(text) - limit} characters are left out here)"
    return f"{left}\n{text[-limit:]}" if end else f"{text[:limit]}\n{left}"


def log_end(text: str, limit: int) -> str:
    """The end of a job's log, where it says why it failed, without the time at the start of each line."""
    return shorten(_LOG_TIME.sub("", text.lstrip("\ufeff")), limit, end=True)


# What GitHub acts on or loads by itself, each broken where the break doesn't show
_ACTIONS: Iterable[tuple[re.Pattern[str], str]] = [
    # An entity is read before mentions are looked for: &#64;someone is a mention
    (re.compile(r"&(?=#|\w+;)"), "&" + _BREAK),
    (re.compile(r"<(?=[A-Za-z/!?])"), "<" + _BREAK),                    # tags: images, comments, details
    (re.compile(r"!\\?(?=\[)"), "!" + _BREAK),                          # an image left over after the ones with a text
    (re.compile(r"@"), "@" + _BREAK),                                   # mentions, @dependabot, owner/repo@commit
    (re.compile(r"#(?=\\?\d)"), "#" + _BREAK),                          # another issue, which would say it was mentioned
    (re.compile(r"(?i)\b(GH)(?=-\d)"), r"\1" + _BREAK),
    (re.compile(r"(?i)(github)(?=\\?\.com)"), r"\1" + _BREAK),          # links to other pull requests do the same
    (re.compile(r"(?m)^([\s>*+_`~|.)\d-]*)([/!])(?=\w)"), r"\1\2" + _BREAK),     # /deploy, !merge
]


def clean(text: str) -> str:
    """What an agent wrote, as it may be posted: no secrets, and nothing that GitHub or a bot acts on."""
    text = scrub(visible(text))
    text = re.sub(r"<!--.*?(?:-->|\Z)", "", text, flags=re.S)
    text = re.sub(r"!\[([^\[\]]*)\](?:\([^()\n]*\)|\[[^\[\]]*\])", r"\1", text)
    # Again: a secret with a comment in it is whole only now
    text = scrub(text).strip()
    for pattern, instead in _ACTIONS:
        text = pattern.sub(instead, text)
    return text if len(text) <= MAX_COMMENT else text[:MAX_COMMENT].rstrip() + "\n\n(cut here: it was longer)"
