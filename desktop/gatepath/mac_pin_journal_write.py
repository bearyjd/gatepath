"""Stage 2 (NOT WIRED): every locked journal update, and the user's reset.

:py:func:`record_pin` is the only way a pin may add a journal entry; its
result says whether to pin and, when not, what to tell the user.
:py:func:`reset_journal` moves an unreadable or full journal aside.

Two kinds of ``flock`` guard against a second Gatepath instance of this user:

* the journal lock, held for each read-modify-write only (never across an NM
  call), waited for at most :py:data:`JOURNAL_LOCK_TIMEOUT` seconds;
* one lock per pinned profile, taken by :py:func:`record_pin` BEFORE the entry
  is written and held until :py:func:`clear_pin` or :py:func:`release_pin`.
  It is never waited for. An entry whose lock is free has no live owner.

A lock that cannot be taken means no pin.
"""

from __future__ import annotations

import enum
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from gatepath.mac_pin_journal import (
    Journal,
    JournalEntry,
    JournalFull,
    JournalUnreadable,
    journal_root,
    load_journal_for_update,
    lock_path,
    pin_lock_path,
    read_journal,
    save_journal,
)
from gatepath.private_file import DirectoryNotPrivate, check_private_dirs
from gatepath.private_lock import HeldLock, LockBusy, acquire_lock

logger = logging.getLogger("gatepath.mac_pin_journal")


#: The journal lock is only held for one small file read and write.
JOURNAL_LOCK_TIMEOUT = 2.0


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
    LOCKED = "locked"  # refuse: another instance holds the journal or this profile


@dataclass(frozen=True)
class RecordedPin:
    """This instance's journaled pin and the lock that marks it live. Keep it
    until exactly one of :py:func:`clear_pin` or :py:func:`release_pin`."""

    path: Path
    profile_uuid: str = field(repr=False)
    lock: HeldLock = field(repr=False)


@dataclass(frozen=True)
class JournalWriteResult:
    status: JournalWrite
    #: The journal file, for FULL and UNREADABLE: shown to the user with the
    #: reset path (:py:func:`reset_journal`); for DIRECTORY_NOT_PRIVATE, the
    #: offending directory, with its ``mode``.
    path: Optional[Path] = None
    mode: Optional[int] = None
    #: Only for OK.
    pin: Optional[RecordedPin] = None


def _directory_problem(path: Path) -> Optional[JournalWriteResult]:
    try:
        check_private_dirs(path, root=journal_root(path))
    except DirectoryNotPrivate as exc:
        logger.warning("MAC pin journal directory is not private (mode %o); not pinning", exc.mode)
        return JournalWriteResult(JournalWrite.DIRECTORY_NOT_PRIVATE, exc.path, exc.mode)
    return None


def _lock_failure(exc: OSError) -> JournalWriteResult:
    logger.warning("MAC pin lock not taken (%s)", type(exc).__name__)
    return JournalWriteResult(JournalWrite.LOCKED if isinstance(exc, LockBusy) else JournalWrite.FAILED)


def _journal_lock(path: Path) -> HeldLock:
    return acquire_lock(lock_path(path), root=journal_root(path), timeout=JOURNAL_LOCK_TIMEOUT)


def try_pin_lock(path: Path, profile_uuid: str) -> HeldLock:
    """The profile's lifetime lock, without waiting. Raises
    :py:class:`gatepath.private_lock.LockBusy` while a live instance (this one
    included) has the profile pinned, or another OSError."""
    return acquire_lock(pin_lock_path(path, profile_uuid), root=journal_root(path), timeout=0)


def read_shared(path: Path) -> tuple[Journal, Optional[JournalWriteResult]]:
    """The valid entries, read under the journal lock, and what stops the
    journal being used, for the user (None if it reads cleanly)."""
    blocked = _directory_problem(path)
    if blocked is not None:
        return Journal(), blocked
    try:
        with _journal_lock(path):
            journal, problem = read_journal(path)
    except OSError as exc:
        return Journal(), _lock_failure(exc)
    if problem is not None:
        logger.warning("MAC pin journal has a problem (%s)", problem)
        return journal, JournalWriteResult(JournalWrite.UNREADABLE, path)
    return journal, None


def record_pin(path: Path, entry: JournalEntry) -> JournalWriteResult:
    """The pin path's journal write. Never overwrites an unreadable journal,
    never replaces an entry for the same profile, never exceeds the cap. On
    ``OK`` the caller owns ``result.pin`` and its lock."""
    blocked = _directory_problem(path)
    if blocked is not None:
        return blocked
    try:
        with _journal_lock(path):
            return _record_locked(path, entry)
    except OSError as exc:
        return _lock_failure(exc)


def _record_locked(path: Path, entry: JournalEntry) -> JournalWriteResult:
    journal, problem = read_journal(path)
    if problem is not None:
        logger.warning("MAC pin journal unreadable (%s); not pinning", problem)
        return JournalWriteResult(JournalWrite.UNREADABLE, path)
    if journal.has_profile(entry.profile_uuid):
        return JournalWriteResult(JournalWrite.PROFILE_HAS_ENTRY)
    if journal.is_full:
        return JournalWriteResult(JournalWrite.FULL, path)
    pin_lock = try_pin_lock(path, entry.profile_uuid)
    try:
        save_journal(journal.with_entry(entry), path)
    except OSError as exc:
        pin_lock.release(remove=True)
        logger.warning("MAC pin journal write failed (%s); not pinning", type(exc).__name__)
        return JournalWriteResult(JournalWrite.FAILED)
    except BaseException:
        pin_lock.release(remove=True)
        raise
    return JournalWriteResult(JournalWrite.OK, pin=RecordedPin(path, entry.profile_uuid, pin_lock))


def update_journal(path: Path, change: Callable[[Journal], Journal]) -> bool:
    """One locked read-modify-write. False, with the file left as it was, if
    the lock, the read or the write failed."""
    try:
        with _journal_lock(path):
            journal = load_journal_for_update(path)
            updated = change(journal)
            if updated != journal:
                save_journal(updated, path)
    except (OSError, JournalUnreadable, JournalFull) as exc:
        logger.warning("MAC pin journal not updated (%s)", type(exc).__name__)
        return False
    return True


def confirm_pin(pin: RecordedPin, *, unsaved_flag_verified: bool) -> bool:
    """``CONFIRM_JOURNAL``: mark this instance's entry confirmed."""
    _require_held(pin)
    return update_journal(
        pin.path, lambda j: j.confirm(pin.profile_uuid, unsaved_flag_verified=unsaved_flag_verified)
    )


def clear_pin(pin: RecordedPin) -> bool:
    """``CLEAR_JOURNAL``: drop the entry, then release its lock. The lock is
    released even if the update failed (False): recovery then resolves the
    leftover entry."""
    _require_held(pin)
    try:
        return update_journal(pin.path, lambda j: j.without(pin.profile_uuid))
    finally:
        pin.lock.release(remove=True)


def release_pin(pin: RecordedPin) -> None:
    """``RELEASE_PIN_LOCK``: hand the entry, still journaled, to recovery."""
    pin.lock.release(remove=True)


def _require_held(pin: RecordedPin) -> None:
    if not pin.lock.held:
        raise ValueError("the pin's lock was already released")


_STAMP_RE = re.compile(r"[A-Za-z0-9_-]+")


def reset_journal(path: Path, *, stamp: str) -> Optional[Path]:
    """The user's reset for an unreadable or full journal: move the file
    aside to ``<name>.bad-<stamp>`` (never delete it; it may be the only
    record of a leftover pin). Returns the new path, or None if there was no
    journal. Raises FileExistsError rather than replace an earlier reset, and
    another OSError if the journal lock cannot be taken.

    Hard link, then unlink the journal name ONLY while it is still the same
    inode: a writer that atomically replaced the journal in between keeps
    its new file (only a sub-millisecond window between that check and the
    unlink remains). A crash after the link leaves both names on one inode;
    running the reset again with the same stamp completes it."""
    if not _STAMP_RE.fullmatch(stamp):
        raise ValueError("reset stamp must be a plain token")
    if not os.path.lexists(path):
        return None
    with _journal_lock(path):
        return _move_aside(path, path.with_name(f"{path.name}.bad-{stamp}"))


def _move_aside(path: Path, target: Path) -> Optional[Path]:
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
