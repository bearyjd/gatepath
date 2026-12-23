"""Startup recovery of in-memory MAC pins left by a crash. NOT WIRED.

Works ONLY from the journal (:py:mod:`gatepath.mac_pin_journal`), never from
NetworkManager's ``Unsaved`` flag alone: many tools leave profiles unsaved, and
reverting those would overwrite someone else's change. For each entry:

* boot_id differs from this boot: in-memory state cannot have survived a
  reboot, so the entry is dropped. The profile is only READ first: if it
  still holds the pinned value, another tool saved it to disk, so WARN once
  (nothing is edited);
* the profile's current value does not hash to the journaled value:
  - the entry is unconfirmed (NM never acknowledged the pin) and younger than
    :py:data:`PENDING_WINDOW_SECONDS`: a queued Update2 may still land, so
    KEEP it and re-run recovery later (the window bounds this);
  - otherwise someone else changed it (or the pin never landed): leave it
    alone and drop the entry. This matches the session, where only a
    confirmed pin lets a non-pin value clear the entry;
* it matches and the profile is NOT unsaved: if the entry records that NM
  was seen marking the pin Unsaved, the value was saved to disk since; only
  WARN (Gatepath never edits disk) and drop the entry. Otherwise the flag
  cannot tell disk from memory: keep the entry (FLAG_UNRELIABLE);
* it matches and the profile is unsaved: compare-and-revert in memory;
* the profile was deleted: nothing to revert; drop the entry;
* NM read or revert failed: keep the entry for the next start.

The current boot_id unreadable: do nothing, keep the journal as is.

Another instance of this user may be running with a live pin in the same
journal. :py:func:`recover_from_file` therefore takes each entry's lifetime
lock first and SKIPS the entry (``KEPT_LOCKED``) while it is held; if that
instance dies, a later run gets the lock and handles the entry.
"""

from __future__ import annotations

import dataclasses
import enum
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Protocol

from gatepath.mac_pin_clock import PinClock
from gatepath.mac_pin_journal import (
    Journal,
    JournalEntry,
    value_matches,
)
from gatepath.mac_pin_journal_write import (
    JournalWriteResult,
    read_shared,
    try_pin_lock,
    update_journal,
)
from gatepath.nm_profile_pin import (
    ProfileState,
    ReadOutcome,
    RevertOutcome,
    RevertResult,
)

logger = logging.getLogger(__name__)


class ProfilePinner(Protocol):
    def read_state(self, profile_uuid: str) -> ProfileState: ...

    def revert(
        self,
        settings_path: str,
        matches: Callable[[Optional[str]], bool],
        original_policy: Optional[str],
        *,
        unsaved_flag_verified: bool = False,
    ) -> RevertResult: ...


class RecoveryStatus(enum.Enum):
    REVERTED = "reverted"
    KEPT_PENDING = "kept_pending"
    DROPPED_OTHER_BOOT = "dropped_other_boot"
    DROPPED_PROFILE_GONE = "dropped_profile_gone"
    LEFT_ALONE_CHANGED = "left_alone_changed"
    WARN_SAVED_TO_DISK = "warn_saved_to_disk"
    READ_FAILED = "read_failed"
    REVERT_FAILED = "revert_failed"
    BOOT_UNKNOWN = "boot_unknown"
    FLAG_UNRELIABLE = "flag_unreliable"  # cannot tell disk from memory; keep
    KEPT_LOCKED = "kept_locked"  # pinned by a live instance, or its lock is unusable


_KEEP = frozenset({
    RecoveryStatus.READ_FAILED,
    RecoveryStatus.REVERT_FAILED,
    RecoveryStatus.BOOT_UNKNOWN,
    RecoveryStatus.KEPT_PENDING,
    RecoveryStatus.FLAG_UNRELIABLE,
    RecoveryStatus.KEPT_LOCKED,
})

#: How long an unconfirmed entry is kept while its value does not show the
#: pin (a queued Update2 may still land). CLOCK_BOOTTIME seconds since
#: creation, within the same boot (other-boot entries never get here).
PENDING_WINDOW_SECONDS = 10 * 60.0


def _may_still_land(entry: JournalEntry, now: float) -> bool:
    age = now - entry.created_boottime
    return not entry.confirmed and 0 <= age < PENDING_WINDOW_SECONDS


@dataclass(frozen=True)
class EntryResult:
    profile_uuid: str = field(repr=False)  # identifiers stay out of logs
    status: RecoveryStatus


@dataclass(frozen=True)
class RecoveryReport:
    journal: Journal
    results: tuple[EntryResult, ...]
    #: recover_from_file only: the journal read cleanly and every entry this
    #: run resolved is gone from the file.
    saved: bool = False
    #: recover_from_file only: why the journal could not be used (directory
    #: not private, unreadable, or locked), for the user; None when it was clean.
    blocked: Optional[JournalWriteResult] = None


def _other_boot(entry: JournalEntry, pinner: ProfilePinner) -> RecoveryStatus:
    """An in-memory pin does not survive a reboot. Read only: if the profile
    still holds the pinned value, another tool saved it to disk, so warn once
    (the entry is dropped either way; nothing is edited)."""
    state = pinner.read_state(entry.profile_uuid)
    if state.outcome is ReadOutcome.OK and value_matches(entry, state.current_value):
        logger.warning(
            "MAC pin: a pin from an earlier boot is still in a profile (saved to disk by "
            "another tool); Gatepath does not edit disk. Reset that profile's MAC policy by hand."
        )
        return RecoveryStatus.WARN_SAVED_TO_DISK
    return RecoveryStatus.DROPPED_OTHER_BOOT


def _recover_entry(
    entry: JournalEntry, boot_id: str, pinner: ProfilePinner, now: float
) -> RecoveryStatus:
    if entry.boot_id != boot_id:
        return _other_boot(entry, pinner)
    state = pinner.read_state(entry.profile_uuid)
    if state.outcome is ReadOutcome.PROFILE_GONE:
        return RecoveryStatus.DROPPED_PROFILE_GONE
    if state.outcome is not ReadOutcome.OK:
        return RecoveryStatus.READ_FAILED
    matches = lambda value: value_matches(entry, value)  # noqa: E731
    if not matches(state.current_value):
        if _may_still_land(entry, now):
            return RecoveryStatus.KEPT_PENDING
        return RecoveryStatus.LEFT_ALONE_CHANGED
    if not state.unsaved and not entry.unsaved_flag_verified:
        return RecoveryStatus.FLAG_UNRELIABLE
    if not state.unsaved:
        logger.warning(
            "MAC pin: a pinned address was saved to disk on a profile; Gatepath "
            "does not edit disk. Reset that profile's cloned MAC policy by hand."
        )
        return RecoveryStatus.WARN_SAVED_TO_DISK
    result = pinner.revert(
        state.settings_path, matches, entry.original_policy,
        unsaved_flag_verified=entry.unsaved_flag_verified,
    )
    if result.outcome is RevertOutcome.REVERTED:
        return RecoveryStatus.REVERTED
    if result.outcome is RevertOutcome.VALUE_CHANGED:
        return RecoveryStatus.LEFT_ALONE_CHANGED
    if result.outcome is RevertOutcome.PIN_PERSISTED:
        return RecoveryStatus.WARN_SAVED_TO_DISK
    if result.outcome is RevertOutcome.UNSAVED_FLAG_UNRELIABLE:
        return RecoveryStatus.FLAG_UNRELIABLE
    return RecoveryStatus.REVERT_FAILED


def recover(
    journal: Journal, boot_id: Optional[str], pinner: ProfilePinner, *, clock: PinClock
) -> RecoveryReport:
    """Process every entry; return the journal to persist and per-entry results.
    ``clock`` must be the same :py:class:`PinClock` the session uses."""
    now = clock.boottime()
    if boot_id is None:
        logger.warning("MAC pin recovery skipped: current boot id unreadable")
        results = tuple(EntryResult(e.profile_uuid, RecoveryStatus.BOOT_UNKNOWN) for e in journal.entries)
        return RecoveryReport(journal=journal, results=results)
    remaining = journal
    results = []
    for entry in journal.entries:
        status = _recover_entry(entry, boot_id, pinner, now)
        logger.info("MAC pin recovery: %s", status.value)
        results.append(EntryResult(entry.profile_uuid, status))
        if status not in _KEEP:
            remaining = remaining.without(entry.profile_uuid)
    return RecoveryReport(journal=remaining, results=tuple(results))


def recover_from_file(
    path: Path, boot_id: Optional[str], pinner: ProfilePinner, *, clock: PinClock
) -> RecoveryReport:
    """Recover the entries no live instance holds, removing each resolved one
    from the file in its own locked update, so an entry another instance adds
    meanwhile is kept. The journal lock is never held across an NM call. A
    journal with a problem (over the cap, a malformed entry) is never
    rewritten, so entries this run could not see are not lost."""
    snapshot, blocked = read_shared(path)
    if boot_id is None:
        report = recover(snapshot, boot_id, pinner, clock=clock)
        return dataclasses.replace(report, saved=blocked is None, blocked=blocked)
    remaining, results, saved = snapshot, [], blocked is None
    for uuid in (e.profile_uuid for e in snapshot.entries):
        status, cleared = _recover_unlocked(path, uuid, boot_id, pinner, clock)
        saved = saved and cleared
        if status is not None:
            results.append(EntryResult(uuid, status))
        if status not in _KEEP:
            remaining = remaining.without(uuid)
    return RecoveryReport(remaining, tuple(results), saved=saved, blocked=blocked)


def _recover_unlocked(
    path: Path, uuid: str, boot_id: str, pinner: ProfilePinner, clock: PinClock
) -> tuple[Optional[RecoveryStatus], bool]:
    """One entry, holding its lock throughout: its status (None if its owner
    resolved it since the snapshot) and whether the file is up to date."""
    try:
        lock = try_pin_lock(path, uuid)
    except OSError as exc:
        logger.info("MAC pin recovery: entry skipped, lock not taken (%s)", type(exc).__name__)
        return RecoveryStatus.KEPT_LOCKED, True
    try:
        # Read again under the lock: the owner may have changed the entry
        # between the snapshot and its release.
        journal, blocked = read_shared(path)
        entry = next((e for e in journal.entries if e.profile_uuid == uuid), None)
        if entry is None:
            gone = blocked is None
            return (None if gone else RecoveryStatus.KEPT_LOCKED), gone
        status = recover(Journal((entry,)), boot_id, pinner, clock=clock).results[0].status
        if status in _KEEP:
            return status, True
        return status, blocked is None and update_journal(path, lambda j: j.without(uuid))
    finally:
        lock.release(remove=True)
