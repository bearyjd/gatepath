"""gatepath.private_lock: checked, bounded, exclusive lock files."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from gatepath.private_file import DirectoryNotPrivate
from gatepath.private_lock import LockBusy, acquire_lock


def _take(path: Path, timeout: float = 0):
    return acquire_lock(path, root=path.parent, timeout=timeout)


@pytest.mark.parametrize("umask", [0o000, 0o022, 0o077, 0o777])
def test_a_new_lock_file_is_0600_under_any_umask(tmp_path: Path, umask: int) -> None:
    old = os.umask(umask)
    try:
        lock = _take(tmp_path / "l")
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "l").stat().st_mode) == 0o600
    lock.release()


def test_a_held_lock_is_busy_until_released(tmp_path: Path) -> None:
    with _take(tmp_path / "l"):
        with pytest.raises(LockBusy):
            _take(tmp_path / "l")
    _take(tmp_path / "l").release()


def test_the_wait_is_bounded(tmp_path: Path) -> None:
    with _take(tmp_path / "l"):
        started = time.monotonic()
        with pytest.raises(LockBusy):
            _take(tmp_path / "l", timeout=0.2)
        assert 0.2 <= time.monotonic() - started < 10


def test_a_waiter_gets_a_live_file_when_the_holder_removes_the_old_one(tmp_path: Path) -> None:
    path = tmp_path / "l"
    holder = _take(path)
    timer = threading.Timer(0.2, lambda: holder.release(remove=True))
    timer.start()
    waiter = _take(path, timeout=10)
    timer.join()
    # The waiter must hold the file now at the path, not the removed one.
    with pytest.raises(LockBusy):
        _take(path)
    waiter.release()


def test_release_removes_only_its_own_file_and_runs_once(tmp_path: Path) -> None:
    path = tmp_path / "l"
    lock = _take(path)
    path.unlink()
    path.write_text("someone else's")
    lock.release(remove=True)
    assert path.read_text() == "someone else's"
    assert not lock.held
    lock.release(remove=True)


def test_an_exec_d_child_does_not_keep_the_lock(tmp_path: Path) -> None:
    lock = _take(tmp_path / "l")
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE, close_fds=False)
    try:
        os.close(lock._fd)  # noqa: SLF001 - as if this process died, without LOCK_UN
        _take(tmp_path / "l").release()
    finally:
        child.communicate(b"\n", timeout=30)


def test_a_directory_others_can_write_is_refused(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    with pytest.raises(DirectoryNotPrivate):
        _take(shared / "l")
    assert list(shared.iterdir()) == []


def test_a_lock_file_of_another_user_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from gatepath import private_lock

    (tmp_path / "l").touch(0o600)
    real = os.fstat

    def foreign(fd: int) -> os.stat_result:
        fields = list(real(fd))
        fields[stat.ST_UID] += 1
        return os.stat_result(fields)

    monkeypatch.setattr(private_lock.os, "fstat", foreign)
    with pytest.raises(PermissionError):
        _take(tmp_path / "l")
