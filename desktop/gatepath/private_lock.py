"""Exclusive advisory ``flock`` locks on owner-only files, with a bounded wait.

A lock file gets the checks of :py:mod:`gatepath.private_file`: its
directories up to ``root`` must be private, and it must be a regular file of
this user, not a symlink, not writable by others and with one name. Anything
else raises OSError, so the caller fails closed. A held lock raises
:py:class:`LockBusy` once ``timeout`` has passed; nothing here blocks in
``flock`` itself.

The kernel drops the lock when the process dies, however it dies. The file is
opened close-on-exec, so an exec'd child never inherits it. ``flock`` belongs
to the open file, so a second :py:func:`acquire_lock` in the SAME process also
finds the lock held.

A lock file may be removed only by its holder (``release(remove=True)``).
After taking the lock, :py:func:`acquire_lock` checks that the path still
names the file it locked, so nobody ends up holding a removed file while
someone else holds its replacement.
"""

from __future__ import annotations

import fcntl
import logging
import os
import time
from pathlib import Path
from typing import Optional

from gatepath.private_file import check_private_file, ensure_private_dirs

logger = logging.getLogger(__name__)

_MODE = 0o600
_OPEN_FLAGS = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_POLL_SECONDS = 0.02
#: Attempts to open a file that its holder keeps removing under us.
_MAX_REOPENS = 16


class LockBusy(OSError):
    """Another holder has the lock, and still had it when the wait ended."""


class HeldLock:
    """A held lock. There is deliberately no finalizer: losing the reference
    keeps the lock until the process exits (fail closed) instead of silently
    exposing what it protects. Usable as a context manager."""

    def __init__(self, fd: int, path: Path) -> None:
        self._fd: Optional[int] = fd
        self._path = path

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self, *, remove: bool = False) -> None:
        """Release once; later calls do nothing. ``remove`` deletes the file
        first, while the lock still excludes everyone else."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if remove and _is_current(fd, self._path):
                os.unlink(self._path)
        except OSError as exc:
            logger.debug("lock file not removed (%s)", type(exc).__name__)
        finally:
            _unlock(fd)

    def __enter__(self) -> "HeldLock":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def acquire_lock(path: Path, *, root: Path, timeout: float) -> HeldLock:
    """Take the lock at ``path``, creating the file 0600 if needed. A
    ``timeout`` of 0 tries without waiting. Raises :py:class:`LockBusy`, or
    another OSError if the file or its directories fail the checks."""
    deadline = time.monotonic() + timeout
    ensure_private_dirs(path, root=root)
    for _ in range(_MAX_REOPENS):
        fd = _open(path)
        if fd is None:
            continue
        try:
            current = _lock_current(fd, path, deadline)
        except BaseException:
            os.close(fd)
            raise
        if current:
            return HeldLock(fd, path)
        os.close(fd)
    raise LockBusy("lock file kept being replaced")


def _open(path: Path) -> Optional[int]:
    """The lock file, or None if it was removed between the two attempts."""
    try:
        fd = os.open(path, _OPEN_FLAGS | os.O_CREAT | os.O_EXCL, _MODE)
    except FileExistsError:
        try:
            return os.open(path, _OPEN_FLAGS)
        except FileNotFoundError:
            return None
    try:
        os.fchmod(fd, _MODE)  # whatever the umask
    except BaseException:
        os.close(fd)
        raise
    return fd


def _lock_current(fd: int, path: Path, deadline: float) -> bool:
    """Lock ``fd``. False if its holder removed the file, so it must be reopened."""
    info = os.fstat(fd)
    if info.st_nlink == 0:
        return False
    check_private_file(info)
    _flock_until(fd, deadline)
    return _is_current(fd, path)


def _flock_until(fd: int, deadline: float) -> None:
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            left = deadline - time.monotonic()
            if left <= 0:
                raise LockBusy("lock is held") from None
            time.sleep(min(_POLL_SECONDS, left))


def _is_current(fd: int, path: Path) -> bool:
    try:
        named = os.lstat(path)
    except FileNotFoundError:
        return False
    opened = os.fstat(fd)
    return (named.st_dev, named.st_ino) == (opened.st_dev, opened.st_ino)


def _unlock(fd: int) -> None:
    try:
        # Explicit, so a forked child sharing this open file cannot keep it.
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError as exc:
        logger.debug("unlock failed (%s)", type(exc).__name__)
    finally:
        os.close(fd)
