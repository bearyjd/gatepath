"""Startup recovery of in-memory MAC pins left by a crash. NOT WIRED.

Works ONLY from the journal (:py:mod:`gatepath.mac_pin_journal`), never from
NetworkManager's ``Unsaved`` flag alone: many tools leave profiles unsaved, and
reverting those would overwrite someone else's change. For each entry:

* boot_id differs from this boot: in-memory state cannot have survived a
  reboot, so the entry is just dropped (NetworkManager is not touched);
* the profile's current value does not hash to the journaled value: someone
  else changed it; leave it alone and drop the entry;
* it matches and the profile is NOT unsaved: the pinned value was saved to
  disk since; only WARN (Gatepath never edits disk) and drop the entry;
* it matches and the profile is unsaved: compare-and-revert in memory;
* the profile was deleted: nothing to revert; drop the entry;
* NM read or revert failed: keep the entry for the next start.

The current boot_id unreadable: do nothing, keep the journal as is.
"""

from __future__ import annotations

import dataclasses
import enum
import logging
from dataclasses import dataclass
from typing import Callable, Optional, Protocol

from pathlib import Path

from gatepath.mac_pin_journal import Journal, JournalEntry, read_journal, save_journal, value_matches
from gatepath.nm_profile_pin import ProfileState, ReadOutcome, RevertOutcome, RevertResult

logger = logging.getLogger(__name__)


class ProfilePinner(Protocol):
    def read_state(self, profile_uuid: str) -> ProfileState: ...

    def revert(
        self,
        settings_path: str,
        matches: Callable[[Optional[str]], bool],
        original_policy: Optional[str],
    ) -> RevertResult: ...


class RecoveryStatus(enum.Enum):
    REVERTED = "reverted"
    DROPPED_OTHER_BOOT = "dropped_other_boot"
    DROPPED_PROFILE_GONE = "dropped_profile_gone"
    LEFT_ALONE_CHANGED = "left_alone_changed"
    WARN_SAVED_TO_DISK = "warn_saved_to_disk"
    READ_FAILED = "read_failed"
    REVERT_FAILED = "revert_failed"
    BOOT_UNKNOWN = "boot_unknown"


_KEEP = frozenset({RecoveryStatus.READ_FAILED, RecoveryStatus.REVERT_FAILED, RecoveryStatus.BOOT_UNKNOWN})


@dataclass(frozen=True)
class EntryResult:
    profile_uuid: str
    status: RecoveryStatus


@dataclass(frozen=True)
class RecoveryReport:
    journal: Journal
    results: tuple[EntryResult, ...]
    #: recover_from_file only: whether the updated journal was written back.
    saved: bool = False


def _recover_entry(entry: JournalEntry, boot_id: str, pinner: ProfilePinner) -> RecoveryStatus:
    if entry.boot_id != boot_id:
        return RecoveryStatus.DROPPED_OTHER_BOOT
    state = pinner.read_state(entry.profile_uuid)
    if state.outcome is ReadOutcome.PROFILE_GONE:
        return RecoveryStatus.DROPPED_PROFILE_GONE
    if state.outcome is not ReadOutcome.OK:
        return RecoveryStatus.READ_FAILED
    matches = lambda value: value_matches(entry, value)  # noqa: E731
    if not matches(state.current_value):
        return RecoveryStatus.LEFT_ALONE_CHANGED
    if not state.unsaved:
        logger.warning(
            "MAC pin: a pinned address was saved to disk on a profile; Gatepath "
            "does not edit disk. Reset that profile's cloned MAC policy by hand."
        )
        return RecoveryStatus.WARN_SAVED_TO_DISK
    result = pinner.revert(state.settings_path, matches, entry.original_policy)
    if result.outcome is RevertOutcome.REVERTED:
        return RecoveryStatus.REVERTED
    if result.outcome is RevertOutcome.VALUE_CHANGED:
        return RecoveryStatus.LEFT_ALONE_CHANGED
    return RecoveryStatus.REVERT_FAILED


def recover(
    journal: Journal, boot_id: Optional[str], pinner: ProfilePinner, *, now: float = 0.0
) -> RecoveryReport:
    """Process every entry; return the journal to persist and per-entry results."""
    if boot_id is None:
        logger.warning("MAC pin recovery skipped: current boot id unreadable")
        results = tuple(EntryResult(e.profile_uuid, RecoveryStatus.BOOT_UNKNOWN) for e in journal.entries)
        return RecoveryReport(journal=journal, results=results)
    remaining = journal
    results = []
    for entry in journal.entries:
        status = _recover_entry(entry, boot_id, pinner)
        logger.info("MAC pin recovery: %s", status.value)
        results.append(EntryResult(entry.profile_uuid, status))
        if status not in _KEEP:
            remaining = remaining.without(entry.profile_uuid)
    return RecoveryReport(journal=remaining, results=tuple(results))


def recover_from_file(
    path: Path, boot_id: Optional[str], pinner: ProfilePinner, *, now: float
) -> RecoveryReport:
    """Load, recover, and write back ONLY if the file read cleanly: a journal
    with a problem (over the cap, a malformed entry) is never overwritten, so
    entries this run could not see are not lost. ``now`` is the wall clock."""
    journal, problem = read_journal(path)
    report = recover(journal, boot_id, pinner, now=now)
    if problem is not None:
        logger.warning("MAC pin recovery: journal has a problem (%s); not rewriting it", problem)
        return report
    try:
        save_journal(report.journal, path)
    except Exception as exc:  # noqa: BLE001 - OSError or JournalFull; keep the old file
        logger.warning("MAC pin recovery: could not save the journal (%s)", type(exc).__name__)
        return report
    return dataclasses.replace(report, saved=True)
