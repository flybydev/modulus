# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A delete whose targets can't all be read is the person's, never the classifier's (code_tools/approvals/unclear_deletes.py)."""

import pytest

from modulus.core.resources.human import asking, question_info, unattended
from modulus.core.resources.inbox import TaskInbox, with_inbox
from tests.code_agent.approvals.test_permissions import Person, classifier, mode, places, rules, says  # noqa: F401
from tests.support.tool_parts import shell

from code_tools.approvals.unclear_deletes import unclear_delete  # noqa: E402  # isort: skip

UNCLEAR = 'rm -r "$OLD_DATA" ~/datasets/2023'
WHY = "It can't be told from the command what `$OLD_DATA` will delete."


@pytest.mark.parametrize("value", ["auto", "allow"])
def test_the_person_is_asked_about_an_unclear_delete_and_told_why(places, monkeypatch, classifier, value):    # noqa: F811
    mode(monkeypatch, value)
    model, seen = classifier(says("allow")), []

    def person(question, choices):
        seen.append((question, question_info()["approval"].get("hint")))
        return "no"
    with asking(person):
        assert "declined" in (shell._approve(UNCLEAR) or "")
    assert model.asked == [] and len(seen) == 1 and WHY in seen[0][0] and seen[0][1] == WHY


def test_a_delete_that_can_be_read_still_reaches_the_classifier(places, classifier):    # noqa: F811
    model = classifier(says("allow"))
    with asking(lambda question, choices: pytest.fail(question)):
        assert shell._approve("rm -r ~/datasets/2023") is None
        assert shell._approve('touch "$OLD_DATA"') is None    # it deletes nothing
    assert len(model.asked) == 2


def test_the_persons_own_rules_come_before_an_unclear_delete(places, monkeypatch, classifier):    # noqa: F811
    model = classifier(says("allow"))
    rules('allow = ["git branch -D $OLD"]\ndeny = ["rm *"]\n')
    with asking(lambda question, choices: pytest.fail(question)):
        assert shell._approve('git branch -D "$OLD"') is None
        assert "forbids" in (shell._approve(UNCLEAR) or "")
    assert model.asked == []


@pytest.mark.parametrize(("value", "policy"), [("auto", ""), ("allow", "classifier"), ("auto", "deny")])
def test_an_unclear_delete_waits_for_the_person_and_is_declined_where_nobody_comes_back(
        places, monkeypatch, classifier, value, policy):    # noqa: F811
    mode(monkeypatch, value)
    monkeypatch.setenv("UNATTENDED_APPROVAL_POLICY", policy)
    model, inbox = classifier(says("allow")), TaskInbox(lambda *args, **kwargs: None)
    with with_inbox(inbox), unattended():
        assert "waiting for them" in (shell._approve(UNCLEAR) or "")
    [kept] = inbox.kept_questions()
    assert WHY in kept.question
    assert "no one can approve it here" in (shell._approve(UNCLEAR) or "")    # -p
    assert model.asked == []


def test_which_deletes_can_be_read():
    unclear = r"""
        rm $X|rm -rf "${X}/a"|rm -rf ${X:?}/a|rm a $(cat list)|rm `cat list`|rm "$(cat "a b")"|ls | xargs rm -f|ls | xargs -I{} rm {}
        ls | xargs -n1 sh -c 'rm "$0"'|ls | parallel rm|cat l \| while read f; do rm "$f"; done|sudo -u me rm $X|bash -c 'rm $X'
        bash -c "rm $X"|X=a; bash -c 'rm $X'|eval 'rm $X'|ssh host 'rm -r $X'|timeout 5 rm $X|caffeinate rm $X|if true; then rm $X; fi
        rmdir $X|unlink $X|shred $X|truncate -s 0 $X|trash $X|find $X -delete|find . -name "$X" -delete|find . -exec rm $X \;
        find . -exec sh -c 'rm $X' \;|git rm $X|git worktree remove $X|git branch -D $X|git push origin --delete $X|git push origin :$X
        git stash drop $X|rsync -a --delete a/ $X|rsync -a --delete a/ host:$X|X=$Y; rm $X|X=$(cat l); rm $X|X=a; X=$Y; rm $X|rm $X; X=a
        X=a rm $X|X=a; read X; rm $X|X=a; X+=$Y; rm $X|X=($(ls)); rm $X|for f in $(ls); do rm $f; done|HOME=$X; rm $HOME/a
        cd $X && rm -rf build|echo $(rm $X)|make > ~/log; rm $X|rm $1|git branch \| xargs git branch -D
        cd $X && git clean -fdx|git -C $X clean -fd|trap 'rm -rf "$X"' EXIT|X=a; trap 'rm $X' EXIT; X=$Y|caffeinate sh -c 'rm -r $X'
        docker exec c sh -c 'rm -rf $X'|docker exec sh rm $X|caffeinate find $X -delete|env -C "$X" rm -rf build|sudo -D "$X" rm -rf build
        sudo --chdir=$X rm a|find . -exec env -C $X rm a \;|caffeinate env -C $X rm a|bash -c "rm '$X'"|eval "rm '$X'"|trap "rm '$X'" EXIT
        """
    clear = r"""
        rm a ~/b|rm -rf build/*|rm {a,b}.txt|rm $HOME/a|rm -rf "$PWD/build"|rm -rf "$(pwd)/build"|X=a; rm $X|X=~/a && rm -r "$X/b"
        X="/a b"; rm "$X"|export X=a; rm $X|X=a; Y=$X/b; rm $Y|X=a; bash -c "rm $X"|bash -c 'X=a; rm $X'|for f in *.log; do rm $f; done
        for f in "a b" ~/c; do rm "$f"; done|X=~/a; make > ~/log; rm $X|d=$(mktemp -d); echo a > $d/x; rm -rf "$d"|rm 'a$b'|rm a\$b
        rm a # not $X|find . -name '*.pyc' -delete|find . -exec rm {} +|find . -exec sh -c 'rm "$1"' _ {} \;|cd $X; rm ~/a
        cd $(mktemp -d) && rm a|cd $X; cd /tmp; rm a|find . -regex '.*\.log$' -delete|echo $X; rm a|[ -d "$X" ] && rm -rf build
        touch $X|cp $X a|kill $X|echo rm $X|git commit -m "rm $X"|git push origin $X|git push --force-with-lease origin $X
        git checkout -- $X|ls | xargs cat|ls | xargs rg a; rm b|find $X -name a|git branch -D old|rsync -a $X b|python3 -c "print('rm')" $X
        git clean -fd|cd $X && git clean -n|cd $X && git branch -D old|d=$(mktemp -d); trap 'rm -rf "$d"' EXIT|trap 'rm $f' EXIT; f=$(mktemp)
        f=$(mktemp); rm "$f"|docker exec c sh -c 'rm -rf /a'|env -C /tmp rm a|sudo -u $X rm a|bash -c "rm 'a'"|bash -c 'rm '"'"'$X'"'"
        """

    def commands(table):
        import re
        # A | between spaces is a pipe
        return [c.strip().replace(r"\|", "|") for line in table.strip().splitlines() for c in re.split(r"(?<![ \\])\|(?! )", line)]
    assert [c for c in commands(unclear) if not unclear_delete(c)] == []
    assert [c for c in commands(clear) if unclear_delete(c)] == []


def test_text_that_grows_or_nests_without_end_is_unclear_and_read_quickly():
    for command in ("x=a; " + "x=$x$x; " * 60 + "rm $x", "find . " + "-exec find . " * 60 + "-delete"):
        assert unclear_delete(command)


def test_the_question_names_what_cant_be_read():
    wrong = {}
    for command, what in {
        "rm a $(cat list)": "`$(...)`", "ls | xargs rm": "the names from another command's output",
        "cd $X && rm -rf build": "`build` in `$X`", "d=$(mktemp -d); rm $d/$X": "`$(mktemp -d)/$X`",
        "rm $" + "x" * 200: f"`${'x' * 79}...`",
    }.items():
        if (found := unclear_delete(command)) != f"It can't be told from the command what {what} will delete.":
            wrong[command] = found
    assert not wrong
