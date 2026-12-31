# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Bringing a home project from an earlier version up to date: the person's edits and settings stay, collisions are said,
and an update stopped anywhere is finished by the next start.
"""

import contextlib
import importlib
import io
import os
import shutil
import stat
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console
from typer.testing import CliRunner

from modulus.cli.commands.init import HOME_TEMPLATE, init_home
from modulus.cli.main import app
from modulus.core.build import load_function
from modulus.core.project import HOME_ENV
from modulus.terminal import TerminalChat

# ----------------------------
# A home from an older version
# ----------------------------

def _small_template(tmp_path, monkeypatch, *rels):
    """
    A home template with only modulus.toml and the template's `rels`, standing in for the next version's. Homes made from
    it are quick to make, and a test can change it.
    """
    init, template = importlib.import_module("modulus.cli.commands.init"), tmp_path / "template"
    for rel in ("modulus.toml", *rels):
        (template / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(HOME_TEMPLATE / rel, template / rel)
    monkeypatch.setattr(init, "HOME_TEMPLATE", template)
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)
    return init, template


def _folder(tmp_path, *case):
    """A folder of its own for one case of a test that loops."""
    folder = tmp_path / "-".join(str(part) for part in case)
    folder.mkdir()
    return folder


OLD_APPROVALS = ('# Command approval mode for run_command: "ask" (default), "classifier" (cheap-tier model judges every command), '
                 'or "allow" (run without asking; SANDBOX and secrets-file guard still apply)\nCODE_APPROVALS = "ask"\n')


def _old_home(tmp_path, monkeypatch, approvals=OLD_APPROVALS, whole=False):
    """
    A home project as Modulus 0.50 left it, with `approvals` as its lines for CODE_APPROVALS. It has only modulus.toml
    unless it's to be `whole`.
    """
    init = importlib.import_module("modulus.cli.commands.init")
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)
    if not whole:
        _small_template(tmp_path, monkeypatch)
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    text = (home / "modulus.toml").read_text()
    lines = "\n".join(init._template_setting(text, "CODE_APPROVALS")) + "\n"
    assert lines in text
    (home / "modulus.toml").write_text(text.replace(lines, approvals).replace('APP_MODEL = "', 'APP_MODEL = "mine-'))
    (home / init.MOVED_RECORD).unlink()
    (home / init.TEMPLATE_VERSION).write_text("0.50.1\n")
    return init, home, lines


def _approvals(home):
    return tomllib.loads((home / "modulus.toml").read_text())["vars"].get("CODE_APPROVALS")


def test_starting_and_updating_add_new_files_and_move_an_old_default(tmp_path, monkeypatch):
    """A home from before the modulus chat, updated each way there is: the person's files and settings stay."""
    new = ["flows/modulus.toml", "flows/working.toml", "agents/modulus.toml", "agents/coordinator.toml",
           "prompts/modulus.prompt", "prompts/coordinator.prompt", "functions/code_tools/coordination/escalate.py",
           "functions/code_tools/coordination/job.py"]
    for command in ("start", "update", "reset"):
        monkeypatch.chdir(tmp_path)
        init, home, lines = _old_home(_folder(tmp_path, command), monkeypatch, whole=True)
        for rel in new:
            (home / rel).unlink()
            (home / init.TEMPLATE_BASE / rel).unlink()
        (home / "prompts/code.prompt").write_text("My own prompt.\n")
        (home / "flows/mine.toml").write_text("# mine\n")
        before = (home / "modulus.toml").read_text()
        files = {p.relative_to(home) for p in home.rglob("*") if p.is_file()}
        if command == "start":
            importlib.import_module("modulus.cli.commands.code").ensure_code(home)
        else:
            monkeypatch.setenv(HOME_ENV, str(home))
            args = ["update", "--home-only", *(["--reset-home"] if command == "reset" else [])]
            result = CliRunner().invoke(app, args)
            assert result.exit_code == 0 and 'CODE_APPROVALS = "ask" under [vars]' in result.output, command
        for rel in new:
            assert (home / rel).read_bytes() == (HOME_TEMPLATE / rel).read_bytes(), (command, rel)
        # The template's comment and commented-out default stand where the old lines were; nothing else changed
        assert (home / "modulus.toml").read_text() == before.replace(OLD_APPROVALS, lines), command
        assert _approvals(home) is None, command
        assert ((home / "prompts/code.prompt").read_text() == "My own prompt.\n") == (command != "reset"), command
        assert files <= {p.relative_to(home) for p in home.rglob("*") if p.is_file()}, command


def test_a_moved_default_is_moved_once_and_can_be_set_back(tmp_path, monkeypatch):
    init, home, _ = _old_home(tmp_path, monkeypatch)
    notes = [n for n in init.refresh_home(home) if "CODE_APPROVALS" in n]
    assert len(notes) == 1 and "\n" not in notes[0]
    assert 'was "ask"' in notes[0] and 'now "auto"' in notes[0] and str(home / "modulus.toml") in notes[0]
    # Set back by hand, without the comment that came with the new default
    (home / "modulus.toml").write_text('[vars]\nCODE_APPROVALS = "ask"\n')
    assert init.refresh_home(home) == [] and _approvals(home) == "ask"


def test_moving_a_default_keeps_the_persons_comments(tmp_path, monkeypatch):
    mine = "# we agreed on this in the team\n" + OLD_APPROVALS.replace('"ask"\n', '"ask"  # see the wiki\n')
    init, home, lines = _old_home(tmp_path, monkeypatch, mine)
    before = (home / "modulus.toml").read_text()
    init.refresh_home(home)
    assert (home / "modulus.toml").read_text() == before.replace(
        mine, "# we agreed on this in the team\n" + lines.rstrip("\n") + "  # see the wiki\n")


def test_a_value_the_person_chose_stays(tmp_path, monkeypatch):
    wrong = []
    # One that was never the default
    for value in ("allow", "classifier"):
        init, home, _ = _old_home(_folder(tmp_path, value), monkeypatch, OLD_APPROVALS.replace('= "ask"', f'= "{value}"'))
        before = (home / "modulus.toml").read_text()
        notes = init.refresh_home(home)
        if notes or (home / "modulus.toml").read_text() != before:
            wrong.append((value, notes, _approvals(home)))
    # The old default in a home written with the new one (its comment says so), from before moves were recorded
    for n, (setting, indent) in enumerate((s, i) for s in ('CODE_APPROVALS = "ask"', '\nCODE_APPROVALS = "ask"')
                                          for i in ("", "  ")):
        init, home, lines = _old_home(_folder(tmp_path, n), monkeypatch, approvals="")
        text = (home / "modulus.toml").read_text()
        chosen = "".join(indent + line for line in
                         lines.replace('# CODE_APPROVALS = "auto"', setting).splitlines(keepends=True))
        (home / "modulus.toml").write_text(text.replace("[vars]\n", "[vars]\n" + chosen, 1))
        notes = init.refresh_home(home)
        if notes or _approvals(home) != "ask":
            wrong.append(((setting, indent), notes, _approvals(home)))
    assert not wrong, wrong
    # ... and in a new home, even without that comment
    new = tmp_path / "new"
    init.init_home(new, quiet=True)
    (new / "modulus.toml").write_text('[vars]\nCODE_APPROVALS = "ask"\n')
    assert init.refresh_home(new) == [] and _approvals(new) == "ask"


def test_a_default_waits_for_other_sessions_and_for_a_file_that_can_be_read(tmp_path, monkeypatch):
    init, home, _ = _old_home(tmp_path, monkeypatch)
    text = (home / "modulus.toml").read_text()
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 1)
    init.refresh_home(home)
    init.init_home(home, update=True)                       # --reset-home
    assert (home / "modulus.toml").read_text() == text      # the other session would reload it, and stop asking
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)
    (home / "modulus.toml").write_text(text + "broken = \n")
    init.refresh_home(home)
    assert (home / "modulus.toml").read_text() == text + "broken = \n"
    (home / "modulus.toml").write_text(text)
    assert any("CODE_APPROVALS" in n for n in init.refresh_home(home)) and _approvals(home) is None


def test_the_next_chat_says_once_that_a_default_moved(tmp_path, monkeypatch):
    _, home, _ = _old_home(tmp_path, monkeypatch, whole=True)
    code_module = importlib.import_module("modulus.cli.commands.code")
    monkeypatch.setenv(HOME_ENV, str(home))
    monkeypatch.chdir(tmp_path)
    shown = []
    opens = True
    monkeypatch.setattr(code_module, "run", lambda name, **kw: shown.append(
        kw["notes"]() if opens and kw["notes"] else None) or True)

    def start(*args):
        monkeypatch.chdir(tmp_path)
        assert CliRunner().invoke(app, list(args)).exit_code == 0
        return shown[-1]
    # Nobody watches these, and then a chat that doesn't get as far as opening: the line is kept
    assert start("-p", "hi") is None and start("--headless") is None
    opens = False
    start()
    opens = True
    said = start()
    assert len(said) == 1 and said[0].startswith('CODE_APPROVALS was "ask"')
    assert start() == []


def test_the_chat_shows_the_lines_it_was_started_with(tmp_path):
    from tests.support.deployments import deployment_with
    from tests.support.projects import agents
    out = io.StringIO()
    chat = TerminalChat(SimpleNamespace(deployment=deployment_with(agents(a=["A"], b=["B"], c=["C"]), tmp_path)), "chat",
                        console=Console(file=out, width=200, color_system=None), notes=lambda: ["X was 1 and is now 2"])
    chat.banner()
    assert "  X was 1 and is now 2\n" in out.getvalue()


def test_a_home_from_before_bases_gets_new_files_and_this_versions_tools(tmp_path, monkeypatch):
    """Installed before 0.30: new tool files are added, its Python tools replaced (kept as .old), its edits kept."""
    tool, old_flow = "functions/code_tools/coordination/claude_sessions.py", "functions/code_tools/git/merge_step.py"
    agent = "agents/code.toml"
    init, template = _small_template(tmp_path, monkeypatch, tool, old_flow, agent)
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    shutil.rmtree(home / init.TEMPLATE_BASE)                # no bases: as old homes are
    (home / init.TEMPLATE_VERSION).unlink()
    (home / tool).unlink()                                  # a tool file that version didn't have
    (home / old_flow).write_text("# the old merge code\n")
    (home / agent).write_text((home / agent).read_text().replace("compact_at = 60000", "compact_at = 200000"))
    notes = init.refresh_home(home)
    assert (home / tool).read_bytes() == (template / tool).read_bytes()
    assert (home / old_flow).read_bytes() == (template / old_flow).read_bytes()
    assert (home / (old_flow + ".old")).read_text() == "# the old merge code\n"
    assert "compact_at = 200000" in (home / agent).read_text()        # the person's setting is kept
    assert (home / (agent + ".new")).is_file()
    assert any(tool in n and "added" in n for n in notes)
    # What it can't merge without a base is said until it's resolved, the rest once
    assert [agent in n for n in init.refresh_home(home)] == [True]
    # Resolved, that version is the base, so the next one merges
    (home / (agent + ".new")).unlink()
    assert init.refresh_home(home) == []
    (template / agent).write_text((template / agent).read_text() + "\n# a new setting\n")
    init.refresh_home(home)
    assert "compact_at = 200000" in (home / agent).read_text() and "# a new setting" in (home / agent).read_text()


CODING = """[flow]
# The most one request may cost, in dollars, across every agent in it
max_cost = 5.0
# Run each flow in its own git branch/worktree so concurrent runs don't collide
isolation = "worktree"
"""
CODING_NEXT = CODING.replace("""concurrent runs don't collide
""", """concurrent runs don't collide. It's made when the first node that
# can change files is reached
""") + '\n[node.rules]\nisolation = "none"\n'
REL = "flows/coding.toml"


def _edited_home(tmp_path, monkeypatch, mine, was=CODING, new=CODING_NEXT):
    """A home whose flows/coding.toml came from template text `was`, is now `mine`, with `new` in this version's template."""
    init, template = _small_template(tmp_path, monkeypatch)
    (template / REL).parent.mkdir()
    (template / REL).write_text(was)
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    (home / REL).write_text(mine)
    (template / REL).write_text(new)
    return init, template, home, home / REL, home / (REL + ".new")


def test_the_home_project_is_left_alone_while_another_session_uses_it(tmp_path, monkeypatch):
    init, _, home, file, _ = _edited_home(tmp_path, monkeypatch, CODING)
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 1)
    assert init.refresh_home(home) == []                    # same version: nothing to say
    (home / init.TEMPLATE_VERSION).write_text("0.28.1\n")    # installed by an older Modulus
    notes = init.refresh_home(home)
    assert file.read_text() == CODING
    assert notes and "from Modulus 0.28.1" in notes[0] and "another Modulus session" in notes[0]


def test_a_commented_out_line_is_merged_with_the_new_version(tmp_path, monkeypatch):
    """The template changed the line below it, which left such a home three releases behind."""
    monkeypatch.setenv("PATH", "")      # without git
    # Beside it since an earlier version, which couldn't merge it: nothing, this version's, or an older one's
    for n, left_over in enumerate((None, CODING_NEXT, "an older version's\n")):
        init, _, home, file, new = _edited_home(_folder(tmp_path, n), monkeypatch, CODING.replace("max_cost", "# max_cost"))
        if left_over:
            new.write_text(left_over)
        *said, merged = init.refresh_home(home)
        assert merged == "flows/coding.toml: this version's changes merged into your edited copy", left_over
        assert file.read_text() == CODING_NEXT.replace("max_cost", "# max_cost") and not new.exists(), left_over
        assert init.refresh_home(home) == [], left_over
        # A .new Modulus can't tell from one the person worked in is put aside, not lost, and it says where
        aside = home / init.REPLACED / (REL + ".new")
        assert aside.is_file() == (left_over == "an older version's\n"), left_over
        assert [str(aside) in note for note in said] == ([True] if aside.is_file() else []), left_over


def test_an_edit_that_would_break_the_file_is_not_merged(tmp_path, monkeypatch):
    # Both added the same key, in different places
    init, _, home, file, new = _edited_home(tmp_path, monkeypatch, "[flow]\nretries = 2\n" + CODING.removeprefix("[flow]\n"),
                                            new=CODING + "retries = 1\n")
    before = file.read_text()
    assert len(init.refresh_home(home)) == 1 and file.read_text() == before and new.is_file()


MINE = CODING.replace("max_cost = 5.0", "max_cost = 9.0")
COLLIDES = CODING.replace("max_cost = 5.0", "max_cost = 7.0")


def test_a_collision_is_said_at_every_start_until_it_is_resolved(tmp_path, monkeypatch):
    for resolve in ("delete", "move", "copy", "reset"):
        init, template, home, file, new = _edited_home(_folder(tmp_path, resolve), monkeypatch, MINE, new=COLLIDES)
        said = init.refresh_home(home)
        assert len(said) == 1 and "\n" not in said[0], (resolve, said)
        assert str(file) in said[0] and "delete coding.toml.new" in said[0], (resolve, said)
        assert file.read_text() == MINE and new.read_text() == COLLIDES, resolve
        assert init.refresh_home(home) == said and init.home_notes(home) == said == init.home_notes(home), resolve
        monkeypatch.setattr(init, "_live_sessions_on", lambda root: 1)
        assert init.refresh_home(home) == said, resolve     # while another session uses the home, too
        monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)
        if resolve == "delete":
            new.unlink()
        elif resolve == "move":
            new.replace(file)
        elif resolve == "copy":
            file.write_text(COLLIDES)
        else:
            init.init_home(home, update=True, quiet=True)       # --reset-home
            assert not new.exists(), resolve
        kept = file.read_text()
        assert kept == (MINE if resolve == "delete" else COLLIDES), resolve
        assert init.home_notes(home) == [] == init.refresh_home(home), resolve
        assert file.read_text() == kept and not new.exists(), resolve
        # The next version is merged against the one that was settled on
        (template / REL).write_text(COLLIDES + "# more\n")
        init.refresh_home(home)
        assert file.read_text() == kept + "# more\n" and not new.exists(), resolve


def test_a_collision_takes_a_later_version_when_it_can_be_merged(tmp_path, monkeypatch):
    init, template, home, file, new = _edited_home(tmp_path, monkeypatch, MINE, new=COLLIDES)
    init.refresh_home(home)
    (template / REL).write_text(COLLIDES + "# more\n")
    assert len(init.refresh_home(home)) == 1 and new.read_text() == COLLIDES + "# more\n"
    # A .new the person worked in is put aside when a later version takes its place
    new.write_text("my notes\n")
    (template / REL).write_text(CODING_NEXT)
    init.refresh_home(home)
    assert file.read_text() == CODING_NEXT.replace("5.0", "9.0") and not new.exists()
    assert (home / init.REPLACED / (REL + ".new")).read_text() == "my notes\n"


def test_taking_the_new_version_counts_even_when_the_next_one_comes_first(tmp_path, monkeypatch):
    init, template, home, file, new = _edited_home(tmp_path, monkeypatch, MINE, new=COLLIDES)
    init.refresh_home(home)
    file.write_text(COLLIDES)           # copied, with the .new still there and no start in between
    latest = CODING.replace("max_cost = 5.0", "max_cost = 8.0")
    (template / REL).write_text(latest)
    assert init.refresh_home(home) == [] and file.read_text() == latest and not new.exists()


def test_each_new_file_the_person_worked_in_is_kept(tmp_path, monkeypatch):
    init, template, home, _, new = _edited_home(tmp_path, monkeypatch, MINE, new=COLLIDES)
    for n in (1, 2):
        init.refresh_home(home)
        new.write_text(f"notes {n}\n")
        (template / REL).write_text(COLLIDES + f"# version {n}\n")
        said = init.refresh_home(home)
        # Said as it happens, with the name of the copy, and once more in the next chat
        copy = home / init.REPLACED / (REL + ".new" + (".2" if n == 2 else ""))
        assert copy.read_text() == f"notes {n}\n"
        assert [str(copy) in note and "\n" not in note for note in said] == [True, False]
        assert init.home_notes(home) == said and init.home_notes(home) == said[1:]
    assert init.refresh_home(home) == said[1:]


class Stopped(BaseException):
    """The process ended here."""


def _stop_at(monkeypatch, n, work):
    """
    Do `work`, stopped at its nth change to a file: a write leaves half the data. Returns its changes with the one it was
    stopped at, so fewer than n when it got to its end.
    """
    done = []

    def stopping(what, change, half=None):
        def changed(*args, **kwargs):
            done.append(what)
            if len(done) == n:
                if half:
                    half(*args)
                raise Stopped
            return change(*args, **kwargs)
        return changed
    write = Path.write_bytes
    with monkeypatch.context() as patch, contextlib.suppress(Stopped):
        patch.setattr(Path, "write_bytes", stopping("write", write, lambda path, data: write(path, data[:len(data) // 2])))
        patch.setattr(Path, "unlink", stopping("unlink", Path.unlink))
        patch.setattr(os, "replace", stopping("replace", os.replace))
        work()
    return done


NEIGHBOURS = "a = 1\nb = 2\nc = 3\n"


def test_an_update_stopped_anywhere_is_finished_by_the_next_start(tmp_path, monkeypatch):
    for start in ("edited", "untouched", "colliding"):
        for then in ("same version", "next version", "edited"):
            # Merged, the two changes are side by side: compared with the old base again, they look like one that collides
            new, edit = NEIGHBOURS.replace("c = 3", "c = 4"), start != "untouched"
            mine = NEIGHBOURS.replace("b = 2", "b = 9") if edit else NEIGHBOURS
            merged = new.replace("b = 2", "b = 9") if edit else new
            n, stopped = 0, True
            while stopped:
                n += 1
                case = (start, then, n)
                with monkeypatch.context() as patch:
                    init, template, home, file, pending = _edited_home(_folder(tmp_path, *case), patch, mine, was=NEIGHBOURS,
                                                                       new=new)
                    if start == "colliding":        # with an earlier version, whose .new the person wrote in
                        (template / REL).write_text(NEIGHBOURS.replace("b = 2", "b = 5"))
                        init.refresh_home(home)
                        pending.write_text("notes\n")
                        (template / REL).write_text(new)
                    done = _stop_at(patch, n, lambda: init.refresh_home(home))
                    stopped = len(done) == n
                    assert file.read_text() in (mine, merged), case        # never half a file
                    expected = merged
                    if then == "next version":
                        (template / REL).write_text(new.replace("c = 4", "c = 5") + "d = 1\n")
                        expected = merged.replace("c = 4", "c = 5") + "d = 1\n"
                    elif then == "edited" and file.read_text() == merged and (home / init.TEMPLATE_BASE / REL).read_text() == new:
                        file.write_text(merged.replace("a = 1", "a = 7"))
                        expected = merged.replace("a = 1", "a = 7")
                    init.refresh_home(home)
                    assert file.read_text() == expected and not pending.exists(), (case, done)
                    assert init.refresh_home(home) == [] and init.unresolved_notes(home) == [], (case, done)
                    assert not [p for p in (home / init.TEMPLATE_UPDATING).rglob("*") if p.is_file()], (case, done)
                    if start == "colliding":
                        copies = [p.read_text() for p in (home / init.REPLACED).rglob("*") if p.is_file() and p.suffix != ".part"]
                        assert copies == ["notes\n"], (case, done)
                        assert len(init.take_moved_notes(home)) == 1, (case, done)
            assert n > 6, (start, then)     # the loop did stop at each write, not only run through


def test_an_offer_stopped_anywhere_is_still_reported(tmp_path, monkeypatch):
    """Stopped while a newer .new takes an older one's place, a collision never reads as settled."""
    latest = CODING.replace("max_cost = 5.0", "max_cost = 8.0")
    n, stopped = 0, True
    while stopped:
        n += 1
        with monkeypatch.context() as patch:
            init, template, home, file, new = _edited_home(_folder(tmp_path, n), patch, MINE, new=COLLIDES)
            init.refresh_home(home)
            (template / REL).write_text(latest)
            stopped = len(_stop_at(patch, n, lambda: init.refresh_home(home))) == n
            assert len(init.refresh_home(home)) == 1 and file.read_text() == MINE and new.read_text() == latest, n
    assert n > 4


def test_a_version_taken_after_its_offer_was_stopped_is_settled(tmp_path, monkeypatch):
    """The .new was replaced and the process stopped; the person copied it over their file before the next start."""
    second, third = COLLIDES + "# second\n", CODING.replace("max_cost = 5.0", "max_cost = 8.0")
    for then, latest in (("same version", second), ("next version", third)):
        n, stopped, taken = 0, True, 0
        while stopped:
            n += 1
            with monkeypatch.context() as patch:
                init, template, home, file, new = _edited_home(_folder(tmp_path, then, n), patch, MINE, new=COLLIDES)
                init.refresh_home(home)
                (template / REL).write_text(second)
                stopped = len(_stop_at(patch, n, lambda: init.refresh_home(home))) == n
                if new.read_text() != second:
                    continue
                taken += 1
                file.write_text(second)
                (template / REL).write_text(latest)
                assert init.refresh_home(home) == [], (then, n)
                assert file.read_text() == latest and not new.exists() and not (home / init.REPLACED).exists(), (then, n)
        assert taken > 3, then


def test_a_moved_default_stopped_anywhere_is_moved_and_said_once(tmp_path, monkeypatch):
    init, home, lines = _old_home(tmp_path, monkeypatch)
    before = (home / "modulus.toml").read_text()
    after = before.replace(OLD_APPROVALS, lines)
    n, stopped = 0, True
    while stopped:
        n += 1
        root = _folder(tmp_path, n)
        (root / "modulus.toml").write_text(before)
        stopped = len(_stop_at(monkeypatch, n, lambda: init.refresh_home(root))) == n
        assert (root / "modulus.toml").read_text() in (before, after), n
        init.refresh_home(root)
        assert (root / "modulus.toml").read_text() == after, n
        said = [note for note in init.take_moved_notes(root) if "CODE_APPROVALS" in note]
        assert len(said) == 1 and 'was "ask"' in said[0], n
    assert n > 6


def test_a_new_home_stopped_anywhere_has_no_files_that_look_edited(tmp_path, monkeypatch):
    init, template, _, _, _ = _edited_home(tmp_path, monkeypatch, CODING)
    n, stopped = 0, True
    while stopped:
        n += 1
        root = tmp_path / str(n)
        (template / REL).write_text(CODING)
        stopped = len(_stop_at(monkeypatch, n, lambda: init.init_home(root, quiet=True))) == n
        (template / REL).write_text(CODING_NEXT)
        init.init_home(root, quiet=True)
        init.refresh_home(root)
        assert (root / REL).read_text() == CODING_NEXT and init.unresolved_notes(root) == [], n
    assert n > 6


GONE = "functions/tools/old.py"


def _home_with_a_departed_file(tmp_path, monkeypatch, mine=NEIGHBOURS):
    """A home whose functions/tools/old.py came from a template that had it, is now `mine`, and has left the template."""
    init, template = _small_template(tmp_path, monkeypatch)
    (template / GONE).parent.mkdir(parents=True)
    (template / GONE).write_text(NEIGHBOURS)
    home = tmp_path / "home"
    init.init_home(home, quiet=True)
    (home / GONE).write_text(mine)
    (template / GONE).unlink()
    return init, template, home, home / GONE


def _records(init, home):
    """The records an update keeps, of files other than modulus.toml."""
    return [path for folder in (init.TEMPLATE_BASE, init.TEMPLATE_OFFERED, init.TEMPLATE_UPDATING)
            for path in (home / folder).rglob("*") if path.is_file() and path.name != "modulus.toml" and path.suffix != ".part"]


def test_a_file_that_left_the_template_is_removed_with_its_records(tmp_path, monkeypatch):
    init, _, home, file = _home_with_a_departed_file(tmp_path, monkeypatch)
    own = home / "functions" / "mine.py"        # never installed by Modulus
    own.write_text(NEIGHBOURS)
    compiled = file.parent / "__pycache__" / "old.cpython-312.pyc"      # it has been run
    compiled.parent.mkdir()
    compiled.write_bytes(b"compiled")
    settings = (home / "modulus.toml").read_bytes()
    assert init.refresh_home(home) == ["1 file removed that this version of Modulus no longer has"]
    assert not file.parent.exists() and _records(init, home) == [] and not (home / init.REPLACED).exists()
    assert own.read_text() == NEIGHBOURS and (home / "modulus.toml").read_bytes() == settings
    assert (home / init.TEMPLATE_BASE / "modulus.toml").is_file()
    assert init.refresh_home(home) == []
    # The person's own file of that name, made later, isn't Modulus's
    file.parent.mkdir()
    file.write_text(NEIGHBOURS)
    assert init.refresh_home(home) == [] and file.read_text() == NEIGHBOURS


def test_an_edited_file_that_left_the_template_is_kept_aside_and_said(tmp_path, monkeypatch):
    init, _, home, file = _home_with_a_departed_file(tmp_path, monkeypatch, "mine\n")
    earlier = home / init.REPLACED / GONE       # another copy, of an earlier edit
    earlier.parent.mkdir(parents=True)
    earlier.write_text("earlier\n")
    said, removed = init.refresh_home(home)
    copy = home / init.REPLACED / (GONE + ".2")
    assert copy.read_text() == "mine\n" and earlier.read_text() == "earlier\n"
    assert str(file) in said and str(copy) in said and "edited" in said and "\n" not in said and "1 file" in removed
    assert not file.exists() and _records(init, home) == []
    assert init.home_notes(home) == [said] and init.home_notes(home) == [] == init.refresh_home(home)


def test_a_file_that_left_the_template_stays_when_its_not_known_to_be_modulus_s_or_is_in_use(tmp_path, monkeypatch):
    init, _, home, file = _home_with_a_departed_file(tmp_path, monkeypatch)
    before = _records(init, home)
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 1)
    assert init.refresh_home(home) == [] and file.is_file() and _records(init, home) == before != []
    # A home from before the records were kept
    monkeypatch.setattr(init, "_live_sessions_on", lambda root: 0)
    shutil.rmtree(home / init.TEMPLATE_BASE)
    assert init.refresh_home(home) == [] and file.read_text() == NEIGHBOURS


def test_a_file_that_left_the_template_while_its_new_version_waited(tmp_path, monkeypatch):
    """The .new beside it goes too, except one the person wrote in; the version they took from it isn't an edit."""
    for then, copies in (("waits", [MINE]), ("taken", []), ("worked in", [MINE, "notes\n"])):
        init, template, home, file, new = _edited_home(_folder(tmp_path, then), monkeypatch, MINE, new=COLLIDES)
        init.refresh_home(home)
        if then == "taken":
            new.replace(file)
        elif then == "worked in":
            new.write_text("notes\n")
        (template / REL).unlink()
        init.refresh_home(home)
        assert not file.exists() and not new.exists() and _records(init, home) == [], then
        assert [p.read_text() for p in sorted((home / init.REPLACED).rglob("*")) if p.is_file()] == copies, then


def test_an_edited_file_that_imports_what_left_the_template_is_replaced_and_kept_aside(tmp_path, monkeypatch):
    """Kept or merged, it couldn't load: `tools/old.py` is now `moved/new.py`."""
    was, new = "from tools.old import b\nx = 1\ny = 2\n", "from moved.new import b\nx = 1\ny = 2\n"
    late = "def late():\n    from tools import old\n    return old\n"
    for case, mine, template_now, replaced in (
            ("collides", was.replace("import b", "import b  # mine"), new, True),
            ("merges", was + late, new, True),
            ("unchanged in the template", "y = 2\n" + late, "y = 2\n", True),
            ("merges without it", was + "z = 3\n", new, False)):
        init, template, home, _ = _home_with_a_departed_file(_folder(tmp_path, case), monkeypatch)
        rel = "functions/main.py"
        file, moved = home / rel, template / "functions/moved/new.py"
        first = "y = 2\n" if case == "unchanged in the template" else was
        for path in (file, home / init.TEMPLATE_BASE / rel):
            path.write_text(first)
        file.write_text(mine)
        moved.parent.mkdir()
        moved.write_text(NEIGHBOURS)
        (template / rel).write_text(template_now)
        said = [note for note in init.refresh_home(home) if str(file) in note]
        copy = home / init.REPLACED / rel
        if replaced:
            assert file.read_text() == template_now and copy.read_text() == mine, case
            assert len(said) == 1 and str(copy) in said[0] and not (home / (rel + ".new")).exists(), (case, said)
        else:
            assert file.read_text() == new + "z = 3\n" and not copy.exists() and said == [], case
        load_function(f"{home}/functions/main.__name__")
        assert init.home_notes(home) == said and init.refresh_home(home) == [], case


def test_a_removal_stopped_anywhere_is_finished_and_loses_no_edit(tmp_path, monkeypatch):
    for mine in (NEIGHBOURS, "mine\n"):
        n, stopped = 0, True
        while stopped:
            n += 1
            case = ("same" if mine == NEIGHBOURS else "edited", n)
            with monkeypatch.context() as patch:
                init, _, home, file = _home_with_a_departed_file(_folder(tmp_path, *case), patch, mine)
                stopped = len(_stop_at(patch, n, lambda: init.refresh_home(home))) == n
                copy = home / init.REPLACED / GONE
                assert file.is_file() and file.read_text() == mine or mine == NEIGHBOURS or copy.read_text() == mine, case
                init.refresh_home(home)
                assert not file.parent.exists() and _records(init, home) == [], case
                kept = [p for p in (home / init.REPLACED).rglob("*") if p.is_file()]
                assert kept == ([] if mine == NEIGHBOURS else [copy]) and all(p.read_text() == mine for p in kept), case
                assert [str(copy) in note for note in init.take_moved_notes(home)] == [True] * len(kept), case
        assert n > (3 if mine == NEIGHBOURS else 8), mine


def test_setting_up_a_home_again_keeps_the_line_on_a_copy_for_the_next_chat(tmp_path, monkeypatch):
    init, _, home, file, new = _edited_home(tmp_path, monkeypatch, CODING)
    new.write_text("notes\n")
    file.unlink()
    (home / "modulus.toml").unlink()
    init.init_home(home, quiet=True)
    copy = home / init.REPLACED / (REL + ".new")
    assert copy.read_text() == "notes\n" and [str(copy) in note for note in init.take_moved_notes(home)] == [True]


def test_a_read_only_file_left_by_a_stopped_write_doesnt_block_the_next(tmp_path, monkeypatch):
    init, _, home, file, _ = _edited_home(tmp_path, monkeypatch, CODING)
    part = file.with_name(file.name + ".part")
    part.write_text("half")
    part.chmod(0o444)
    init.refresh_home(home)
    assert file.read_text() == CODING_NEXT and not part.exists()


def test_a_private_file_is_never_open_to_others_while_it_is_updated(tmp_path, monkeypatch):
    init, _, home, file, _ = _edited_home(tmp_path, monkeypatch, CODING)
    file.chmod(0o600)
    write, during = Path.write_bytes, []

    def looking(path, data):
        write(path, data)
        if path.name == file.name + ".part" and path.parent == file.parent:
            during.append(stat.S_IMODE(path.stat().st_mode))
        return len(data)
    monkeypatch.setattr(Path, "write_bytes", looking)
    init.refresh_home(home)
    assert during == [0o600] and stat.S_IMODE(file.stat().st_mode) == 0o600 and file.read_text() == CODING_NEXT


def test_a_merge_that_cant_be_written_leaves_the_persons_file_whole(tmp_path, monkeypatch):
    mine = CODING.replace("max_cost", "# max_cost")
    init, _, home, file, _ = _edited_home(tmp_path, monkeypatch, mine)
    linked = tmp_path / "dotfiles.toml"     # kept elsewhere, as people do with settings
    file.replace(linked)
    file.symlink_to(linked)
    replace = init.os.replace

    def full_disk(*args):
        raise OSError("no space left")
    monkeypatch.setattr(init.os, "replace", full_disk)
    with pytest.raises(OSError):
        init.refresh_home(home)
    assert file.read_text() == mine
    monkeypatch.setattr(init.os, "replace", replace)
    init.refresh_home(home)
    assert file.is_symlink() and linked.read_text() == CODING_NEXT.replace("max_cost", "# max_cost")


def test_every_chat_in_the_home_shows_an_unresolved_collision(tmp_path, monkeypatch):
    run_module = importlib.import_module("modulus.cli.commands.run")
    home = tmp_path / "home"
    init_home(home, quiet=True)
    (home / "flows/coding.toml.new").write_text("newer\n")
    given = []

    def chat(*args, notes=None, **kwargs):
        given.extend(notes() if notes else [])
        return SimpleNamespace(run=lambda: None, restart_argv=None, session_settings=dict, update_first=False)
    monkeypatch.setattr("modulus.terminal.TerminalChat", chat)
    monkeypatch.setattr(run_module, "setup_if_needed", lambda *args, **kwargs: True)
    monkeypatch.setattr(run_module.signal, "signal", lambda *args: None)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test")
    for flow, where, shown in (("code", "home", True), ("flow", "home", True), ("code", "elsewhere", False)):
        monkeypatch.setenv(HOME_ENV, str(tmp_path / where))
        monkeypatch.chdir(home)
        given.clear()
        assert run_module.run(flow, open_browser=False, pull=False)
        assert ["coding.toml.new" in note for note in given] == ([True] if shown else []), (flow, where)
