"""Owner-only, atomic reads and writes for small app state files.

Shared by :py:mod:`gatepath.app_settings` and :py:mod:`gatepath.mac_pin_journal`.

Writing: the data goes to a fresh temporary name created with ``O_EXCL`` (a
planted file or symlink at that name makes the write fail, never redirects
it), is ``fchmod``-ed to 0600 before any data is written (independent of the
umask), is flushed to disk, and is renamed over the target. The directory is
then fsynced so the rename itself survives a crash. The parent directory is
created 0700 if missing; an existing parent must be a real directory (not a
symlink) owned by this user and not group- or world-writable.

Reading: the file is opened with ``O_NOFOLLOW | O_NONBLOCK`` and must be a
regular file owned by this user and not group- or world-writable, so a
symlink, FIFO or device node planted at the path is refused instead of
followed or blocked on. Its directory must pass the same check as for
writes, and a file with more than one hard link is refused. None of this defends against code already running as
this user, which can write these files directly.
"""

from __future__ import annotations

import logging
import os
import secrets
import stat
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_MODE = 0o600
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_FOREIGN_WRITE = stat.S_IWGRP | stat.S_IWOTH


def _check_private_dir(directory: Path) -> None:
    info = os.lstat(directory)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & _FOREIGN_WRITE
    ):
        raise PermissionError("state directory is not a private directory of this user")


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        logger.debug("directory fsync skipped (%s)", type(exc).__name__)
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        logger.debug("directory fsync failed (%s)", type(exc).__name__)
    finally:
        os.close(fd)


def _unlink_quietly(path: Path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def write_private_atomic(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data`` atomically, mode 0600. Raises OSError."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC, _MODE)
    try:
        # The open() mode is filtered by the umask; set it explicitly before
        # any data is written so the result never depends on it.
        os.fchmod(fd, _MODE)
        handle = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        _unlink_quietly(tmp)
        raise
    try:
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        _unlink_quietly(tmp)
        raise
    _fsync_dir(path.parent)


def read_private_file(path: Path, max_bytes: int) -> Optional[bytes]:
    """Up to ``max_bytes + 1`` bytes (so callers can detect oversize), or None
    if the file does not exist. Raises OSError for anything that is not a
    regular file owned by this user, or on a read error."""
    try:
        fd = os.open(path, _READ_FLAGS)
    except FileNotFoundError:
        return None
    try:
        _check_private_dir(path.parent)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise PermissionError("not a regular file owned by this user")
        if info.st_mode & _FOREIGN_WRITE:
            raise PermissionError("file is writable by other users")
        if info.st_nlink != 1:
            raise PermissionError("file has more than one hard link")
        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)
