"""Stage 2 (NOT WIRED): result types of :py:class:`gatepath.nm_profile_pin.NMProfilePinner`.

Plain enums and frozen dataclasses with no NM access, so the session state
machine and recovery can depend on them alone.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Optional


class ReadOutcome(enum.Enum):
    OK = "ok"
    NM_ERROR = "nm_error"
    NOT_ACTIVATED = "not_activated"
    ADDRESS_UNREADABLE = "address_unreadable"
    PROFILE_UNREADABLE = "profile_unreadable"
    NOT_WIFI = "not_wifi"
    PROFILE_GONE = "profile_gone"


class PinOutcome(enum.Enum):
    PINNED = "pinned"
    #: Definitely not applied: NM failed before Update2 was sent.
    NOT_APPLIED = "not_applied"
    #: Definitely not applied: the profile no longer qualifies.
    PROFILE_CHANGED = "profile_changed"
    #: Update2 was sent and raised (error reply, timeout, lost reply): NM may
    #: or may not have applied it. Keep the journal entry and compare-and-revert.
    AMBIGUOUS = "ambiguous"
    NOT_WIFI = "not_wifi"


class RevertOutcome(enum.Enum):
    REVERTED = "reverted"
    VALUE_CHANGED = "value_changed"
    NM_ERROR = "nm_error"
    NOT_WIFI = "not_wifi"
    #: Our pin is in the profile but the profile is no longer Unsaved: another
    #: tool saved it to disk. Gatepath never edits disk; it only reports this.
    PIN_PERSISTED = "pin_persisted"
    #: Not Unsaved, but the flag was never seen set after our own in-memory
    #: pin, so it cannot tell "saved to disk" apart. No write; keep the entry.
    UNSAVED_FLAG_UNRELIABLE = "unsaved_flag_unreliable"


@dataclass(frozen=True)
class PinResult:
    outcome: PinOutcome
    #: After a PINNED Update2, NM showed the profile as Unsaved. Only then is
    #: a later "not Unsaved" evidence that another tool saved it to disk.
    unsaved_flag_seen: bool = False


class Observed(enum.Enum):
    """What a revert found in the profile before deciding."""

    PIN = "pin"  # our pinned value: reverted (or the revert's Update2 failed)
    ORIGINAL = "original"  # the pre-pin value: the pin may never have landed,
    # or its Update2 may still be pending in NM (polkit is asynchronous)
    OTHER = "other"  # a third party changed it
    UNKNOWN = "unknown"  # could not read


@dataclass(frozen=True)
class RevertResult:
    outcome: RevertOutcome
    observed: Observed = Observed.UNKNOWN


@dataclass(frozen=True)
class ProfileState:
    outcome: ReadOutcome
    settings_path: str = ""
    current_value: Optional[str] = field(default=None, repr=False)
    unsaved: bool = False
