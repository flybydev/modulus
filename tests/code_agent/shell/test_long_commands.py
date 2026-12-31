# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A command with a very long word is checked in time that grows with its length, and gets the answers it always got, or is asked about."""

import fnmatch
import glob
import itertools
import os
import random
import re
import tempfile
import time
import unicodedata
from pathlib import Path

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.human import asking

run_command = load_function(f"{HOME_TEMPLATE}/functions/code.run_command")    # puts code_tools on sys.path

from code_tools.approvals import broad_rules, delete_targets, permissions  # noqa: E402
from code_tools.shell import approval, git_reach, parsing  # noqa: E402
from code_tools.shell import rules as shell_rules  # noqa: E402

from tests.support.tool_parts import deleted_outside  # noqa: E402

LONG = 15_000


def rules(text):
    file = permissions._user_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)


def texts(alphabet, longest):
    for length in range(longest + 1):
        yield from map("".join, itertools.product(alphabet, repeat=length))


def test_a_very_long_word_is_checked_in_time(repo):
    slow = {}
    # One for each step that read the word again from every one of its characters, long enough to go well over the limit if it
    # does. A busy machine can take several times the CPU time for the same work, and the limit leaves room for that
    for command in (
            f"npm x '{'[' * 36_000}'",       # _closed
            f"npm x '{'a/' * 16_000}'",      # _inside
            f"npm x '{'*/' * 2000}'",        # _DEEPEST_PATTERN: a RecursionError
            f"npm x '{{{',' * 40_000}'",     # _BRACES
            f"npm x -k{'[' * 4000}",         # _LONGEST_JOINED
            f"npm x -k{'a' * 12_000}",       # _LONGEST_NAME
            f"git push '{'>' * 45_000}'"):   # each file it writes to once, in _changes
        began = time.process_time()    # not the clock, which counts what else the machine does
        approval.command_action(command)
        took = time.process_time() - began
        if took > 6:
            slow[command[:20]] = round(took, 1)
    # Longer, as reading on from each { is quick enough at that length to pass
    for module in (parsing, git_reach):
        began = time.process_time()
        assert not module._UNREAD.search("{" * 200_000)
        took = time.process_time() - began
        if took > 6:
            slow[module.__name__] = round(took, 1)
    assert not slow


def test_a_delete_of_a_very_long_word_is_checked_against_the_rules_in_time(repo):
    rules('allow = ["rm -rf /srv/old", "git push"]\n')
    slow = {}
    # For _closed, is_outside and _ELSEWHERE
    for word in ("[" * 36_000, "~/" * 55_000, "git " * 30_000):
        began = time.process_time()
        broad_rules.rules_behind(f"rm -rf '{word}'")
        took = time.process_time() - began
        if took > 6:
            slow[word[:20]] = round(took, 1)
    assert not slow


def test_a_delete_is_found_to_be_outside_as_before(repo, tmp_path, monkeypatch):
    elsewhere = re.compile(r"\b(?:env|sudo|git)\b[^;|&\n]*\s(?:-\w*[CDR]\b|--chdir\b|--chroot\b)")
    wrong = [text for text in map("".join, itertools.product(["git", "env", " ", "-C", "--chdir", "x", ";", "-"], repeat=5))
             if bool(elsewhere.search(text)) != bool(delete_targets._ELSEWHERE.search(text))]
    temp = tmp_path / "temp"
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    (repo / "a[b").symlink_to("/usr")
    (repo / "sub").mkdir()
    (repo / "sub/[x").symlink_to("/usr")
    folder = repo.resolve()
    for path in (folder, folder / "a", folder.parent, Path(f"{folder}x"), temp, temp / "a", Path(f"{temp}x"), Path("/")):
        before = path != folder and folder not in path.parents and not any(
            Path(root).resolve() in path.parents for root in (temp, "/tmp"))
        wrong += [path] * (delete_targets.is_outside(path) != before)
    # What a pattern finds is a link, named by a [ that nothing closes too
    for word, outside in [("a[*/", True), ("s*/[?/", True), ("a[*", False), ("[*", False), ("[a]*/", True), ("s*", False)]:
        wrong += [word] * (any(deleted_outside(f"rm -rf {word}")) != outside)
    assert not wrong


def test_patterns_that_read_a_word_once_find_what_the_plain_ones_do():
    unread = re.compile(rf"\$[\w{{(@*]|`|\{{[^}}]*,|{parsing.SUBSTITUTED}")
    git_unread = re.compile("\\$[\\w{(@*]|`|\\{[^}]*,|\ue000(?!\ue002)")
    braces = re.compile(r"(?<!\$)\{[^{}]*,[^{}]*\}")
    wrong = [text for text in texts("{},$a", 6) if bool(unread.search(text)) != bool(parsing._UNREAD.search(text))
             or bool(git_unread.search(text)) != bool(git_reach._UNREAD.search(text))
             or braces.sub("*", text) != shell_rules._BRACES.sub("*", text)]
    names = list(texts("[]!a", 3))
    wrong += [pattern for pattern in texts("[]!a", 5)
              if fnmatch.filter([*names, pattern], pattern) != fnmatch.filter([*names, pattern], parsing._closed(pattern))]
    assert not wrong


def names_outside(word, folders):
    """What `_names_outside` was before it had to do with long words."""
    word = parsing._PWD.sub(".", word)
    if re.search(rf"\$[\w{{(@*]|`|\{{[^}}]*,|{parsing.SUBSTITUTED}", word) or word.startswith("@"):
        return True

    def inside(path):
        try:
            path = parsing._no_circle(path.resolve())
            if any(map(os.path.islink, (path, *path.parents))):
                return False
        except (OSError, RuntimeError, ValueError):
            return False
        return any(path == root or root in path.parents for root in folders)

    pieces = {word, word.partition("=")[2], *re.split(r"[\s=:,]+", word)}
    if re.match(r"-[^-]", word):
        pieces |= {word[i:] for i in range(2, len(word))}
    for piece in pieces:
        if re.search(r"[*?\[]", piece) and (
                any(part[:1] == "." and fnmatch.fnmatchcase("..", part) for part in piece.split("/")) or not all(
                    inside(Path(name)) for folder in folders for name in glob.glob(str(folder / piece)))):
            return True
        found = re.search(r"/|~|(?<![\w.])\.\.(?![\w.])", piece)
        if not found and not any(os.path.islink(folder / piece) for folder in folders):
            continue
        path = Path(os.path.expanduser(piece[found.start():] if found and piece.startswith("-") else piece))
        if any(path != Path(os.devnull) and not inside(folder / path) for folder in folders):
            return True
    return False


def test_a_word_is_found_to_lead_outside_as_before_or_is_asked_about(repo, tmp_path):
    away = tmp_path / "away"
    away.mkdir()
    (repo / "sub").mkdir()
    for name in ("link", "a[b", "x" * 250):
        (repo / name).symlink_to(away)
    (repo / "here").symlink_to(repo / "sub")
    bits = ["a", "sub", "link", "here", "a[b", "..", ".", "/", "/", "~", "*", "?", "[", "]", "[l]", "{", "}", "{a,b}", ",", "$", "$X", "${",
            "=", ":", "-", "-k", "-k", "--x=", str(away), "!", " ", "x" * 250, "y" * 300]
    rng = random.Random(68)
    looser, stricter = [], []
    for _ in range(6000):
        word = "".join(rng.choices(bits, k=rng.randint(1, 6)))
        before, now = names_outside(word, {repo}), shell_rules._names_outside(word, {repo})
        if before and not now:
            looser.append(word)
        elif now and not before and len(word) <= shell_rules._LONGEST_JOINED:
            stricter.append(word)
    assert not looser and not stricter
    # The value of a long option that is a link by itself, also written in the longer way that macOS takes for the same name
    # (elsewhere no such name is found), and a pattern too deep to look up
    assert shell_rules._names_outside("-" + "k" * 1400 + "x" * 250, {repo})
    (repo / ("\u1f82" * 80)).symlink_to(away)
    decomposed = unicodedata.normalize("NFD", "\u1f82" * 80)
    assert len(decomposed) == 320
    assert shell_rules._names_outside("-" + "k" * 1400 + decomposed, {repo}) == os.path.islink(repo / decomposed)
    assert shell_rules._names_outside("*/" * 5000, {repo})


@pytest.mark.parametrize("word", ["a" * LONG, "a/" * 5000, "[" * LONG, "-k" + "a/" * 5000], ids=["plain", "path", "bracket", "option"])
def test_rules_hold_for_a_command_with_a_very_long_word(repo, word):
    rules('allow = ["touch *"]\ndeny = ["touch made*"]\n')

    def nobody(question, choices):
        raise AssertionError("asked about what a rule forbids")

    with asking(nobody), pytest.raises(ValueError, match="deny"):
        run_command(f"touch made.txt {word}")
    assert not (repo / "made.txt").exists()


def test_the_output_of_a_command_with_a_very_long_word_isnt_lost(repo):
    assert "a" * 100 in run_command(f"echo {'a' * LONG}")
