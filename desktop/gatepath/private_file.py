"""Owner-only, atomic reads and writes for small app state files.

Shared by :py:mod:`gatepath.app_settings` and :py:mod:`gatepath.mac_pin_journal`;
:py:mod:`gatepath.private_lock` applies the same checks to its lock files.

Writing: the data goes to a fresh temporary name created with ``O_EXCL`` (a
planted file or symlink at that name makes the write fail, never redirects
it), is ``fchmod``-ed to 0600 before any data is written (independent of the
umask), is flushed to disk, and is renamed over the target. The directory is
then fsynced so the rename itself survives a crash. Missing directories are
created 0700 one level at a time (independent of the umask). Every directory
from the file's parent up to and including ``root`` (the XDG base directory)
must be a real directory (not a symlink) owned by this user and not
world-writable. Group write is accepted only for the user's own private group
(the user's primary gid, named after the user, with no other members), the
Debian/Ubuntu default under umask 002; any other group-writable directory is
refused with :py:class:`DirectoryNotPrivate`.

Reading: the file is opened with ``O_NOFOLLOW | O_NONBLOCK`` and must be a
regular file owned by this user and not group- or world-writable, so a
symlink, FIFO or device node planted at the path is refused instead of
followed or blocked on. Its directories up to ``root`` must pass the same
check as for writes, and a file with more than one hard link is refused. None of this defends against code already running as
this user, which can write these files directly.
"""

from __future__ import annotations

import grp
import logging
import os
import pwd
import secrets
import stat
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_MODE = 0o600
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_FOREIGN_WRITE = stat.S_IWGRP | stat.S_IWOTH


class DirectoryNotPrivate(PermissionError):
    """A state directory others could write to (or not a real directory of
    this user). Carries the directory and its mode for the user-facing
    message; resetting the journal does not fix this, fixing the mode does."""

    def __init__(self, path: Path, mode: int) -> None:
        super().__init__(f"{path} is not a private directory (mode {mode:o})")
        self.path = path
        self.mode = mode


def _is_user_private_group(gid: int) -> bool:
    """The user's primary group, named after the user, with no other members."""
    if gid != os.getgid():
        return False
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
        group = grp.getgrgid(gid)
    except KeyError:
        return False
    return group.gr_name == user and set(group.gr_mem) <= {user}


def _check_private_dir(directory: Path) -> None:
    info = os.lstat(directory)
    mode = stat.S_IMODE(info.st_mode)
    owned_dir = stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
    group_ok = not mode & stat.S_IWGRP or _is_user_private_group(info.st_gid)
    if not owned_dir or mode & stat.S_IWOTH or not group_ok:
        raise DirectoryNotPrivate(directory, mode)


def check_private_dirs(path: Path, *, root: Path) -> None:
    """Check the directories that already exist from ``path``'s parent up to
    ``root`` (missing ones will be created 0700). Raises
    :py:class:`DirectoryNotPrivate`, or ValueError if ``root`` does not contain
    ``path``."""
    for directory in _ancestors(path, root):
        try:
            _check_private_dir(directory)
        except FileNotFoundError:
            continue


def _ancestors(path: Path, root: Path) -> list[Path]:
    """The file's parent, then each directory up to and including ``root``."""
    if root not in path.parents:
        raise ValueError("root must be an ancestor of the path")
    chain = []
    directory = path.parent
    while directory != root:
        chain.append(directory)
        directory = directory.parent
    return chain + [root]


def _check_chain(path: Path, root: Path) -> None:
    for directory in _ancestors(path, root):
        _check_private_dir(directory)


def ensure_private_dirs(path: Path, *, root: Path) -> None:
    """Create ``path``'s missing directories 0700, then check every one up to
    ``root``. Raises :py:class:`DirectoryNotPrivate` or another OSError, or
    ValueError if ``root`` does not contain ``path``."""
    _ancestors(path, root)
    _make_private_dirs(path.parent)
    _check_chain(path, root)


def check_private_file(info: os.stat_result) -> None:
    """Raise PermissionError unless ``info`` (an ``fstat`` of an open file) is
    a regular file of this user that others cannot write, with one name."""
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError("not a regular file owned by this user")
    if info.st_mode & _FOREIGN_WRITE:
        raise PermissionError("file is writable by other users")
    if info.st_nlink != 1:
        raise PermissionError("file has more than one hard link")


def _make_private_dirs(directory: Path) -> None:
    """Create each missing level 0700, top down, whatever the umask."""
    missing = []
    while not os.path.lexists(directory):
        missing.append(directory)
        directory = directory.parent
    for level in reversed(missing):
        try:
            os.mkdir(level, 0o700)
        except FileExistsError:
            continue
        os.chmod(level, 0o700, follow_symlinks=False)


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


def write_private_atomic(path: Path, data: bytes, *, root: Path) -> None:
    """Replace ``path`` with ``data`` atomically, mode 0600. Raises OSError,
    or ValueError if ``root`` does not contain ``path``."""
    ensure_private_dirs(path, root=root)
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


def read_private_file(path: Path, max_bytes: int, *, root: Path) -> Optional[bytes]:
    """Up to ``max_bytes + 1`` bytes (so callers can detect oversize), or None
    if the file does not exist. Raises OSError for anything that is not a
    regular file owned by this user, or on a read error; ValueError if
    ``root`` does not contain ``path``."""
    _ancestors(path, root)
    try:
        fd = os.open(path, _READ_FLAGS)
    except FileNotFoundError:
        return None
    try:
        _check_chain(path, root)
        check_private_file(os.fstat(fd))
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
