# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The commit's flow steps: the material for its message, the message an agent wrote checked against the repository's own
style, and one made from the diff when none is usable.
"""

import json
import re
from collections.abc import Iterable
from pathlib import Path

from code_tools.checks import review
from code_tools.git import commit_message
from code_tools.git.change_since import is_doc_file, is_test_file
from code_tools.git.held_back import _held_back
from code_tools.routing import PREFIXES
from code_tools.state import _is_git, _json, _run, _var, workspace
from modulus.core.text import clip_middle

# What the commit agent sees of the diff (some 8,000 tokens): every changed file gets a share
COMMIT_DIFF_CHARS = 24_000
COMMIT_RULES_CHARS = 1500
# For what the rounds between the first and the last said, all together
COMMIT_BETWEEN_CHARS = 3000
# The last answer, and what was decided on the way: how many answers to questions, and how much of each
COMMIT_ANSWER_CHARS = 3000
COMMIT_DECISIONS, COMMIT_QUESTION_CHARS, COMMIT_DECISION_CHARS = 5, 500, 1500
# How ask_user's result starts when the question waits for a person who is away (session_tools.py)
NOT_ANSWERED = "The person is away. Your question ("
_UNUSABLE_SUBJECT_STARTS = ("#", "@", "-", "*", "`")
# A subject's length limit: the usual one, or up to the second where the repository's own subjects run longer
SUBJECT_CHARS, LONGEST_SUBJECT_CHARS = 72, 120
# "fix(profile): ", "feat: ": the prefixes of conventional commits
_SUBJECT_PREFIX = re.compile(r"^(?:(?:feat|fix|docs|style|refactor|perf|tests?|build|ci|chore|revert)(?:\([^)]*\))?"
                             r"|\w+\([^)]*\))!?:(?:\s+|$)", re.IGNORECASE)
_PREFIX_RULE = re.compile(r"conventional.commits?|\btype\(|\b(?:feat|fix|chore)(?:\([^)]*\))?:", re.IGNORECASE)
# A rule against them: the negation comes just before the prefix, in the same clause ("Don't use `feat:` prefixes"), so
# "chore: changes that don't touch src" isn't one, or it follows as "Conventional Commits aren't used here"
_PREFIX_BAN = re.compile(r"(?:\b(?:no|not|never|without|avoid)\b|n't\b)(?!\s+(?:longer|more)\s+than)[^.,;:!?]{0,60}?"
                         r"(?:conventional.commits?|\btype\(|\b(?:feat|fix|chore)(?:\([^)]*\))?:|\b(?:type|scope)\W+prefix)"
                         r"|(?:conventional.commits?|prefix(?:es)?)\s+(?:(?:are|is)\s+not|aren't|isn't)\b", re.IGNORECASE)
# "modulus/core: ", "net/http: ": a folder as the prefix, which some repositories use
_FOLDER_PREFIX = re.compile(r"^[\w.-]+(?:/[\w.-]+)+:\s+(?=\S)")
# What the commit agent wrote for "no prefix", as in "feat: none", with its subject below
_NO_SUBJECT = re.compile(r"\W*(?:none|null|n/?a|no (?:prefix|type|scope|subject))\W*", re.IGNORECASE)
# A subject that says how many files changed, which older versions wrote
_COUNTS_FILES = re.compile(r"^(?:Update|Change|Modify|Edit) .+ and \d+ (?:other|more) files?$", re.IGNORECASE)


def _commit_rules(root: Path) -> str:
    """
    What AGENTS.md and CONTRIBUTING.md say about commit messages: only the paragraphs and list items about them, since
    whole sections are long enough that cutting them to size loses the rule itself.
    """
    snippets: list[str] = []
    for name in ("AGENTS.md", "CONTRIBUTING.md"):
        path = root / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        blocks: list[tuple[bool, list[str]]] = [(False, [])]    # (under a heading about commits, its lines)
        about, fenced = 0, False                                # that heading's level, 0 outside one
        for line in text.splitlines():
            if line.lstrip().startswith("```"):
                fenced = not fenced
            heading = None if fenced else re.match(r"(#{1,6})\s+(.*)", line)
            if heading:
                level = len(heading.group(1))
                if not about or level <= about:
                    about = level if re.search(r"\bcommits?\b", heading.group(2), re.IGNORECASE) else 0
                blocks.append((bool(about), []))
            elif not fenced and (not line.strip() or re.match(r"[-*+]\s|\d+[.)]\s", line)):
                blocks.append((bool(about), [line] if line.strip() else []))
            else:
                blocks[-1][1].append(line)
        found = [(under, "\n".join(lines).strip()) for under, lines in blocks if lines]
        mentions = [b for under, b in found if under or re.search(r"\bcommits?\b", b, re.IGNORECASE)]
        messages = [b for under, b in found if under or (b in mentions and re.search(
            r"message|subject|imperative|prefix|conventional", b, re.IGNORECASE))]
        if mentions:
            snippets.append(f"From {name}:\n" + "\n\n".join(messages or mentions))
    return clip_middle("\n\n".join(snippets), COMMIT_RULES_CHARS) if snippets else ""


def _recent_subjects(count: int = 20) -> list[str]:
    """The subjects of the repository's latest commits, without merges and the ones Modulus's worktrees make."""
    from modulus.core.git.worktree import LEFTOVER_MESSAGE, SNAPSHOT_MESSAGE

    code, out = _run(["git", "log", "--no-merges", f"-{count + 5}", "--format=%s"], 10)
    if code != 0:      # no commits yet
        return []
    return [s for s in out.splitlines() if s.strip() and not _COUNTS_FILES.match(s)
            and not s.startswith((LEFTOVER_MESSAGE, SNAPSHOT_MESSAGE))][:count]


def _uses_prefixes(rules: str, recent: list[str]) -> bool:
    """
    Whether the repository's commits start with type(scope): as its rules say, else (they don't say, or say both) as
    most recent ones do.
    """
    sentences = re.split(r"(?<=[.!?])\s+|\n\s*\n|\n(?=\s*[-*+]\s)", rules)
    banned = [s for s in sentences if _PREFIX_BAN.search(s)]
    asked = [s for s in sentences if _PREFIX_RULE.search(s) and s not in banned]
    if bool(banned) != bool(asked):
        return bool(asked)
    return bool(recent) and 2 * sum(bool(_SUBJECT_PREFIX.match(s)) for s in recent) >= len(recent)


def _subject_limit(recent: list[str]) -> int:
    """How long a subject may be: 72 characters, or as long as the repository's when a quarter or more are longer."""
    longer = [len(s) for s in recent if len(s) > SUBJECT_CHARS]
    return min(max(longer), LONGEST_SUBJECT_CHARS) if longer and 4 * len(longer) >= len(recent) else SUBJECT_CHARS


def _cut_off_request(subject: str, request: str) -> bool:
    """Whether a subject is the request's first words, stopped in the middle of a sentence."""
    words = request.split()
    if words and words[0].lower() in PREFIXES:
        words = words[1:]
    asked, start = " ".join(words).lower(), " ".join(subject.split()).rstrip(".…'\" ").lower()
    rest = asked[len(start):]
    return len(start) >= 30 and asked.startswith(start) and bool(rest) and rest[0] not in ".!?;:,"


def _usable_commit_message(raw: str, rules: str = "", recent: list[str] | None = None, request: str = "",
                           diff: str = "", last: bool = False,
                           files: Iterable[commit_message.Changed] = (),
                           fields: Iterable[str] = ()) -> tuple[str | None, str]:
    """
    The commit agent's message ready to use, or None when it can't be, and what was wrong with it ("" for nothing).
    What surrounds the message and a prefix the repository doesn't use are taken off rather than losing the message.
    When the agent won't be asked again (`last`), a subject that's too long is cut where a clause ends, and sentences
    with internal labels are left out. `diff` tells such a label from what the change is about, and `files`, the change's,
    a message that says nothing was built when something was. `fields` are the names in the agent's input (_fields).
    """
    recent = recent or []
    cleaned = commit_message.unwrap(raw or "")
    if not cleaned:
        return None, "it was empty"
    # Not repaired: which of its lines are the message and which are thinking can't be told
    if named := commit_message.find_fields(cleaned, fields, diff):
        return None, (f"it names {named} from the commit agent's own input, which this change isn't about: only the "
                      f"finished message belongs in it, without the thinking that led to it")
    first, _, rest = cleaned.partition("\n")
    first, problem = first.strip(), ""
    prefix = _SUBJECT_PREFIX.match(first)
    if not prefix and not any(_FOLDER_PREFIX.match(s) for s in recent):
        prefix = _FOLDER_PREFIX.match(first)
        if prefix and prefix.group(0).strip() in rules:
            prefix = None
    if prefix and prefix.end() == len(first):
        return None, "its subject was only a prefix"
    if _NO_SUBJECT.fullmatch(first[prefix.end():] if prefix else first):
        below, _, body = rest.strip().partition("\n")
        why = f"the first line \"{first}\" isn't a subject"
        if not below or below.endswith(".") or body and not body.startswith("\n"):
            return None, why    # what follows is a body
        message, problem = _usable_commit_message(rest, rules, recent, request, diff, last, files)
        return message, problem or why
    if prefix and (prefix.re is _FOLDER_PREFIX or not _uses_prefixes(rules, recent)):
        problem = f"the prefix \"{prefix.group(0).strip()}\" isn't used in this repository"
        first = first[prefix.end():]
        if re.match(r"[a-z]+(\s|$)", first) and 2 * sum(s[0].isupper() for s in recent) >= len(recent):
            first = first[0].upper() + first[1:]
    limit = _subject_limit(recent)
    if first.startswith(_UNUSABLE_SUBJECT_STARTS):
        return None, f"its first line starts with \"{first[0]}\", so it isn't a subject"
    if _COUNTS_FILES.match(first):
        return None, "its subject counts files instead of saying what changed"
    if first.endswith(("?", "(?)")):
        return None, "its subject ends in a question mark, where it should say what changed"
    message = f"{first}\n{rest}" if rest else first
    if label := commit_message.find_label(message, diff):
        # One in brackets or in front of the subject comes off. In the body it takes its sentence along, so the agent
        # may write that again first
        bare = commit_message.without_labels(message, diff)
        if bare is None or not last and commit_message.find_label(rest, diff):
            return None, f"it has the internal label \"{label}\", which says nothing to a reader of the history"
        message = bare
        first, _, rest = message.partition("\n")
    if len(first) > limit:
        shorter = commit_message.shorten(first, limit) if last else None
        if shorter is None:
            return None, f"its subject has {len(first)} characters, more than {limit}"
        first, message = shorter, f"{shorter}\n{rest}" if rest else shorter
    if first.endswith(("...", "…")) or _cut_off_request(first, request):
        return None, "its subject is cut off"
    # Not repaired: one that's wrong about this may be about something else altogether
    if denial := commit_message.find_denial(message, files):
        return None, denial
    return message, problem


def _file_kind(name: str) -> str:
    return "test" if is_test_file(name) else "doc" if is_doc_file(name) else "code"


def _commit_files(staged: bool = False) -> tuple[list[commit_message.Changed], str]:
    """
    The files the next commit changes, and its diff: what's staged, or before that everything uncommitted, without the
    new files a commit leaves out (see _held_back). While the origin branch is being merged in, they're compared with
    that branch: its own commits aren't this change.
    """
    against = "MERGE_HEAD" if _run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], 10)[0] == 0 else "HEAD"
    diff = _run(["git", "-c", "core.quotePath=false", "diff", "-M", "--no-ext-diff", "--no-color", "--src-prefix=a/",
                 "--dst-prefix=b/", *(["--cached"] if staged else []), against], 60)[1]
    files = commit_message.read_diff(diff, _file_kind)
    if staged:
        return files, diff
    new = _run(["git", "ls-files", "-z", "--others", "--exclude-standard"], 30)[1].split("\0")
    held = _held_back([rel for rel in new if rel])
    for rel in new:
        path = workspace() / rel
        if not rel or rel in held or path.is_symlink() or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        files.append(commit_message.new_file(rel, text, _file_kind))
        diff += f"\n{text}"
    return commit_message.by_weight(files), diff


def _message_from_diff(files: list[commit_message.Changed], rules: str, recent: list[str]) -> str:
    """A commit message from the staged diff alone, with a type prefix where the repository uses them."""
    if not _uses_prefixes(rules, recent):
        return commit_message.describe(files, _subject_limit(recent))
    kinds = {file.kind for file in files}
    message = commit_message.describe(files, _subject_limit(recent) - len("chore: "))
    kind = ("docs" if kinds == {"doc"} else "test" if kinds == {"test"} else
            "feat" if message.startswith("Add ") else "chore")
    after = [s[m.end():] for s in recent if (m := _SUBJECT_PREFIX.match(s))]
    if 2 * sum(s[:1].islower() for s in after) >= len(after):
        message = message[0].lower() + message[1:]
    return f"{kind}: {message}"


def _commit_attempts(text: str, ctx, quick: bool) -> tuple[list[str], str]:
    """
    What the commit agent wrote for this commit, its second try last, and how its step failed ("" when it didn't).
    Only what this round of steps wrote: `text` is the output of the one that led here.
    """
    commit, check, again = (f"{name}{'_quick' if quick else ''}" for name in ("commit", "check_message", "commit_again"))
    first, second = ctx.outputs.get(commit), ctx.outputs.get(again)
    failed = re.match(r"Step '(\w+)' failed:", text or "")
    if failed and failed[1] in (commit, check, again):
        attempts = [] if failed[1] == commit else [first]
    elif text and text == second:
        attempts = [first, second]
    elif text and text in (first, ctx.outputs.get(check)):
        attempts = [first]
    else:
        return [], ""
    return [a for a in attempts if isinstance(a, str)], " ".join(text.split())[:200] if failed else ""


def _fields(ctx, quick: str) -> list[str]:
    """
    The names in the JSON the commit agent was given, on its first try and its second. Only those with an underscore:
    the others (`summary`, `request`) are words that any message may have.
    """
    given = [_json(ctx.outputs.get(f"{step}{quick}")) for step in ("prepare_commit", "check_message")]
    return list(dict.fromkeys(name for one in given for name in one if "_" in name))


def check_message(text: str, ctx) -> str:
    """
    Flow step: whether the commit agent's message can be used. JSON with "verdict" "ok", or "again" with what was wrong
    and all the agent had, for its one more try. The run's history keeps both.
    """
    rules, recent = _commit_rules(workspace()), _recent_subjects()
    files, diff = _commit_files()
    quick = "_quick" if ctx.step.endswith("_quick") else ""
    message, wrong = _usable_commit_message(text, rules, recent, str(ctx.request or ""), diff, files=files,
                                            fields=_fields(ctx, quick))
    if message is not None:
        return json.dumps({"verdict": "ok", "note": wrong})
    try:
        given = json.loads(ctx.outputs.get(f"prepare_commit{quick}") or "{}")
    except ValueError:
        given = {}
    return json.dumps({"verdict": "again", "problem": wrong, "rejected_message": (text or "")[:2000], **given})


def _choose_message(text: str, ctx, quick: bool, request: str, rejected: dict) -> tuple[str, str]:
    """
    The message for what's staged, and what the answer says about it ("" for nothing): the commit agent's second try,
    else its first, repaired where that's enough, else one written from the diff. Fills in `rejected` (see _merge).
    """
    rules, recent = _commit_rules(workspace()), _recent_subjects()
    files, diff = _commit_files(staged=True)
    attempts, failed = _commit_attempts(text, ctx, quick) if ctx is not None else ([], "")
    fields = _fields(ctx, "_quick" if quick else "") if attempts else []
    message, note, reasons = None, "", []
    for attempt in reversed(attempts):
        message, note = _usable_commit_message(attempt, rules, recent, request, diff, last=True, files=files, fields=fields)
        if message is not None:
            break
        reasons.insert(0, note)
    # As first written, before any repair: the history says what was wrong even when the message could be used after all
    refused = [{"message": attempt[:2000], "why": why} for attempt in attempts for usable, why in
               [_usable_commit_message(attempt, rules, recent, request, diff, files=files, fields=fields)]
               if usable is None]
    if failed:
        refused.append({"message": "", "why": failed})
        reasons.append(failed)
    from_diff = message is None
    if message is None:
        message = _message_from_diff(files, rules, recent)
    if refused:
        rejected.update(rejected=refused, used=message.partition("\n")[0],
                        written_by="the diff" if from_diff else "the commit agent")
    if from_diff:
        why = "; then ".join(dict.fromkeys(reasons))
        return message, (f"Commit message: the commit agent's was rejected ({why}), so this one is written from the "
                         f"change.") if why else ""
    return message, f"Commit message: {note}, so it was taken off." if note else ""


def _coauthor_trailer_args(message: str) -> list[str]:
    """Return `git commit --trailer ...` args for COMMIT_COAUTHOR when configured and supported."""
    from code_tools.state import COMMIT_COAUTHOR, _git_has_trailers
    value = _var("COMMIT_COAUTHOR", keep_empty=True)
    coauthor = COMMIT_COAUTHOR if value is None else value.strip()
    if not re.fullmatch(r".+\s<[^<>\s]+@[^<>\s]+>", coauthor or ""):
        return []
    if f"Co-authored-by: {coauthor}".lower() in message.lower() or not _git_has_trailers():
        return []
    return ["--trailer", f"Co-authored-by: {coauthor}"]


def prepare_commit(text: str, ctx) -> str:
    """
    Flow step: gather context for `code_commit` when there is uncommitted work to commit before merge.
    Returns JSON with `needed: false` when there is nothing uncommitted, so the flow skips the agent.
    """
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE

    if "review" in getattr(ctx, "outputs", {}):
        review.tell_not_read(ctx, _json(ctx.outputs["review"]))
    orig_ws = ORIGIN_WORKSPACE.get()
    orig_br = ORIGIN_BRANCH.get()
    if not orig_ws or not orig_br or not _is_git():
        return json.dumps({"needed": False})

    # Work a stopped run's worktree committed as leftovers is this change's too: it gets a real message
    _unfold_leftovers(ORIGIN_BASE.get() or orig_br)
    status = _run(["git", "status", "--porcelain"], 30)[1].strip()
    if not status:
        return json.dumps({"needed": False})

    root = workspace()
    request = (getattr(ctx, "request", "") if ctx is not None else "").strip()
    if ctx is not None and ctx.step == "prepare_commit_quick":
        said = [ctx.outputs.get("quick") or ""]
    elif ctx is not None:
        said = _lead_rounds(ctx) or [ctx.outputs.get("lead") or ctx.outputs.get("quick") or ""]
    else:
        said = [""]

    files, _ = _commit_files()
    rules, recent = _commit_rules(root), _recent_subjects()

    payload: dict[str, object] = {
        "needed": True,
        # What was built in the end, then what was decided on the way. The request comes last: it may have asked for
        # something else at first, such as a design before any code
        "last_round": said[-1][:COMMIT_ANSWER_CHARS],
        **({"decisions": decisions} if (decisions := _decisions(ctx)) else {}),
        # The first round says what the change is for; a later one, only what the tests or the reviewer had it fix
        **({"summary": said[0][:2000]} if len(said) > 1 else {}),
        **({"rounds_between": _rounds_between(said)} if len(said) > 2 else {}),
        "stat": commit_message.stat(files),
        "diff": commit_message.digest(files, COMMIT_DIFF_CHARS),
        "recent_subjects": recent,
        "subject_limit": _subject_limit(recent),
        "type_prefixes": _uses_prefixes(rules, recent),
    }
    if rules:
        payload["commit_rules"] = rules
    payload["request"] = request[:2000]
    return json.dumps(payload)


def _lead_rounds(ctx) -> list[str]:
    """What the lead said at the end of each of its rounds on the work that isn't committed yet, the first round first."""
    rounds: list[str] = []
    for entry in getattr(ctx, "trace", None) or []:
        output = entry.get("output")
        if entry.get("step") == "lead" and isinstance(output, str) and output.strip():
            rounds.append(output)
        elif entry.get("step") in ("merge", "merge_quick") and '"verdict": "recheck"' not in str(output)[:40]:
            rounds = []         # what came before is in a commit
    return rounds


def _decisions(ctx) -> list[dict[str, str]]:
    """
    What the quick and the lead agent asked in this request and what was answered, by the person or a coordinator, oldest
    first: the last COMMIT_DECISIONS of them. Questions without an answer yet aren't decisions.
    """
    found: list[dict[str, str]] = []
    for entry in getattr(ctx, "trace", None) or []:
        for call in entry.get("tool_calls") or [] if entry.get("step") in ("quick", "lead") else []:
            answer = str(call.get("result") or "").strip()
            if call.get("name") != "ask_user" or call.get("is_error") or not answer or answer.startswith(NOT_ANSWERED):
                continue
            question = str((call.get("arguments") or {}).get("question") or "").strip()
            found.append({"question": question[:COMMIT_QUESTION_CHARS], "answer": answer[:COMMIT_DECISION_CHARS]})
    return found[-COMMIT_DECISIONS:]


def _rounds_between(said: list[str]) -> list[str]:
    """
    What the rounds after the first and before the last said, for the commit message: what one of them changed inside a
    function isn't in the diff of a large change, which has only its most telling lines.
    """
    between = said[1:-1]
    return [one[:min(1000, COMMIT_BETWEEN_CHARS // len(between))] for one in between]


def _unfold_leftovers(base: str) -> int:
    """
    Undo the commits a stopped run's worktree made of its leftover work (LEFTOVER_MESSAGE) at the branch's tip,
    keeping their changes, so this merge commits them with the commit step's message: a run stopped during its
    merge and resumed would otherwise merge them as "modulus: uncommitted work from run ...". Their new files are
    untracked again, not staged: some were left out of the commit on purpose, and _gate_new_files only looks at
    untracked ones. Returns how many.

    A run stopped before it committed a merge of the origin branch left a merge commit: undone, that merge is under way
    again, so the next commit is a merge too. Without its second parent, the origin branch's own changes would pass
    for this one's.
    """
    from modulus.core.git.worktree import LEFTOVER_MESSAGE

    code, log = _run(["git", "log", "--first-parent", "--format=%P%x1f%s", f"{base}..HEAD"], 10)
    undone: list[list[str]] = []        # each commit's parents, the newest commit first
    for line in log.splitlines() if code == 0 else []:
        parents, _, subject = line.partition("\x1f")
        if not subject.startswith(LEFTOVER_MESSAGE):
            break
        undone.append(parents.split())
    if not undone:
        return 0
    before, merged = undone[-1][0], [parent for parents in undone for parent in parents[1:]]
    if not merged:
        return len(undone) if _run(["git", "reset", "-q", "--mixed", before], 30)[0] == 0 else 0
    # Only the files neither side has are new: the ones the merge brought stay staged
    added = [set(_run(["git", "diff", "--name-only", "-z", "--no-renames", "--diff-filter=A", side, "HEAD"], 30)[1]
                 .split("\0")) for side in (before, *merged)]
    new = sorted(set.intersection(*added) - {""})
    if _run(["git", "reset", "-q", "--soft", before], 30)[0] != 0:
        return 0
    if new:
        _run(["git", "--literal-pathspecs", "reset", "-q", "--", *new], 30)
    # Written as a file: git update-ref refuses this one
    path = _run(["git", "rev-parse", "--git-path", "MERGE_HEAD"], 10)[1].strip()
    (workspace() / path).write_text(f"{merged[0]}\n")
    return len(undone)
