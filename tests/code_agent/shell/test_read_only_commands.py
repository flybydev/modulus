# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Which shell commands only read, and so run without a question: loops, variables, settings and what looks like them."""

import shutil
import subprocess

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.human import asking
from tests.support.tool_parts import shell

load_function(f"{HOME_TEMPLATE}/functions/code.run_command")    # puts code_tools within reach

from code_tools.approvals import permissions  # noqa: E402

# The fixtures only set up a folder and an empty home, the same for every example
PROPERTY = settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])

READS = [
    'for f in a b; do git log -1 -- "$f"; done',
    "for f in a b\ndo\n  git log -1 -- $f\ndone",
    'while read l; do grep -c x "$l"; done < pkg/list.txt',
    'git ls-files | while IFS= read -r f; do wc -l "$f"; done | sort -n',
    'for f in $(git ls-files); do head -1 "$f"; done',
    'for f in pkg/*.py; do sed -n 1,3p "$f"; echo ---; done 2>/dev/null',
    'for d in a b; do for f in x y; do cat "$d/$f"; done; done',
    'for f in a b; do echo "$(git log -1 -- "$f")" || continue; done',
    "git log --oneline | grep fix | head -3",
    "FOO=bar git log -1", "FOO=bar PYTHONPATH=src grep x y", "PYTHONPATH=src python -m pytest -q",
    "cd pkg && grep -rn x . | head", "cd /etc && ls", "cd pkg && ls > out.txt",
    "ruff check .", "ruff check src /tmp/x.py", "python -m ruff check pkg", "uv run ruff format --check .",
    "ruff format --diff a.py", "pyright pkg/calc.py", "ruff --version",
    "modulus answer 3f2a", "modulus events 3f2a --transcripts | head -3", "modulus events --list",
    "rex capture -b block:7 --trim | tail -5", "rex capture --format=text",
    'd=$(mktemp -d) && ls "$d" && rm -rf "$d"', 'd="$(mktemp -d -t demo)"; git status; rm -r -f ${d}',
    "a=$(mktemp -d); b=`mktemp -d`; rm -rf $a $b",
    "grep ';' pkg/calc.py", "grep 'x=1' pkg/calc.py | sort 2>&1", "ls missing 2> /dev/null", "echo hi >&2", "echo 5 >&2", "X=pkg; ls $X", "X=pkg; find $X -name '*.py'", "ls # the files",
]

READS += [
    # Options that only read, for the programs whose other options don't
    "sed 's/a b/c/g; s|x|y|' pkg/calc.py", "sed -n '/def/,/return/p' pkg/calc.py", "sed -nE -e '$p' -e 2,5p pkg/calc.py",
    "sed '/^#/d;/^$/d' pkg/calc.py", "n=5; sed -n \"${n}p\" pkg/calc.py", "sort -k2 -u pkg/list.txt | uniq -c", "uniq -c x",
    "rg --pretty -n 'a{1,2}' pkg", "tree -L 2", "find . -type f -newer x", "git ls-files --others", "git diff --ours",
    "git grep -n add", "git remote -v", "git reflog", "/usr/bin/grep x y", "npx eslint src", "npx tsc --noEmit", "go fmt ./...",
    # What prints no option: names of files, commits and branches
    "F=$(git ls-files | grep calc.py); echo $F", "F=$(git diff --name-only | grep py); ruff check $F", "ruff check $(git ls-files -m | grep '\\.py$' | sort -u)",
    "for f in $(git diff --name-only main); do ruff check $f; done", "B=$(git merge-base main HEAD); git diff $B..HEAD",
    "for c in $(git log --format=%h -5); do git show --stat $c; done", "git log $(git branch --show-current)",
    # After -- it's a path
    "while read f; do ruff check -- $f; git log -1 -- $f; done < list",
]

# Options that write a file or run a program, each of them also in a loop
WRITES = [
    "sed -i s/x/y/ f", "sed -Ei s/x/y/ f", "sed -ni p f", "sed --in-place=.b s/x/y/ f", "sed --in-pl s/x/y/ f",
    "sed -I '' s/x/y/ f", "sed s/x/y/ f -i", "sed 's/x/y/w out' f", "sed -n 'w out' f", "sed '1e id' f", "sed s/x/id/e f",
    "sed -n -e p -e 'w out' f", "sed -f script f", "sort -o f x", "sort -uo f x", "sort --output=f x",
    "sort --compress-program=./x f", "find . -fprintf f x", "find . -fprint0 f", "find . -fls f", "find . -okdir x",
    "rg --pre ./x.sh y", "rg --pre=./x.sh y", "rg --hostname-bin ./x y", "uniq a f", "uniq -c a f", "tree -o f",
    "git diff --output=f", "git log --outp f", "git grep -O./x y", "git grep --open-files-in-pager=./x y",
    "git reflog expire --all", "git remote -v update", "npx eslint --fix f", "eslint -o f src", "pyright --createstub x",
    "./ls", "/tmp/x/cat f", "pkg/git log",
]
LOOPED = [form for command in WRITES for form in (command, f"for f in a b; do {command}; done")] + [
    'for f in a b; do sed -Ei s/x/y/ "$f"; done', 'for f in a; do sort -o "$f" x; done', 'for f in a; do uniq x "$f"; done',
    "FOO=bar rg --pre ./x.sh y", "FOO=bar ./ls", "for d in a b; do go fmt ./$d; done", "for x in fmt; do cargo $x; done",
]

# Any text could be an option
UNSURE = [f"{program} {text}" for program in ("ruff check", "python -m ruff check", "uv run ruff check", "git diff", "sort",
                                              "rg x", "tree", "uniq", "npx eslint", "pyright")
          for text in ("$(echo --fix)", "$(cat options)")] + [
    "while read o; do ruff check $o; done < opts.txt", 'while read o; do git diff "$o"; done < opts.txt',
    "F=$(echo --fix); ruff check $F", "for f in $(cat list); do ruff check $f; done", "ruff check $UNSET",
    "ruff check $(git diff --name-only; echo --fix)", "ruff check $(git diff --name-only | grep -o -e --fix)",
    "ruff check $(git diff --name-only | grep x options)", "ruff check $(git diff --name-only --line-prefix=--fix)",
    "ruff check $(git ls-files --format=--fix)", "X=--format=--fix; ruff check $(git ls-files $X)",
    "ruff check $(git log --format=--fix)", "ruff check $(git ls-files && sort)",
]

ASKS = [
    *LOOPED, *UNSURE,
    # A loop that does more than read
    'for f in a b; do rm "$f"; done', "for f in a; do ls $f > out; done", "for f in a; do ./x.sh $f; done",
    "for f in $(rm x); do ls $f; done", "while rm x; do ls; done", "until curl x; do ls; done",
    "for f in a; do ls; done; rm x", "for f in a; do ls; done && rm x", "for f in a; do ls",
    # What a loop's variable holds is the program, or an option
    "for c in log push; do git $c; done", "for f in -delete; do find . $f; done", "for f in delete; do find . -$f; done",
    "for f in -*; do find . $f; done", "while read l; do $l; done < cmds", "while read l; do find . $l; done < cmds",
    # ... or something bash evaluates
    "while read x; do echo $[x]; done < f", "while read x; do echo ${a[x]}; done < f",
    # A loop over a variable that programs read
    "for PATH in /tmp/x; do git log; done", "for GIT_PAGER in x; do git log; done", "while read PATH; do ls; done",
    # Variables that hide an option or a program
    'X=". -delete"; find $X', 'for f in ". -delete"; do find $f; done', "for i in 1 2; do $X rm y; X=ls; done",
    "X=-delete; find . $X", "X=a; X=-delete; find . $X", "X=-delete; echo $(find . $X)", "find . $UNSET-delete",
    "find . ${UNSET:--delete}", "find . {-delete,}", "false && X=ls; $X rm y", "$X rm y; X=ls", "X=ls | true; $X rm y",
    "for i in a; do X=ls; done; $X rm y", "false && X=log; git $X push", "X=a; echo ${X:=b}; find . $X -$X",
    # Words that only look like they set the variable
    "'X=ls'; $X rm y", "\\X=ls; $X rm y", '"X"=ls; $X rm y', "ls # ; X=ls\n$X rm y", "FUNCNAME=ls; $FUNCNAME rm y",
    "_=ls; $_ rm y", "BASHPID=ls; $BASHPID rm y",
    "find . $@-delete", "find . $*-delete", "find . $!-delete", "for f in ./a*; do find $f; done",
    # Settings that change what runs
    "MAGIC=x file y", "COMMAND_MODE=legacy ps -e", "TOOLCHAINS=x git log", "SSH_AUTH_SOCK=x git log",
    "PATH=x ls", "LD_PRELOAD=x ls", "DYLD_INSERT_LIBRARIES=x ls", "PYTHONSTARTUP=x ls", "GIT_SSH=x git log",
    "GIT_PAGER=x git log", "PAGER=x git log", "HOME=x git log", "RIPGREP_CONFIG_PATH=x rg y", "FOO=a/b git log",
    "FOO=$UNSET git log", "FOO=bar rm x", "FOO=bar make", "UPDATE_GOLDENS=1 pytest", "PATH+=:/tmp/evil/ls; git status",
    # Files written where a cd led
    "cd /etc && echo x > hosts", "cd /etc && echo $(echo x > hosts)", "X=cd; $X /etc && echo x > hosts",
    "cd .git && echo x > config", "cd /etc && echo a2>&1x", "git branch 5 > /dev/null", "git branch 5 >&2", "ls >& out", "ls &>> out",
    # Tools that write, answer or act elsewhere
    "ruff check --fix .", "F=--fix; ruff check $F", "for f in --fix; do ruff check $f; done", "ruff format .",
    "ruff format pkg -- --check", "python -m ruff format .", "uv run ruff check --fix", "ruff clean",
    "ruff check --config fix=true .", "ruff check @args.txt", "ruff check --output-file x .", "ruff check --add-noqa .",
    "modulus answer 3f2a yes", "modulus answer 3f2a q1 yes", "modulus answer $UNSET", "for q in a; do modulus answer 3f2a $q; done",
    "modulus events -o x", "modulus events --output=x", "modulus send 3f2a hi", "modulus stop 3f2a",
    "rex send -b 1 ls", "rex capture -S other -b 1", "rex kill", "rex capture -b $UNSET",
    # Not the folder this command made, or not only that
    'd=$(mktemp -d) && rm -rf "$d/.."', "d=$(mktemp -d); rm -rf $d $HOME", "d=$(mktemp -d); rm -rf $d/x",
    'd=$(mktemp -d); rm -rf "$d" src', 'false && d=$(mktemp -d); rm -rf "$d" src', "d=$(mktemp -d); rm -rf ${d}x", "d=$(mktemp -d); rm -rf '$d'", "d=$(mktemp -d); rm -rf \\$d",
    "d=$(mktemp -d); d=pkg; rm -rf $d", "d=$(mktemp -d); d+=/../pkg; rm -rf $d", "d=$(mktemp -d); d[0]=/x/ls; rm -rf $d",
    "d=$(mktemp -d); for d in pkg; do rm -rf $d; done", "d=$(mktemp -d); while read d; do rm -rf $d; done < f",
    'd=$(mktemp -d); rm -rf "$d" ">" pkg', "d=$(mktemp -d)/..; rm -rf $d", "d=$(mktemp -d; echo pkg); rm -rf $d",
    "d=$(echo pkg); rm -rf $d", "d=pkg; rm -rf $d", "rm -rf $UNSET", "d=$(mktemp -d); make && rm -rf $d", "mktemp x",
    "rm -rf \ue001",    # the mark that stands for such a folder, written out
    # Words the shell reads in another way than they look
    "git log |& rm x", "ls # it's\nrm x\n# '", "echo $'\\'' ; rm x; echo '", "find . -del\\\nete",
    "ls # <<'E'\nrm x\nE", "ls # list\nrm -rf pkg", "ls & rm x", "(rm x)", "npx create-react-app foo",
    "git ls-files | xargs rm", "find . -exec ls {} +", "echo `rm x`", 'echo "$(rm x)"',
]


def test_a_command_that_only_reads_runs_without_a_question(repo):
    wrong = []
    for command in READS:
        shell._approved.clear()
        try:
            safe = shell.command_is_safe(command)
        except Exception as e:
            safe = repr(e)
        if safe is not True:
            wrong.append(f"{command!r}: {safe}")
    assert not wrong, "should run without a question (command_is_safe True):\n" + "\n".join(wrong)


def test_a_command_that_looks_like_reading_and_isnt_asks(repo):
    wrong = []
    for command in ASKS:
        shell._approved.clear()
        try:
            safe = shell.command_is_safe(command)
        except Exception as e:
            safe = repr(e)
        if safe:
            wrong.append(f"{command!r}: {safe}")
    assert not wrong, "should ask (command_is_safe False):\n" + "\n".join(wrong)


def test_a_loop_runs_through_the_tool_in_ask_mode_and_its_near_miss_asks(repo, monkeypatch):
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    asked = []
    with asking(lambda question, choices: asked.append(question) or "no"):
        out = shell.run_command('for f in pkg/calc.py; do FOO=bar grep -c def "$f"; done')
        out += shell.run_command('d=$(mktemp -d) && cd "$d" && pwd && rm -rf "$d" && ls "$d" 2>&1 || echo gone')
        assert not asked and "exit code 0" in out and "gone" in out
        with pytest.raises(ValueError):
            shell.run_command('for f in pkg/calc.py; do rm "$f"; done')
    assert len(asked) == 1 and (repo / "pkg/calc.py").exists()


@pytest.mark.parametrize("command", ["P=printf; d=$(mktemp -d); $P -v d %s pkg; rm -rf $d",
                                     "d=$(mktemp -d); command printf -v d %s pkg; rm -rf $d",
                                     "command cd /etc && echo x > hosts"])
def test_an_allowed_program_that_sets_a_variable_or_folder_isnt_followed_blindly(repo, command, monkeypatch):
    monkeypatch.setenv("CODE_APPROVALS", "ask")    # auto mode sets `command *` aside
    file = permissions._user_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text('allow = ["printf", "command *"]\n')
    assert shell.command_is_safe("printf x") and shell.command_is_safe("command printf x")
    assert not shell.command_is_safe(command)


def test_what_a_loop_needs_approval_for_is_the_command_in_it(repo):
    assert shell.command_action("for f in a b; do make $f; ls $f; done").keys == ("make a", "make b")
    shell._approved.update(["make a", "make b"])
    assert shell.command_is_safe("for f in a b; do make $f; done")
    assert not shell.command_is_safe("for f in a c; do make $f; done")
    # Text nobody has seen isn't covered by an answer for the program
    assert not shell.command_is_safe("while read f; do make $f; done < list")


@pytest.mark.parametrize("command", [
    "for f in a; do git log $f; done", "for c in log; do git $c; done", "while git log; do ls; done",
    "FOO=bar git log", "CI=1 git log", "for f in a; do git log; done > out"])
def test_a_deny_rule_reaches_into_loops_and_behind_settings(repo, command):
    file = permissions._user_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text('deny = ["git log"]\n')
    assert shell.denied_by(command) == "git log"


def test_deleting_a_folder_of_its_own_keeps_to_a_deny_rule(repo):
    file = permissions._user_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text('deny = ["rm -rf *"]\n')
    assert shell.denied_by('d=$(mktemp -d); rm -rf "$d"') == "rm -rf *"


@pytest.mark.parametrize("tmpdir", ["/tmp/my files", "/tmp/*", "tmp"])
def test_a_temp_folder_whose_path_isnt_plain_isnt_deleted_unasked(repo, monkeypatch, tmpdir):
    monkeypatch.setenv("TMPDIR", tmpdir)
    assert not shell.command_is_safe("d=$(mktemp -d); rm -rf $d")


@pytest.mark.parametrize("command", ["for f in .env; do cat $f; done", "cat .env; ls", "cat .env|head"])
def test_a_secret_file_before_a_separator_is_seen(command):
    assert shell._secrets_in(command) == ".env"


WRAPPERS = ["for f in a b; do {}; done", "for f in $(git ls-files)\ndo {}\ndone", "while read l; do {}; done < list",
            "while {}; do ls; done", "git status | {}", "{} | head", "FOO=bar {}", "PYTHONPATH=src {}", "cd pkg && {}",
            "ls; {}", "X=a; {}", "d=$(mktemp -d); {}; rm -rf $d", "echo $({})", "true && {} || true"]


@PROPERTY
@given(st.sampled_from(ASKS), st.lists(st.sampled_from(WRAPPERS), min_size=1, max_size=3))
def test_wrapping_a_command_that_asks_never_makes_it_read_only(repo, command, wrappers):
    for wrapper in wrappers:
        command = wrapper.replace("{}", command)
    assert not shell.command_is_safe(command), command


# Pieces of commands, put together in any order: what bash makes of them is the measure
PIECES = ["ls", "rm x", "find . ", "git ", "git log ", "ruff check ", "push", "-delete", "--fix", "X=rm", "X=-delete", "X=a",
          "X=$(echo rm)", "X=$(mktemp -d)", "X=$(echo --fix)", "rm -rf $X", "$X", "${X}", '"$X"', "'$X'", "-$X", "$X-delete", "$Y", "$(echo -delete)",
          "`echo push`", "for X in a -delete; do ", "for X in rm log push; do ", "while read X; do ", "do ", "; done", "done",
          "false && ", " && ", " || ", " | ", "; ", "\n", " ", "'", '"', "#", " # ", "\\", "\\\n", "$'", "|&", "{", "}", "FOO=bar ",
          "echo ", "echo '", "<<'E'\n", "\nE\n", "X+=/ls", "cd / ", "break", "true"]
PARTS = ["ls", "ls $X", "find . $X", "find . $Y$X", "git $X", "git log $X", "ruff check $X", "$X", "$X rm x", "rm -rf $X", "X=a",
         "X=ls", "X=log", "X=-delete", "X=--fix", "X=$(echo rm)", "X=$(mktemp -d)", "Y=$X", "Y=ls", "false", "true", "echo $(find . $X)",
         "FOO=bar find . $X", "for X in a log", "for X in push -delete", "for Y in $X a", "while read X", "do ls", "do find . $X",
         "do X=log", "do git $X", "done", "done", "echo '", "# it", "' x", "echo \"$X\"",
         "X=$(echo --fix)", "X=$(git diff --name-only)", "X=-o", "sort $X", "do ruff check $X", "do sort -u $X",
         "'X=ls'", "\\X=ls", "ls # ; X=ls", "find . $@-delete", "git log 2>&1"]
COMMANDS = (st.lists(st.sampled_from(PIECES), min_size=1, max_size=9).map("".join)
            | st.lists(st.tuples(st.sampled_from(PARTS), st.sampled_from(["; ", "; ", "\n", " && ", " || ", " | "])),
                       min_size=1, max_size=7).map(lambda parts: "".join(a + b for a, b in parts).rstrip(" ;&|\n")))
STUBS = ["sort", "ls", "rm", "find", "git", "ruff", "a", "x", "log", "push"]


@pytest.fixture
def stubs(tmp_path):
    """A folder of programs that only write down how they were called, and mktemp, which says it made /made."""
    folder = tmp_path / "bin"
    folder.mkdir()
    for name in STUBS:
        (folder / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{tmp_path}/calls"\n')
        (folder / name).chmod(0o755)
    (folder / "mktemp").write_text("#!/bin/sh\necho /made\n")
    (folder / "mktemp").chmod(0o755)
    return folder


def _harm(call):
    program, *args = call.split()
    return (program in ("x", "a", "push", "log") or (program == "rm" and (set(args) - {"-rf", "/made"}))
            or (program == "find" and "-delete" in args) or (program == "git" and args[:1] == ["push"])
            or (program == "ruff" and "--fix" in args) or (program == "sort" and "-o" in args))


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
@PROPERTY
@given(COMMANDS)
@example("X=-delete; find . $X")
@example("for X in a -delete; do find . $X; done")
@example("X=$(mktemp -d); rm -rf $X")
@example("ls # it's\nrm x\n# '")
@example("false && X=a; $X rm x")
def test_bash_never_does_harm_with_a_command_that_runs_unasked(repo, stubs, tmp_path, command):
    if not shell.command_is_safe(command):
        return
    calls = tmp_path / "calls"
    calls.write_text("")
    subprocess.run([shutil.which("bash"), "-c", command], cwd=repo, env={"PATH": str(stubs)}, capture_output=True,
                   input=b"rm\n-delete\npush\n--fix\n-o\n", timeout=10)
    assert not [call for call in calls.read_text().splitlines() if _harm(call)], command
