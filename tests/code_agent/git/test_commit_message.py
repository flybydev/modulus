# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the code flow's commit messages are made from and checked against: the commit agent's share of each changed file,
the repairs of a message that's nearly right, and the message written from the diff when there's no usable one. Also the
co-author line of the commits the agent makes itself. tests/code_agent/git/test_commit_step.py runs the flow.
"""
import contextvars
import json
import subprocess
import time
from types import SimpleNamespace

from hypothesis import given
from hypothesis import strategies as st

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE
from modulus.core.resources.human import asking
from tests.support.tool_parts import code

_FLOW = load_function(f"{HOME_TEMPLATE}/functions/code.prepare_commit").__globals__
cm, usable = _FLOW["commit_message"], _FLOW["usable_commit_message"]
RECENT = ["Add a", "Fix b"]


def _files(diff):
    return cm.read_diff(diff, _FLOW["_file_kind"])


def _diff(path, body, header="@@ -1,9 +1,9 @@", status=""):
    old, new = ("/dev/null" if status == "new" else f"a/{path}"), ("/dev/null" if status == "deleted" else f"b/{path}")
    mode = f"{status} file mode 100644\n" if status else ""
    return f"diff --git a/{path} b/{path}\n{mode}index 1..2 100644\n--- {old}\n+++ {new}\n{header}\n{body}\n"


def _subject(diff, limit=72):
    return cm.describe(_files(diff), limit).partition("\n")[0]


# ----------------------------
# Repairs
# ----------------------------

SURROUNDED = [
    "```\nAdd a retry\n\nIt was flaky.\n```",
    "```text\nAdd a retry\n\nIt was flaky.",
    "Here's the commit message:\n\n```\nAdd a retry\n\nIt was flaky.\n```\n",
    "Sure! Here is a commit message:\n\nAdd a retry\n\nIt was flaky.",
    "Subject: Add a retry\n\nIt was flaky.",
    "Commit message: Add a retry\n\nIt was flaky.",
    "Sure!\n\nHere's the message:\n```\nAdd a retry\n\nIt was flaky.\n```",
    "**Add a retry**\n\nIt was flaky.",
    "# Add a retry\n\nIt was flaky.",
    "Add a retry\nIt was flaky.",
    "src/http: add a retry\n\nIt was flaky.",
]


def test_what_surrounds_a_message_is_taken_off():
    assert [raw for raw in SURROUNDED if usable(raw, "", RECENT)[0] != "Add a retry\n\nIt was flaky."] == []


# Messages, each with lines of its change where they matter
GOOD = [
    ("Add a retry\n\nUse it like this:\n\n```\nfetch(retry=2)\n```\n\nIt waits in between.", ""),
    ("Title the settings page", ""),
    ("Commit message checks catch internal labels.\n\nThey were missed.", ""),
    # Words that are internal labels elsewhere
    ("Add item 4 to the menu", ""),
    ("Split part 2 of the form into its own page", ""),
    ("Give the worker a timeout", ""),
    ("Add a review page for orders", ""),
    ("Shorten the brief outage notice", ""),
    ("Show review comments beside the code", "+def review_comments():"),
    ("Show review comments beside the code", "+const reviewComments = []"),
    ("Finish step 3", "+## Step 3"),
]


def test_a_good_message_stays_as_it_is():
    assert [(message, diff) for message, diff in GOOD if usable(message, "", RECENT, diff=diff) != (message, "")] == []


def test_a_first_line_that_says_none_gives_way_to_the_subject_below():
    """What the agent wrote for ce5b644, whose subject became "None"."""
    real = "Add a 1,000-line cap on Python files under modulus/\n\nAdds test_python_files_stay_within_their_size."
    for first in ("feat: none", "None"):
        assert usable(f"{first}\n\n{real}", "", RECENT) == (real, f"the first line \"{first}\" isn't a subject")
        for body in ("", "\n\nIt was flaky.", "\n\nThe cap is new, and\nits list only shrinks"):
            assert usable(first + body, "", RECENT, last=True)[0] is None
    assert usable("Add none to the choices", "", RECENT)[0] == "Add none to the choices"


UNUSABLE = [
    ("## Summary\nI changed things", 'starts with "#"'),
    ("fix(profile):\n\nIt was lost.", "only a prefix"),
    ("Add " + "many " * 30 + "functions", "characters, more than 72"),
    ("Next task, as 0.47.3: under the claude_code provider, the agent loop'...", "cut off"),
    ("Next task, as 0.47.3: under the claude_code provider, the agent", "cut off"),
    ('Treat "never" as minus infinity, not 0 (?)', "question mark"),
    ("Treat a pause of never as minus infinity?\n\nIt was 0.", "question mark"),
]


def test_an_unusable_message_is_refused_with_the_reason():
    request = ("@task Next task, as 0.47.3: under the claude_code provider, the agent loop's compaction runs on every "
               "model call once a request passes compact_at")
    wrong = []
    for message, why in UNUSABLE:
        for last in (False, True):
            refused, reason = usable(message, "", RECENT, request=request, last=last)
            if refused is not None or why not in reason:
                wrong.append((message, last, refused, reason))
    assert wrong == []


def test_a_folder_prefix_stays_where_the_repository_uses_them():
    assert usable("net/http: add a retry", "", ["net/url: fix b", "os: c"])[0] == "net/http: add a retry"


# The first three are what the agent wrote for f5d9102, ee348f3 and b1eb03d, rejected for 73 to 87 characters
LONG = [
    ("modulus/core: tidy worktrees and branches only once their work has landed",
     "Tidy worktrees and branches only once their work has landed"),
    ("Make a merge conflict with main go back to the lead as a conflict, not as PERSON_SIDE",
     "Make a merge conflict with main go back to the lead as a conflict"),
    ("Commit prompt: coordinator opens workers by itself; fix test-order leak in repo fixture",
     "Commit prompt: coordinator opens workers by itself"),
    ("Fix it, " + "many " * 30 + "functions", None),
]


def test_the_last_try_cuts_a_long_subject_where_a_clause_ends():
    assert [subject for subject, cut in LONG if usable(subject, "", RECENT, last=True)[0] != cut] == []
    # It goes back to the agent before it's cut
    assert [subject for subject, _ in LONG if len(subject) > 80 and usable(subject, "", RECENT)[0] is not None] == []


def test_a_subject_that_counts_files_is_refused_and_not_shown_as_an_example(monkeypatch):
    assert usable("Update worktree.py and 7 other files", "", RECENT)[0] is None
    monkeypatch.setitem(_FLOW, "run_program", lambda *a: (0, "Add a\nUpdate worktree.py and 7 other files\nFix b\n"))
    assert _FLOW["recent_subjects"]() == RECENT


# ----------------------------
# Internal labels
# ----------------------------

LABELLED = [
    "Implement item 4", "Fix both review findings", "Address review comments in the parser", "Add worker B's changes",
    "Add a retry\n\nThis is part 2 of the plan.", "Add a retry\n\nDone as the brief asks.",
    "Add a retry\n\nReview round fixes: a lost line.",
]
# What the last try leaves of one
BARE = [
    ("Add a retry (item 4)", "Add a retry"),
    ("Item 4: add a retry", "Add a retry"),
    ("Add a retry\n\nIt was flaky. This is part 2 of the plan. It waits 1s.", "Add a retry\n\nIt was flaky. It waits 1s."),
    ("Add a timeout\n\n- Add a timeout to fetch (item 4).", "Add a timeout\n\n- Add a timeout to fetch."),
    ("Fix the review findings", None),
]


def test_an_internal_label_sends_the_message_back_and_the_last_try_leaves_it_out():
    assert [message for message in LABELLED if "internal label" not in usable(message, "", RECENT)[1]] == []
    assert [message for message, bare in BARE if usable(message, "", RECENT, last=True)[0] != bare] == []


# ----------------------------
# A message the diff contradicts
# ----------------------------

# What the commit agent wrote for 231e575, whose request had asked for a design first, and lines of what it changed
FALSE = ("Add reuse of passed test runs for identical files\n\nNot yet built: this change is the design of a full-run cache "
         "that would skip a repeated whole-suite run when the files are identical. Only the design is proposed for review; "
         "no code is changed in this commit.")
BUILT = (_diff("code_tools/git_flow.py", "+def _tests_changed_since(tree: str, now: str) -> list[str] | None:\n"
               "+    names = git_names(\"diff\", \"--name-only\", tree, now)\n+    return names")
         + _diff("code_tools/update.py", '-           "tests_run", "merge_tests")\n+           "tests_run", "first_look")')
         + _diff("tests/test_merge_gate.py", "+def test_after_a_revision():\n+    assert True") + _diff("docs/code.md", "-a\n+b"))


DENIALS = [
    *(s.strip() for s in FALSE.partition("\n\n")[2].replace("; ", ".\n").splitlines()),
    "No code changes.", "There are no code changes in this commit.", "This is prose, and no code has been\nchanged yet.",
    "- Nothing is built yet", "Nothing was implemented.", "This commit is only a proposal for the cache.",
    "Design only.", "It is not implemented yet.",
]
# About such things, without denying the change they're for
NO_DENIAL = [
    "Skip the tests when no code is changed", "Skip the review if no code changes", "Callers need no code changes",
    "Add a cache\n\nPlugins keep working with no code changes.", "Add a cache\n\nNo code changes for users of the API.",
    "Name providers that are not implemented yet", "Raise an error for a node type not yet built",
    "Reject a message that says no code is changed in this commit", "Say when nothing was changed",
    "Add a cache\n\nThe design is in the docs. It has no behavior change.", "Change the design of the settings page",
    "Add a plan step\n\nOnly the plan's owner may approve it.",
]
WITHOUT_CODE = [
    _diff("docs/design.md", "+# Design\n+x = 1", status="new"), _diff("tests/test_a.py", "+def test_a():\n+    pass"),
    _diff("app.toml", "-timeout = 5\n+timeout = 9"), _diff("uv.lock", '-a = "1"\n+a = "2"'),
    _diff("a.py", " def f():\n-    # Wait\n+    # Wait for it\n     return 1"),
    _diff("a.py", ' def f():\n-    """Waits, usualy."""\n+    """Waits, usually."""\n     return 1'),
    _diff("a.py", '+MESSAGE = "No code changes"'),         # what the change itself is about
]


def test_a_message_that_says_nothing_was_built_is_refused_when_code_changed():
    for last in (False, True):
        refused, why = usable(FALSE, "", RECENT, diff=BUILT, files=_files(BUILT), last=last)
        assert refused is None and 'it says "' in why and "changes code in git_flow.py" in why and "(+3 -0)" in why
    assert [claim for claim in DENIALS if not cm.find_denial(f"Add a cache\n\n{claim}", _files(BUILT))] == []


def test_a_message_that_denies_nothing_or_rightly_passes():
    said = [(message, BUILT) for message in NO_DENIAL]
    said += [("Describe the cache\n\nNo code changes.", diff) for diff in WITHOUT_CODE]
    assert [(message, diff) for message, diff in said
            if usable(message, "", RECENT, diff=diff, files=_files(diff)) != (message, "")] == []


# ----------------------------
# A message in which the agent thinks aloud
# ----------------------------

# What the commit agent wrote for d7b422c, its body cut short
THINKING = ('Treat "never" as minus infinity, not 0 (?)\n\nWait — the subject must not start with a type prefix, since '
            'type_prefixes is false, and must be imperative, under 72 characters, matching recent_subjects style (plain '
            'sentence, capitalised).\n\nAdd a fix for "never" in the monotonic-clock pause checks\n\nA recorded "never" was '
            'stored as 0.0, so on a freshly started machine it looked like a moment ago.')


def _through_the_steps(repo, written, *messages):
    """What check_message says of the first message, and the one the commit gets, for a change that adds `written`."""
    (repo / "pkg/pauses.py").write_text(written)

    def steps():
        ORIGIN_WORKSPACE.set(str(repo))
        ORIGIN_BRANCH.set("HEAD")
        ctx = SimpleNamespace(outputs={}, trace=[], step="prepare_commit", request="Fix the pauses")
        ctx.outputs["prepare_commit"] = _FLOW["prepare_commit"]("", ctx)
        for step, message in zip(("commit", "commit_again"), messages, strict=False):
            ctx.outputs[step] = message
        ctx.step = "check_message"
        ctx.outputs["check_message"] = _FLOW["check_message"](messages[0], ctx)
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        chosen = _FLOW["choose_message"](messages[-1], ctx, False, ctx.request, rejected := {})
        return json.loads(ctx.outputs["check_message"]), chosen, rejected
    return contextvars.copy_context().run(steps)


def test_a_message_that_names_the_agents_input_goes_back_and_never_reaches_the_history(repo):
    code = "def paused(at):\n    return at > 0\n"
    good = 'Treat "never" as minus infinity in pauses'
    checked, (message, _), rejected = _through_the_steps(repo, code, THINKING, good)
    assert checked["verdict"] == "again" and "recent_subjects and type_prefixes" in checked["problem"]
    assert message == good and rejected["rejected"][0]["message"] == THINKING
    # rejected_message is in the second try's input only
    again = f"{good}\n\nThe rejected_message ended in a question mark."
    _, (message, said), rejected = _through_the_steps(repo, code, THINKING, again)
    assert message.startswith("Add paused to pauses.py") and "rejected_message" in said
    assert len(rejected["rejected"]) == 2 and rejected["written_by"] == "the diff"


def test_a_message_may_name_what_its_change_is_about_and_use_ordinary_words(repo):
    wrong = []
    for written, message in (
            ("def material(recent):\n    return {'recent_subjects': recent}\n",
             "Give the agent recent_subjects\n\nIt had none."),
            ("def paused(at):\n    return at > 0\n",
             "Add a request summary\n\nThe diff and its stat are needed for decisions.")):
        checked, (used, _), rejected = _through_the_steps(repo, written, message)
        if (checked["verdict"], used, rejected) != ("ok", message, {}):
            wrong.append((message, checked, used, rejected))
    assert wrong == []


# ----------------------------
# The commit agent's share of each file
# ----------------------------

def test_every_file_of_a_large_change_is_in_the_agents_input():
    big = "\n".join(f"+def f{n}():\n+    return {n}  # {'x' * 40}" for n in range(2000))
    small = [_diff(f"src/mod{n}.js", f"-let a = {n}\n+let a = {n + 1}") for n in range(40)]
    files = _files("".join([_diff("src/big.py", big, status="new"), _diff("docs/a.md", "+text\n" * 900 + "+## End"), *small]))
    text = cm.digest(files, 24_000)
    assert len(files) == 42 and all(f"--- {f.path} (" in text for f in files)
    assert len(text) <= 25_000
    # The small ones whole, and most of what they leave to the code rather than the docs
    assert "+let a = 40" in text
    assert text.count("+def f") > 100 and text.count("+text") < 700


def test_a_file_that_does_not_fit_shows_its_most_telling_hunks():
    noise = "".join(f"@@ -{n},2 +{n},2 @@\n-    x = {n}\n+    x = {n + 1}\n" for n in range(1, 900, 9))
    diff = _diff("a.py", "+    y = 1", "@@ -1 +1 @@") + noise + "@@ -950,0 +950,2 @@\n+def telling():\n+    return 1\n"
    text = cm.digest(_files(diff), 1500)
    assert "+def telling" in text and "left out" in text and len(text) < 1700


def test_thousands_of_files_are_counted_by_folder():
    files = _files("".join(_diff(f"vendor/f{n}.js", "+x") for n in range(3000)))
    assert len(cm.stat(files)) < 10_000 and "2800 more in vendor/" in cm.stat(files)
    assert len(cm.digest(files, 24_000)) < 26_000


@given(st.lists(st.tuples(st.sampled_from(["a.py", "b/c.go", "d.md", "e.toml", "f.css", "g", "h.lock"]),
                          st.lists(st.tuples(st.sampled_from(" +-"), st.text(max_size=40)), max_size=12)), max_size=6),
       st.integers(20, 120))
def test_any_diff_gets_a_message_that_fits(parts, limit):
    diff = "".join(_diff(path, "\n".join(sign + text for sign, text in lines)) for path, lines in parts)
    files = _files(diff)
    message = cm.describe(files, limit)
    subject, _, body = message.partition("\n")
    assert subject.strip() and (len(subject) <= limit or not files)
    assert not body or body.startswith("\n")
    assert len(cm.digest(files, 2000)) < 6000


# ----------------------------
# A message from the diff
# ----------------------------

def test_only_a_version_bump_says_the_version():
    wrong = []
    for path, old, new, version in (
            ("pyproject.toml", 'version = "0.57.1"', 'version = "0.58.0"', "0.58.0"),
            ("package.json", '  "version": "1.2.3",', '  "version": "1.3.0",', "1.3.0"),
            ("pkg/__init__.py", '__version__ = "1.0"', '__version__ = "2.0"', "2.0"),
            ("pom.xml", "  <version>1.0.0</version>", "  <version>1.1.0</version>", "1.1.0"),
            ("VERSION", "3.1.4", "3.1.5", "3.1.5")):
        diff = _diff(path, f" name\n-{old}\n+{new}") + _diff("CHANGELOG.md", "+## News") + _diff("uv.lock", "-a\n+b")
        if (said := cm.describe(_files(diff), 72)) != f"Bump version to {version}":
            wrong.append((path, said))
    # One among other changes is no bump, nor is another number
    bump = _diff("pyproject.toml", '-version = "1.0"\n+version = "1.1"')
    for diff in (bump + _diff("a.py", "+def fetch():\n+    pass"),
                 bump + _diff("package.json", '-    "react": "18.0.0",\n+    "react": "19.0.0",'),
                 _diff("weights.py", "-    0.5,\n+    0.7,"),
                 _diff("app.toml", '-tls_version = "1.2"\n+tls_version = "1.3"')):
        if "Bump" in (said := _subject(diff)):
            wrong.append((diff, said))
    assert wrong == []


def test_lines_without_end_take_no_time():
    long = ["[" + " " * 50_000, "a" * 50_000, "a " * 25_000, "# " + " #" * 25_000, "version" * 7_000]
    diff = "".join(_diff(path, "\n".join(sign + line for sign in "+-" for line in long))
                   for path in ("a.toml", "b.json", "c.css", "d.md", "E.java", "f.ts"))
    began = time.process_time()
    files = _files(diff)
    cm.describe(files, 72)
    cm.digest(files, 24_000)
    assert time.process_time() - began < 2


# The hunks of three commits whose messages were "Update X and N other files", cut to the lines that matter
START_WORKERS = _diff("prompts/coordinator.prompt", " Write the parts\n-3. **Start workers.** Open a pane.\n"
                      "+3. **Start workers.** Open a pane. Leave out `anchor`.\n 4. **Brief them.** Send each part.")
REPLAY = _diff("core/worktree.py", """ def _replay_after(origin: str, head: str,
-                  verify) -> tuple[str, str]:
+                  verify) -> tuple[str, str, list[str]]:
     def git(*args):
         return run(*args)
+    def pick(*commits):
+        return git("cherry-pick", *commits)
-        picked = git("cherry-pick")
+        conflicts = pick(*commits)
@@ -515,7 +537,12 @@ def merge_flow_branch(
         if base and head:
-            tip, why = _replay_after(head)
+            tip, why, conflicts = _replay_after(head)""")
LANDED = _diff("core/worktree.py", """-def _remove_idle_worktrees(root):
-    return []
+class _Landed:
+    def __init__(self, root):
+        self.root = root
+    def proves(self, tip):
+        return tip in self.root
+class _Runs:
+    def __init__(self):
+        self.runs = {}
+        self.kept = {}
+def _remove_left_worktrees(root, landed):
+    for tree in root:
+        landed.proves(tree)""")


SUBJECTS = [
    (START_WORKERS + _diff("tests/conftest.py", "+    code(1)\n+    code(2)", "@@ -9 +9 @@ def repo(tmp_path):"),
     'Change "Start workers" in coordinator.prompt'),
    (REPLAY + _diff("docs/code.md", "-a\n+b"), "Change _replay_after and merge_flow_branch in worktree.py"),
    (LANDED + _diff("docs/flows.md", "+## What a new run clears away") + _diff("tests/test_tidying.py", "+x\n" * 90),
     "Add _Landed, _Runs and _remove_left_worktrees to worktree.py"),
    # Other languages and kinds of file
    (_diff("srv/main.go", "+func (s *Server) Listen(port int) error {\n+\treturn nil\n+}"), "Add Listen to main.go"),
    (_diff("a.ts", "+export const load = async (id: string) => {\n+  return id\n+}"), "Add load to a.ts"),
    (_diff("a.rs", "-pub fn old(x: u8) -> u8 {\n-    x\n-}"), "Remove old from a.rs"),
    (_diff("A.java", "   public void run(String x) {\n-    a();\n+    b();\n   }"), "Change run in A.java"),
    (_diff("a.rb", " class Cart\n   def total\n-    1\n+    2\n   end\n end"), "Change total in a.rb"),
    (_diff("db/1.sql", "+CREATE TABLE IF NOT EXISTS orders (\n+  id int\n+);"), "Add orders to 1.sql"),
    (_diff("app.toml", " [server]\n-timeout = 5\n+timeout = 9"), "Change timeout in app.toml"),
    (_diff("ci.yml", " jobs:\n+  lint:\n+    runs-on: ubuntu"), "Add lint to ci.yml"),
    (_diff("points.json", "+  [1, 2, 3]"), "Change points.json"),
    (_diff("src/old.py", "-x = 1\n" * 500, status="deleted") + _diff("src/app.py", "+def fetch():\n+    pass"),
     "Remove src/old.py"),
    (_diff("README.md", "+## Install\n+Run it."), 'Add "Install" to README.md'),
    (_diff("docs/new.md", "+# New\n+Text", status="new"), "Add docs/new.md"),
    ("diff --git a/a/x.py b/b/x.py\nsimilarity index 100%\nrename from a/x.py\nrename to b/x.py\n", "Move x.py to b"),
    ("diff --git a/logo one.png b/logo one.png\nindex 1..2 100644\nBinary files a/logo one.png and b/logo one.png differ\n",
     "Change logo one.png"),
    ("".join(_diff(f"web/i18n/{n}.txt", "-a\n+b") for n in "abcd"), "Change 4 files in web/i18n"),
]


def test_a_message_from_the_diff_names_what_changed_in_any_language():
    assert [(subject, said) for diff, subject in SUBJECTS if (said := _subject(diff)) != subject] == []


def test_a_message_from_the_diff_lists_what_each_file_changes():
    many = "".join(_diff(f"docs/d{n}.md", "-a\n+b") for n in range(14))
    lines = cm.describe(_files(LANDED + many), 72).splitlines()
    assert lines[1] == "" and lines[2].startswith("- core/worktree.py: adds _Landed, _Runs, _remove_left_worktrees; removes")
    assert lines[-1] == "- 5 more in docs/" and len(lines) == 13


def test_a_message_from_the_diff_has_a_type_where_the_repository_uses_them():
    write = _FLOW["_message_from_diff"]
    recent = ["feat(api): add a", "fix: mend b"]
    assert write(_files(LANDED), "", recent).startswith("feat: add _Landed")
    assert write(_files(_diff("README.md", "+## Install")), "", recent).startswith('docs: add "Install"')


# ----------------------------
# Which messages count
# ----------------------------

# The step's input, the messages that count and the step that failed
ATTEMPTS = [
    ("first", ["first"], ""),                       # a flow of the person's own, without the check
    ('{"verdict": "ok"}', ["first"], ""),
    ("second", ["first", "second"], ""),
    ("Step 'commit' failed: no key", [], "Step 'commit' failed: no key"),
    ("Step 'commit_again' failed: no key", ["first"], "Step 'commit_again' failed: no key"),
    ("Step 'check_message' failed: a bug", ["first"], "Step 'check_message' failed: a bug"),
    (json.dumps({"needed": False}), [], ""),        # an earlier commit's messages aren't this one's
]


def test_only_this_commits_messages_are_used():
    ctx = SimpleNamespace(outputs={"commit": "first", "check_message": '{"verdict": "ok"}', "commit_again": "second"})
    assert [text for text, attempts, failed in ATTEMPTS
            if _FLOW["_commit_attempts"](text, ctx, False) != (attempts, failed)] == []


def test_the_first_round_since_the_last_commit_says_what_the_change_is_for():
    trace = [{"step": s, "output": o} for s, o in [
        ("lead", "Added a"), ("merge", '{"verdict": "fix"}'), ("lead", "Added b"), ("merge", '{"verdict": "recheck"}'),
        ("check", "x"), ("lead", "Fixed a finding")]]
    assert _FLOW["_lead_rounds"](SimpleNamespace(trace=trace)) == ["Added b", "Fixed a finding"]


# ----------------------------
# Commits the agent makes itself
# ----------------------------

def test_commits_name_modulus_as_co_author_not_author(repo):
    with_coauthor = code("with_coauthor")
    trailer = "--trailer 'Co-authored-by: Modulus <modulus@flybyrobotics.com>'"
    assert with_coauthor('git commit -m "Fix add"') == f'git commit {trailer} -m "Fix add"'
    assert with_coauthor("git add -A && git -c core.editor=true commit -qm x") == \
        f"git add -A && git -c core.editor=true commit {trailer} -qm x"
    assert with_coauthor("git status") == "git status" and with_coauthor("git commit-tree x") == "git commit-tree x"
    # A real commit: the person stays the author and committer, Modulus is the co-author
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    with asking(lambda question, choices: "yes"):
        code("run_command")('git -c user.name=Person -c user.email=p@x.org commit -qam "Fix add"')
    log = subprocess.run(["git", "log", "-1", "--format=%an|%cn|%B"], cwd=repo, capture_output=True, text=True).stdout
    assert log.startswith("Person|Person|Fix add") and "Co-authored-by: Modulus <modulus@flybyrobotics.com>" in log


def test_a_commit_message_from_a_file_keeps_dollar_signs_and_gets_the_trailer(repo):
    message = "Show -$0.42, not $-0.42\n\nThe shell would turn $0 and $- into its own name and flags."
    code("write_file")(".git/MODULUS_COMMIT_MSG", message)
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return a + b\n")
    with asking(lambda question, choices: "yes"):
        code("run_command")("git add pkg/calc.py && git -c user.name=P -c user.email=p@x.org commit -q -F .git/MODULUS_COMMIT_MSG")
    log = subprocess.run(["git", "log", "-1", "--format=%B"], cwd=repo, capture_output=True, text=True).stdout
    assert log.startswith("Show -$0.42, not $-0.42\n\nThe shell would turn $0 and $- into its own name and flags.")
    assert "Co-authored-by: Modulus <modulus@flybyrobotics.com>" in log
