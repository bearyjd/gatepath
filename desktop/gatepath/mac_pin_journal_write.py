"""Stage 2 (NOT WIRED): the pin path's journal write, and the user's reset.

:py:func:`record_pin` is the only way a pin may add a journal entry; its
result says whether to pin and, when not, what to tell the user.
:py:func:`reset_journal` moves an unreadable or full journal aside.
"""

from __future__ import annotations

import enum
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from gatepath.mac_pin_journal import (
    JournalEntry,
    journal_root,
    read_journal,
    save_journal,
)
from gatepath.private_file import DirectoryNotPrivate, check_private_dirs

logger = logging.getLogger("gatepath.mac_pin_journal")


class JournalWrite(enum.Enum):
    """Result of :py:func:`record_pin`. Only ``OK`` allows the pin."""

    OK = "ok"
    PROFILE_HAS_ENTRY = "profile_has_entry"  # refuse: an older pin is unresolved
    FULL = "full"  # refuse; tell the user, with the reset path
    UNREADABLE = "unreadable"  # refuse; tell the user, with the reset path
    FAILED = "failed"  # the write itself failed
    #: A state directory up to the XDG root is writable by others: refuse and
    #: tell the user which directory and mode (a reset would not help).
    DIRECTORY_NOT_PRIVATE = "directory_not_private"


@dataclass(frozen=True)
class JournalWriteResult:
    status: JournalWrite
    #: The journal file, for FULL and UNREADABLE: shown to the user with the
    #: reset path (:py:func:`reset_journal`); for DIRECTORY_NOT_PRIVATE, the
    #: offending directory, with its ``mode``.
    path: Optional[Path] = None
    mode: Optional[int] = None


def _directory_problem(path: Path) -> Optional[JournalWriteResult]:
    try:
        check_private_dirs(path, root=journal_root(path))
    except DirectoryNotPrivate as exc:
        logger.warning("MAC pin journal directory is not private (mode %o); not pinning", exc.mode)
        return JournalWriteResult(JournalWrite.DIRECTORY_NOT_PRIVATE, exc.path, exc.mode)
    return None


def journal_problem(path: Path) -> Optional[JournalWriteResult]:
    """What stops this journal being used, for the user: DIRECTORY_NOT_PRIVATE
    (directory and mode) or UNREADABLE (path). None if it reads cleanly."""
    blocked = _directory_problem(path)
    if blocked is not None:
        return blocked
    if read_journal(path)[1] is not None:
        return JournalWriteResult(JournalWrite.UNREADABLE, path)
    return None


def record_pin(path: Path, entry: JournalEntry) -> JournalWriteResult:
    """The pin path's journal write. Never overwrites an unreadable journal,
    never replaces an entry for the same profile, never exceeds the cap."""
    blocked = _directory_problem(path)
    if blocked is not None:
        return blocked
    journal, problem = read_journal(path)
    if problem is not None:
        logger.warning("MAC pin journal unreadable (%s); not pinning", problem)
        return JournalWriteResult(JournalWrite.UNREADABLE, path)
    if journal.has_profile(entry.profile_uuid):
        return JournalWriteResult(JournalWrite.PROFILE_HAS_ENTRY)
    if journal.is_full:
        return JournalWriteResult(JournalWrite.FULL, path)
    try:
        save_journal(journal.with_entry(entry), path)
    except OSError as exc:
        logger.warning("MAC pin journal write failed (%s); not pinning", type(exc).__name__)
        return JournalWriteResult(JournalWrite.FAILED)
    return JournalWriteResult(JournalWrite.OK)


_STAMP_RE = re.compile(r"[A-Za-z0-9_-]+")


def reset_journal(path: Path, *, stamp: str) -> Optional[Path]:
    """The user's reset for an unreadable or full journal: move the file
    aside to ``<name>.bad-<stamp>`` (never delete it; it may be the only
    record of a leftover pin). Returns the new path, or None if there was no
    journal. Raises FileExistsError rather than replace an earlier reset.

    Hard link, then unlink the journal name ONLY while it is still the same
    inode: a writer that atomically replaced the journal in between keeps
    its new file (only a sub-millisecond window between that check and the
    unlink remains). A crash after the link leaves both names on one inode;
    running the reset again with the same stamp completes it."""
    if not _STAMP_RE.fullmatch(stamp):
        raise ValueError("reset stamp must be a plain token")
    target = path.with_name(f"{path.name}.bad-{stamp}")
    try:
        os.link(path, target, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except FileExistsError:
        if not _same_inode(path, target):
            raise
    if _same_inode(path, target):
        os.unlink(path)
    else:
        logger.warning("MAC pin journal was replaced during the reset; keeping the new one")
    return target


def _same_inode(a: Path, b: Path) -> bool:
    try:
        sa, sb = os.lstat(a), os.lstat(b)
    except FileNotFoundError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)
