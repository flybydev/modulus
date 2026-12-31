# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The code agent's logs of approvals (code_tools/approvals/decision_log.py): what's scrubbed, how fast, and the size limit."""
import json
import os
import re
import time

import pytest
from code_tools.approvals import decision_log, permissions
from hypothesis import example, given
from hypothesis import strategies as st

from modulus.core.resources.human import asking
from tests.support.approvals import ORDINARY, Person, decisions, says
from tests.support.python_process import start_python
from tests.support.tool_parts import shell

# --- Scrubbing ---

# The patterns as they were before they were made linear, in the same order: what they hid stays hidden
VALUE = r"(\"[^\"]*\"|'[^']*'|\S+)"
BEFORE = [re.compile(pattern) for pattern in (
    r"(://[^/\s:@]*:)[^@\s]+(?=@)",
    rf"(?i)(--?[\w-]*(?:password|passwd|token|secret|api-?key)[ =]+){VALUE}",
    rf"(?i)(\b\w*(?:password|passwd|token|secret|api[-_]?key)\w*\s*[=:]\s*){VALUE}",
    r"((?:^|\s)(?:-u|--user)[ =]?[^\s:]+:)\S+",
    r"(?i)(authorization:\s*(?:\w+\s+)?)[^\s'\"]+",
    r"(?i)(cookie:\s*)[^'\"\n]+",
    rf"(\b(?:mysql\w*|mariadb[\w-]*|sshpass)\b[^|;&\n]*?\s-p\s?){VALUE}",
)]
PIECES = ["password", "Passwd", "TOKEN", "secret", "api-key", "api_key", "apikey", "-", "--", "_", "=", ":", " ", "  ", "\n",
          "\t", '"', "'", "://", "@", "/", "mysql", "mysqldump", "mariadb", "mariadb-dump", "sshpass", "sshpassx", " -p", "-p ",
          " -u ", "--user", "authorization:", "Cookie:", "|", ";", "&", "x", "é", "ſ", "me", "hunter2", "7", ".", "$"]


@given(st.lists(st.sampled_from(PIECES), max_size=14).map("".join))
@example("tokenapi-key=hunter2 --x-api-key hunter2 api-key hunter2 -api-key hunter2")
@example("https://a:b://c:hunter2@host@x:y ftp://:hunter2@h")
@example("sshpass sshpassx -p hunter2; mysql mysql -p -p hunter2 mariadb-mysql -phunter2 mysql -p'a b'")
@example("mysql -pa;mysql -phunter2 --token \"a b\"--secret=hunter2")
def test_the_linear_patterns_hide_exactly_what_the_first_ones_did(text):
    for before, (now, clean) in zip(BEFORE, decision_log._CREDENTIALS, strict=True):
        assert now.sub(clean, text) == before.sub(r"\1<redacted>", text), now.pattern


def test_scrubbing_a_very_long_word_is_fast():
    slow = {}
    for piece in ("x", "-", "x-", "_", " ", "password", "-password", "api-key", "api-key-", "token ", "://", "://x:", "mysql ",
                  "mysql-", "mariadb-", "sshpass ", " -p", "mysql -p ", "sk-", "authorization:", "cookie:\n", "-u x", "token=\"",
                  "--token '", "\n", "--token="):
        for start in ("", "--", "mysql ", "token", "token=", "authorization: ", "cookie:"):
            text = start + piece * (30_000 // len(piece))
            before = time.thread_time()
            decision_log._scrubbed(text)
            if (took := time.thread_time() - before) > 0.5:
                slow[start, piece] = took
    assert not slow


# --- The size limit ---

def test_past_its_limit_the_file_becomes_the_older_one(tmp_path):
    file, older = tmp_path / "allowed.jsonl", tmp_path / "allowed.1.jsonl"
    for number in range(8):
        decision_log._append(file, f"{number}\n", limit=5)
    # Three lines pass the limit: the first three made way for the next
    assert older.read_text() == "3\n4\n5\n" and file.read_text() == "6\n7\n"
    assert older.stat().st_mode & 0o777 == file.stat().st_mode & 0o777 == 0o600


def test_a_session_that_comes_late_leaves_the_new_file_where_it_is(tmp_path, monkeypatch):
    file, older = tmp_path / "allowed.jsonl", tmp_path / "allowed.1.jsonl"
    file.write_text("many\nlines\n")

    def another_was_first(*_):
        os.replace(file, older)
        file.write_text("new\n")
    monkeypatch.setattr(decision_log.fcntl, "flock", another_was_first)
    decision_log._append(file, "mine\n", limit=5)
    assert older.read_text() == "many\nlines\nmine\n" and file.read_text() == "new\n"


def test_sessions_side_by_side_leave_only_whole_lines(tmp_path):
    file, limit = tmp_path / "allowed.jsonl", 20_000
    script = ("import json, sys; from pathlib import Path; from code_tools.approvals.decision_log import _append\n"
              "for n in range(500):\n"
              "    try: _append(Path(sys.argv[1]), json.dumps({'by': sys.argv[2], 'n': n, 'x': 'x' * 200}) + '\\n', int(sys.argv[3]))\n"
              "    except OSError: pass    # another one is renaming it, or just did: _log skips both\n")
    sessions = [start_python("-c", script, str(file), str(who), str(limit), code_tools=True) for who in range(4)]
    assert [session.wait(60) for session in sessions] == [0] * 4
    older = tmp_path / "allowed.1.jsonl"
    for log in (older, file):
        if log.exists():    # the last line may have been the one past the limit
            assert all(json.loads(line)["x"] for line in log.read_text().splitlines())
    assert older.stat().st_size > limit    # never a file that was just begun
    assert sorted(path.name for path in tmp_path.iterdir()) in (["allowed.1.jsonl"], ["allowed.1.jsonl", "allowed.jsonl"])


# --- What is logged ---

def test_each_decision_is_logged_with_the_classifiers_answer_and_the_persons(repo, classifier):
    classifier(says("allow", "asked for"), says("ask", "unsure"), says("ask"), RuntimeError("boom"))
    with asking(Person("yes, for this session", "no", "use the other one")):
        shell._approve("touch a")
        shell._approve("mkdir b.d")
        shell._approve("make c")
        shell._approve("npm install")
    entries = decisions()
    assert [(e["classifier"]["answer"], e["person"], e["outcome"]) for e in entries] == [
        ("allow", None, "allowed"), ("ask", "yes, for this session", "allowed"), ("ask", "no", "declined"),
        ("none", "other", "declined")]
    assert entries[1]["action"] == "mkdir b.d" and entries[1]["keys"] == ["mkdir"] and entries[1]["mode"] == "auto"
    assert entries[1]["classifier"]["reason"] == "unsure"
    assert permissions.decisions_file().stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("command", [
    "curl -u me:hunter2 https://example.com", "curl https://me:hunter2@example.com/x", "deploy --password hunter2",
    "API_TOKEN=hunter2 deploy", "curl -H 'Authorization: Bearer hunter2' https://example.com",
    "deploy --api-key='hunter2'", "mysql -u root -phunter2 shop", "sshpass -p hunter2 ssh host",
    "curl -H 'X-Api-Key: hunter2' https://example.com", "curl -H 'Authorization: hunter2' https://example.com",
    "curl -ume:hunter2 https://example.com", "curl -H 'Cookie: a=b; session=hunter2' https://example.com",
])
def test_the_log_holds_no_secrets(repo, classifier, command):
    classifier(says("ask", f"it runs {command}"))
    with asking(Person("no")):
        shell._approve(command)
    assert decisions() and "hunter2" not in permissions.decisions_file().read_text()


def test_a_log_that_cant_be_written_doesnt_stop_the_action(repo, classifier):
    classifier(says("allow"))
    permissions.decisions_file().parent.parent.mkdir(parents=True, exist_ok=True)
    permissions.decisions_file().parent.write_text("a file, not a folder")
    assert shell._approve(ORDINARY) is None
