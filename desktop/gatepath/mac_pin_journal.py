"""Crash journal for in-memory MAC pins (``$XDG_STATE_HOME/gatepath/mac-pins.json``).

Written BEFORE a pin is applied, so a crash between pin and revert leaves a
record that startup recovery (:py:mod:`gatepath.mac_pin_recovery`) can use to
compare-and-revert. It does not store the MAC in clear: each entry stores a
random per-entry salt and ``SHA-256(salt || mac)``, enough to recognise the
pinned value later. This only keeps the address from casual reading; it is
NOT a security boundary. A locally administered unicast MAC has at most 46
free bits and the salt sits beside the hash, so the address can be recovered
by brute force, and anyone holding a candidate MAC can confirm it at once. The original policy keyword is
stored so recovery knows what to restore; it is restricted to the keywords a
pin is ever allowed for (``random``, ``stable``) or unset, never an address.

The file is untrusted input: anything that fails the schema is dropped and
logged; for recovery a corrupt file reads as an empty journal, but
:py:func:`load_journal_for_update` refuses it so a pin never overwrites it.
At most :py:data:`MAX_ENTRIES` entries are accepted. Writes are atomic and
mode 0600. :py:class:`Journal` is immutable; updates return a new object.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import enum
import logging
import math
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

from gatepath.mac_handoff import normalise_mac
from gatepath.mac_pin_clock import PinClock
from gatepath.private_file import (
    DirectoryNotPrivate,
    check_private_dirs,
    read_private_file,
    write_private_atomic,
)

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
RESTORABLE_POLICIES = frozenset({"random", "stable"})

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SALT_RE = re.compile(r"[0-9a-f]{32}")
_HASH_RE = re.compile(r"[0-9a-f]{64}")
_MAX_BYTES = 64 * 1024
#: At most one pin per Wi-Fi device can be live; anything longer is corrupt.
MAX_ENTRIES = 16


@dataclass(frozen=True)
class JournalEntry:
    # Identifiers stay out of repr: reprs end up in logs and tracebacks.
    profile_uuid: str = field(repr=False)
    boot_id: str = field(repr=False)
    salt: str = field(repr=False)
    value_hash: str = field(repr=False)
    original_policy: Optional[str]
    #: Wall clock at creation, for display only.
    created_at: float
    #: CLOCK_BOOTTIME at creation; ages are measured on this, and it is only
    #: comparable within the same ``boot_id``.
    created_boottime: float
    #: NM acknowledged the pin's Update2 (PIN_OK). Until then a queued Update2
    #: may still land, so recovery must not drop the entry too early.
    confirmed: bool = False
    #: After the confirmed pin, NM showed the profile as Unsaved, so a later
    #: "not Unsaved" means another tool saved it to disk.
    unsaved_flag_verified: bool = False


@dataclass(frozen=True)
class Journal:
    entries: tuple[JournalEntry, ...] = ()

    def with_entry(self, entry: JournalEntry) -> "Journal":
        """New journal with ``entry`` added. Raises
        :py:class:`ProfileAlreadyJournaled` if the profile already has one:
        replacing it would lose the record of a pin that may still land."""
        if self.has_profile(entry.profile_uuid):
            raise ProfileAlreadyJournaled("profile already has a journal entry")
        return Journal(entries=self.entries + (entry,))

    def has_profile(self, profile_uuid: str) -> bool:
        return any(e.profile_uuid == profile_uuid for e in self.entries)

    @property
    def is_full(self) -> bool:
        return len(self.entries) >= MAX_ENTRIES

    def confirm(self, profile_uuid: str, *, unsaved_flag_verified: bool) -> "Journal":
        """New journal with that profile's entry marked confirmed."""
        return Journal(entries=tuple(
            dataclasses.replace(e, confirmed=True, unsaved_flag_verified=unsaved_flag_verified)
            if e.profile_uuid == profile_uuid else e
            for e in self.entries
        ))

    def without(self, profile_uuid: str) -> "Journal":
        return Journal(entries=tuple(e for e in self.entries if e.profile_uuid != profile_uuid))


def _hash(salt_hex: str, mac: str) -> str:
    return hashlib.sha256(bytes.fromhex(salt_hex) + mac.encode("ascii")).hexdigest()


def _valid_uuid(value: object) -> bool:
    return isinstance(value, str) and _UUID_RE.fullmatch(value) is not None


def _valid_boottime(value: object) -> bool:
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(value) and value >= 0
    )


def _valid_policy(value: object) -> bool:
    return value is None or value in RESTORABLE_POLICIES


def new_entry(
    profile_uuid: str,
    boot_id: str,
    mac: str,
    original_policy: Optional[str],
    *,
    clock: PinClock,
) -> JournalEntry:
    """Build an entry. Raises ValueError for anything that is not well formed."""
    normal = normalise_mac(mac)
    if normal is None:
        raise ValueError("pin value is not a MAC address")
    if not _valid_uuid(profile_uuid) or not _valid_uuid(boot_id):
        raise ValueError("profile uuid or boot id is malformed")
    if not _valid_policy(original_policy):
        raise ValueError("original policy is not restorable")
    salt = secrets.token_hex(16)
    return JournalEntry(
        profile_uuid=profile_uuid,
        boot_id=boot_id,
        salt=salt,
        value_hash=_hash(salt, normal),
        original_policy=original_policy,
        created_at=float(clock.wall()),
        created_boottime=float(clock.boottime()),
    )


def value_matches(entry: JournalEntry, value: object) -> bool:
    """True iff ``value`` is the MAC this entry pinned (constant-time compare)."""
    normal = normalise_mac(value)
    if normal is None:
        return False
    return hmac.compare_digest(_hash(entry.salt, normal), entry.value_hash)


def _parse_entry(raw: object) -> Optional[JournalEntry]:
    if not isinstance(raw, dict):
        return None
    created = raw.get("created_at")
    checks = (
        _valid_uuid(raw.get("profile_uuid")),
        _valid_uuid(raw.get("boot_id")),
        isinstance(raw.get("salt"), str) and _SALT_RE.fullmatch(raw["salt"]) is not None,
        isinstance(raw.get("value_hash"), str) and _HASH_RE.fullmatch(raw["value_hash"]) is not None,
        _valid_policy(raw.get("original_policy")),
        isinstance(created, (int, float)) and not isinstance(created, bool),
        isinstance(raw.get("confirmed", False), bool),
        isinstance(raw.get("unsaved_flag_verified", False), bool),
        _valid_boottime(raw.get("created_boottime")),
    )
    if not all(checks):
        return None
    return JournalEntry(
        profile_uuid=raw["profile_uuid"],
        boot_id=raw["boot_id"],
        salt=raw["salt"],
        value_hash=raw["value_hash"],
        original_policy=raw.get("original_policy"),
        created_at=float(created),
        created_boottime=float(raw["created_boottime"]),
        confirmed=raw.get("confirmed", False),
        unsaved_flag_verified=raw.get("unsaved_flag_verified", False),
    )


class ProfileAlreadyJournaled(ValueError):
    """The profile already has an unresolved entry; it must not be pinned
    again until that entry is resolved (reverted, dropped or reset)."""


class JournalUnreadable(Exception):
    """The journal exists but could not be read or validated in full."""


class JournalFull(Exception):
    """Saving would exceed :py:data:`MAX_ENTRIES`; the caller must not pin."""


def _parse(raw: object) -> tuple[Journal, Optional[str]]:
    """The valid entries, plus a description of any problem (None if clean)."""
    if not isinstance(raw, dict) or raw.get("version") != SCHEMA_VERSION:
        return Journal(), "unknown schema"
    items = raw.get("entries")
    if not isinstance(items, list):
        return Journal(), "entries missing"
    problem = None
    if len(items) > MAX_ENTRIES:
        # Never read an over-cap file as empty: keep the first entries (bounded
        # work) and report the problem so nobody overwrites the file.
        items, problem = items[:MAX_ENTRIES], "too many entries"
    journal = Journal()
    for item in items:
        entry = _parse_entry(item)
        if entry is None:
            problem = "malformed entry dropped"
            continue
        if journal.has_profile(entry.profile_uuid):
            problem = "duplicate profile entry dropped"
            continue
        journal = journal.with_entry(entry)
    return journal, problem


def read_journal(path: Path) -> tuple[Journal, Optional[str]]:
    """The valid entries and a problem description (None if the file is
    missing or clean). Never raises. Persist an update only when the problem
    is None, or entries the reader could not see would be lost."""
    return _load(path)


def _load(path: Path) -> tuple[Journal, Optional[str]]:
    try:
        data = read_private_file(path, _MAX_BYTES, root=_xdg_root(path))
    except OSError as exc:
        return Journal(), f"unreadable ({type(exc).__name__})"
    if data is None:
        return Journal(), None
    if len(data) > _MAX_BYTES:
        return Journal(), "too large"
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return Journal(), "not valid JSON"
    return _parse(raw)


def load_journal(path: Path) -> Journal:
    """Read and validate for recovery. Never raises: whatever is valid is
    returned (possibly nothing) and any problem is logged."""
    journal, problem = _load(path)
    if problem is not None:
        logger.warning("MAC pin journal: %s; using %d valid entries", problem, len(journal.entries))
    return journal


def load_journal_for_update(path: Path) -> Journal:
    """Read before adding an entry. Raises :py:class:`JournalUnreadable`
    instead of returning a partial journal, so an unreadable file (which may
    hold the only record of an earlier leaked pin) is never overwritten. The
    caller then reports ``JOURNAL_FAILED`` and does not pin."""
    journal, problem = _load(path)
    if problem is not None:
        raise JournalUnreadable(problem)
    return journal


def save_journal(journal: Journal, path: Path) -> None:
    """Atomic 0600 write. Raises OSError on failure, or :py:class:`JournalFull`
    above :py:data:`MAX_ENTRIES` (the file is then left as it was). Callers
    must not pin after either."""
    if len(journal.entries) > MAX_ENTRIES:
        raise JournalFull(f"journal holds more than {MAX_ENTRIES} entries")
    payload = {
        "version": SCHEMA_VERSION,
        "entries": [
            {
                "profile_uuid": e.profile_uuid,
                "boot_id": e.boot_id,
                "salt": e.salt,
                "value_hash": e.value_hash,
                "original_policy": e.original_policy,
                "created_at": e.created_at,
                "created_boottime": e.created_boottime,
                "confirmed": e.confirmed,
                "unsaved_flag_verified": e.unsaved_flag_verified,
            }
            for e in journal.entries
        ],
    }
    write_private_atomic(path, json.dumps(payload, sort_keys=True).encode("utf-8"), root=_xdg_root(path))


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
        check_private_dirs(path, root=_xdg_root(path))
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
    if _load(path)[1] is not None:
        return JournalWriteResult(JournalWrite.UNREADABLE, path)
    return None


def record_pin(path: Path, entry: JournalEntry) -> JournalWriteResult:
    """The pin path's journal write. Never overwrites an unreadable journal,
    never replaces an entry for the same profile, never exceeds the cap."""
    blocked = _directory_problem(path)
    if blocked is not None:
        return blocked
    journal, problem = _load(path)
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
    journal. Raises FileExistsError rather than replace an earlier reset."""
    if not _STAMP_RE.fullmatch(stamp):
        raise ValueError("reset stamp must be a plain token")
    target = path.with_name(f"{path.name}.bad-{stamp}")
    try:
        os.link(path, target, follow_symlinks=False)
    except FileNotFoundError:
        return None
    os.unlink(path)
    return target


def _xdg_root(path: Path) -> Path:
    """Layout ``<XDG base>/gatepath/<file>``: the XDG base is the checked root."""
    return path.parent.parent


def read_boot_id(path: Path = BOOT_ID_PATH) -> Optional[str]:
    """The kernel's per-boot UUID, or None if unreadable or malformed."""
    try:
        value = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("boot_id unreadable (%s)", type(exc).__name__)
        return None
    return value if _valid_uuid(value) else None


def journal_path(environ: Mapping[str, str]) -> Path:
    """XDG state location; a relative ``XDG_STATE_HOME`` is ignored."""
    base = environ.get("XDG_STATE_HOME", "")
    if not base or not Path(base).is_absolute():
        base = str(Path(environ.get("HOME", "~")).expanduser() / ".local" / "state")
    return Path(base) / "gatepath" / "mac-pins.json"
