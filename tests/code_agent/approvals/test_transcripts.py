# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Claude Code's transcripts: the first read in a session asks, whatever allows other reads, and only the person says yes."""
import json
import os
import re
from functools import partial

import pytest
from code_tools import state
from code_tools.coordination import rex

from modulus.core import settings
from modulus.core.approvals.scope import Scope, with_scope
from modulus.core.resources.human import PERSON, Answer, asking
from modulus.core.resources.inbox import TaskInbox, with_inbox
from modulus.core.sessions import bus
from tests.support.approvals import SESSION, Person, all_decisions, decisions, mode, never_asked, says, write_rules
from tests.support.python_process import run_python
from tests.support.tool_parts import code, shell

TRANSCRIPTS = "transcripts:claude"

# Commands are two spaces or a line apart
READS = """\
cat ~/.claude/projects/-x/a.jsonl  ls $HOME/.claude/projects  ls "${HOME}/.claude/projects"  ls HOME_IS/.claude/projects
cat ../home/.claude/projects/-x/a.jsonl  cat kept/-x/a.jsonl  ls linked/projects  CAT=1 head ~/.Claude/Projects/-x/a.jsonl
head < ~/.claude/projects/-x/a.jsonl  head ~/.cl*/proj*/*/*.jsonl  head ~/.claude/{projects,skills}/a  grep -r plan ~
rg plan ~/.claude  ls -R ~/.claude  find /  tar -C ~ -cf all.tar .claude  cp -r ~/.claude there  ln -s ~/.claude there
cd ~ && grep -r plan  cd && rg plan  cd ~; cat .claude/projects/-x/a.jsonl  cd ~/.claude && ls projects
cd ~/.claude/projects  (cd ~/.claude/projects; ls)  echo $(cat ~/.claude/projects/-x/a.jsonl)
D=~/.claude; cat $D/projects/-x/a.jsonl  for f in ~/.claude/projects/*; do cat $f; done
sudo cat ~/.claude/projects/-x/a.jsonl  bash -c 'cat ~/.claude/projects/-x/a.jsonl'  echo ~/.claude/projects/-x/a.jsonl | xargs cat
bash <<< 'grep -r plan ~'  git grep --no-index plan ~  grep -d recurse plan ~  rg --files ~  grep -re plan ~  cp -t there -r ~
grep -r < ~/.claude/projects/-x/a.jsonl plan
python3 -c "import os; print(os.listdir(os.path.expanduser('~/.claude') + '/projects'))"
uv run python -c "from pathlib import Path; print(list((Path.home() / '.claude' / 'projects').iterdir()))\""""

OTHERS = """\
ls  ls ~  ls ~/.claude  cat ~/.claude/settings.json  cat ~/.claude/skills/a/SKILL.md  grep -rn '.claude/projects' docs
git status && git log --oneline  rg plan docs  cd docs && rg plan  cd ~/src && rg plan  find . -name '*.py' | xargs grep plan
ssh box 'ls ~/.claude/projects'  python -m pytest -q  for f in docs/*; do cat $f; done  git commit -F message.txt
rg "// TODO" docs  rg "https://" docs  grep -rn "foo$" .claude/skills  rg "~/.claude/projects" docs  cp notes.txt ~/  mv notes.txt ~
scp notes.txt box:~/  git commit -m "Ask about // and ~/.claude/projects\""""


@pytest.fixture
def kept(repo, tmp_path, monkeypatch):
    """A home folder with a transcript in it, two links to it in the workspace, and the commands that ran."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "modulus"))
    file = tmp_path / "home/.claude/projects/-x/a.jsonl"
    file.parent.mkdir(parents=True)
    file.write_text("the plan\n")
    (repo / "kept").symlink_to(file.parent.parent)
    (repo / "linked").symlink_to(tmp_path / "home/.claude")
    ran = []
    monkeypatch.setattr(shell, "run_process", lambda command, *_, **__: ran.append(command) or (0, ""))
    return file, ran


def commands(text):
    return re.split(r"  |\n", text)


def outcome(read):
    try:
        return str(read())
    except ValueError as exc:
        return str(exc)


@pytest.mark.parametrize("value", ["allow", "auto"])
def test_every_way_to_read_them_asks_whatever_is_allowed(repo, kept, panes, monkeypatch, classifier, value):
    """Commands that name the folder in any form, and every file tool: with rules, an added folder and a @scope that allow them."""
    file, ran = kept
    mode(monkeypatch, value)
    classifier(says("allow"))
    write_rules('allow = ["*", "read: ~/**", "write: ~/**", "rex:*"]\n')
    settings.set_var("CODE_ADDED_DIRS", str(file.parents[3]))
    monkeypatch.setattr(rex, "_shows_connect", lambda *_: None)
    monkeypatch.setattr(rex, "_pane_id", lambda target, *_: target)
    rex.rex_panes.add("block:1")
    monkeypatch.chdir(repo)
    ways = {command: partial(shell.run_command, command)
            for command in commands(READS.replace("HOME_IS", str(file.parents[3])))}
    for tool, *args in (("read_file", str(file)), ("read_file", "kept/-x/a.jsonl"), ("search", "plan", "~/.claude/projects"),
                        ("search", "plan", "~"), ("list_files", "**/*.jsonl", "~/.claude"), ("outline", str(file)),
                        ("edit_file", str(file), "the plan", "a plan")):
        ways[f"{tool} {args}"] = partial(code(tool), *args)
    ways |= {"run_python": partial(shell.run_python, f"print(open({str(file)!r}).read())"),
             "background": partial(shell.run_command, "tail -f ~/.claude/projects/-x/a.jsonl", background=True),
             "heredoc": partial(shell.run_command, "bash <<'EOF'\ngrep -r plan ~\nEOF"),
             "open_terminal": partial(rex.open_terminal, "ls ~/.claude/projects"),
             "send_terminal": partial(rex.send_terminal, "block:1", "ls .claude/projects")}
    wrong = []
    with with_scope(Scope(folders=(file.parents[3],))):
        for way, read in ways.items():
            with asking(person := Person("no")):
                said = outcome(read)
            if [choices for _, choices in person.asked] != [["yes", f"{SESSION}: Claude Code's transcripts", "no"]] \
                    or person.only_theirs != [True] or "declined" not in said:
                wrong.append((way, person.asked, said))
    assert not wrong and not ran and not [args for args in panes if args[1] in ("send", "split", "new-tab")]
    with asking(never_asked):
        for command in commands(OTHERS):
            shell.run_command(command)
    assert len(ran) == len(commands(OTHERS)) == 23 and len(ways) == 51


def test_a_yes_for_the_session_is_logged_and_ends_with_it(repo, kept, monkeypatch):
    """For an ordinary command too: neither is written to the rules, so another session asks again."""
    file, ran = kept
    mode(monkeypatch, "ask")
    with asking(once := Person("yes")):
        for _ in range(2):
            assert "the plan" in code("read_file")(str(file))
    assert len(once.asked) == 2 and not state.approved_keys    # a plain yes is for that read alone
    with asking(person := Person(SESSION)):
        code("read_file")(str(file))
        shell.run_command("make it")
    assert len(person.asked) == 2 and state.approved_keys == {TRANSCRIPTS, "make it"}
    with asking(never_asked):
        code("read_file")(str(file))
        shell.run_command("cat ~/.claude/projects/-x/a.jsonl && make it")
    reads = [entry for entry in all_decisions() if TRANSCRIPTS in entry["keys"]]
    assert [(entry["outcome"], entry.get("by")) for entry in reads] == [("allowed", None)] * 3 + [("allowed", "session")] * 2
    assert "a.jsonl" in json.dumps(reads[-1]) and not list((file.parents[4] / "modulus").rglob("permissions.toml"))
    another = run_python("-c", """
from code_tools.approvals import permissions, transcripts
from code_tools.shell.approval import _approve
print(permissions.permit(transcripts.transcripts_action("x")))
print(_approve("make it"))""", env={**os.environ, "CODE_WORKSPACE": str(repo)}, code_tools=True, cwd=repo)
    assert another.stdout.count("no one can") == 2 and "None" not in another.stdout, another    # what was refused, and why


def test_a_worker_leaves_it_to_the_person_whoever_else_says_yes(repo, kept, monkeypatch):
    got = []
    box = TaskInbox(got.append)
    monkeypatch.setattr(bus, "coordinator_of", lambda *_: bus.Coordinator("boss", live=True))
    with with_inbox(box), asking(never_asked):
        for by, allowed in (("session:boss", False), (PERSON, True)):
            assert "waiting" in outcome(lambda: code("read_file")(str(kept[0])))
            [question] = box.kept_questions()
            assert question.info["person_only"]
            box.answer_question(question.id, Answer(SESSION, by))
            assert ("allowed this" in got[-1]) is allowed is bool(state.approved_keys), got
    assert [entry["outcome"] for entry in decisions()] == ["pending", "declined", "pending", "allowed"]
