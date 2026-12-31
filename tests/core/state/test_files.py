# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Files replaced whole, and files that are held (modulus/core/state/files.py)."""
import os
import stat
import subprocess
import threading

import pytest

from modulus.core.state.files import hold_file, is_held, write_atomic
from tests.support.python_process import start_python


@pytest.fixture
def usual_umask():
    before = os.umask(0o022)
    yield
    os.umask(before)


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_a_written_file_has_the_permissions_it_should_from_its_first_moment(tmp_path, monkeypatch, usual_umask):
    during = []
    replace = os.replace

    def looking(temporary, path):
        during.append(_mode(temporary))
        replace(temporary, path)
    monkeypatch.setattr(os, "replace", looking)
    wrong = []
    for before, private, expected in ((None, False, 0o644), (0o600, False, 0o600), (0o755, False, 0o755),
                                      (None, True, 0o600), (0o644, True, 0o600)):
        path = tmp_path / "file.json"
        path.unlink(missing_ok=True)
        if before is not None:
            path.write_text("old")
            path.chmod(before)
        write_atomic(path, "new", private=private)
        if (path.read_text(), during.pop(), _mode(path)) != ("new", expected, expected):
            wrong.append((before, private, oct(_mode(path))))
    assert not wrong


def test_a_private_temporary_file_is_made_private(tmp_path, monkeypatch, usual_umask):
    made = []
    fchmod = os.fchmod

    def looking(opened, mode):
        made.append(stat.S_IMODE(os.fstat(opened).st_mode))
        fchmod(opened, mode)
    monkeypatch.setattr(os, "fchmod", looking)
    write_atomic(tmp_path / "file.json", b"new", private=True)
    assert made == [0o600]


def test_a_write_that_fails_leaves_the_old_file_and_nothing_else(tmp_path, monkeypatch):
    path = tmp_path / "file.json"
    path.write_text("old")

    def fails(*_):
        raise OSError("no space left")
    for step in ("fsync", "replace"):
        with monkeypatch.context() as patch:
            patch.setattr(os, step, fails)
            with pytest.raises(OSError, match="no space left"):
                write_atomic(path, "new", durable=True)
        assert [(p.name, p.read_text()) for p in tmp_path.iterdir()] == [("file.json", "old")], step


def test_text_is_utf_8_and_the_name_may_be_as_long_as_a_name_can_be(tmp_path):
    path = tmp_path / ("n" * 255)
    write_atomic(path, "é\n")
    assert path.read_bytes() == "é\n".encode()


def test_a_missing_folder_isnt_made(tmp_path):
    with pytest.raises(FileNotFoundError):
        write_atomic(tmp_path / "gone" / "file.json", "new")
    with pytest.raises(FileNotFoundError):
        hold_file(tmp_path / "gone" / "file.lock")
    assert not (tmp_path / "gone").exists()


def test_who_may_hold_a_file_that_is_held(tmp_path):
    path, wrong = tmp_path / "file.lock", []
    for first, second, both in ((False, False, False), (False, True, False), (True, False, False), (True, True, True)):
        with hold_file(path, shared=first):
            try:
                hold_file(path, shared=second, wait=False).close()
                could = True
            except BlockingIOError:
                could = False
            if (could, is_held(path)) != (both, not first):
                wrong.append((first, second))
        assert not is_held(path)
    assert not wrong
    assert not is_held(tmp_path / "never made")


def test_holding_waits_for_another_thread(tmp_path):
    path, order = tmp_path / "file.lock", []

    def second():
        with hold_file(path):
            order.append("second")
    with hold_file(path):
        thread = threading.Thread(target=second)
        thread.start()
        thread.join(0.2)
        order.append("first")
    thread.join(30)
    assert order == ["first", "second"]


def test_a_file_isnt_held_any_more_when_its_process_is_killed(tmp_path):
    path = tmp_path / "file.lock"
    process = start_python("-c", "import sys, time; from pathlib import Path; "
                           "from modulus.core.state.files import hold_file; held = hold_file(Path(sys.argv[1])); "
                           "print('held', flush=True); time.sleep(60)", str(path), stdout=subprocess.PIPE)
    try:
        assert process.stdout is not None and process.stdout.readline() == "held\n" and is_held(path)
    finally:
        process.kill()
        process.communicate()
    assert not is_held(path)


def test_a_private_lock_is_made_private(tmp_path, usual_umask):
    for name, private, expected in (("own", True, 0o600), ("shared", False, 0o644)):
        hold_file(tmp_path / name, private=private).close()
        assert _mode(tmp_path / name) == expected, name
