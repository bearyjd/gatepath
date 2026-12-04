"""In-memory NetworkManager MAC pin (Stage 2 writer). NOT WIRED to the app.

Writes exactly one thing: ``802-11-wireless.assigned-mac-address`` on one
profile, through ``Settings.Connection.Update2`` with flags
``IN_MEMORY | NO_REAPPLY`` (0x42) and nothing else:

* never ``TO_DISK`` (0x1): the on-disk profile must stay byte-identical;
* never ``IN_MEMORY_ONLY`` (0x8): it deletes the on-disk profile file
  immediately and leaves only the in-memory copy;
* never ``Update`` / ``Save``;
* ``NO_REAPPLY`` (0x40) is passed, but it only stops NM reapplying settings
  such as the firewall zone or metered flag to the active device. Whether NM
  reassociates or otherwise touches the link on an in-memory Update2 that
  changes the MAC setting is UNVERIFIED (``docs/BLOCKERS.md``).

Every revert re-reads the profile before its full-profile Update2; none is
built from an earlier snapshot. A revert's own Update2 can still be pending
when it times out, and land later over whatever happened in between; the
session treats that revert as inconclusive and retries.

Compare-and-revert is not atomic: NM has no version token, so an edit another
client makes to ANY field of the profile between our ``GetSettings`` and the
full-profile ``Update2`` is overwritten. NM offers no way to close that window.

The value is a D-Bus string (``s``); the deprecated byte-array
``cloned-mac-address`` (``ay``) is stripped from the dict before sending.
Update2 replaces the whole profile, so every other value is passed back
exactly as ``GetSettings`` returned it (opaque to this module; the transport
keeps the D-Bus types). The pin value comes only from ``Device.HwAddress``
read while the device state is ACTIVATED (100), never from a file.

Every NetworkManager error becomes a typed result. Only the exception type
and D-Bus error name are logged, never the message (it can carry the SSID,
property values or control characters). Use with :py:mod:`gatepath.mac_pin_journal`: the
journal entry must be written BEFORE :py:meth:`NMProfilePinner.pin`.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol

from gatepath.mac_handoff import normalise_mac
from gatepath.mac_pin_policy import ProfileFacts, is_locally_administered_unicast, profile_facts
from gatepath.nm_pin_results import (  # noqa: F401 - re-exported
    Observed,
    PinOutcome,
    PinResult,
    ProfileState,
    ReadOutcome,
    RevertOutcome,
    RevertResult,
)
from gatepath.nm_pin_errors import (  # noqa: F401 - re-exported
    ConnectionNotFound,
    NMCallError,
    NMRejected,
    log_nm_error,
)

logger = logging.getLogger(__name__)

_READ_SOURCE_TOKEN = object()

# TO_DISK and IN_MEMORY_ONLY are never sent: they are named only so the
# flag-guard tests can assert their absence.
UPDATE2_FLAG_TO_DISK = 0x1
UPDATE2_FLAG_IN_MEMORY = 0x2
UPDATE2_FLAG_IN_MEMORY_ONLY = 0x8
UPDATE2_FLAG_NO_REAPPLY = 0x40
PIN_UPDATE2_FLAGS = UPDATE2_FLAG_IN_MEMORY | UPDATE2_FLAG_NO_REAPPLY

SETTINGS_FLAG_UNSAVED = 0x1
#: Pause before re-reading Flags once, so a flag NM sets a moment late is seen.
FLAG_RECHECK_SECONDS = 0.5
_DEVICE_STATE_ACTIVATED = 100
_DEVICE_TYPE_WIFI = 2
_ACTIVE_CONNECTION_ACTIVATED = 2
_NM = "org.freedesktop.NetworkManager"
_WIRELESS = "802-11-wireless"
_ASSIGNED = "assigned-mac-address"
_CLONED = "cloned-mac-address"

Settings = dict  # {section: {key: opaque D-Bus value}}


class NMTransport(Protocol):
    """The NetworkManager calls the pinner needs. Production: Gio over the
    system bus (:py:mod:`gatepath.nm_gio_transport`); tests: a fake."""

    def device_path(self, interface: str) -> str: ...
    def device_paths(self) -> list[str]: ...
    def get_property(self, path: str, interface: str, name: str) -> object: ...
    def connection_path_by_uuid(self, uuid: str) -> str: ...
    def get_settings(self, path: str) -> Settings: ...
    def unpack(self, value: object) -> object: ...
    def pack_string(self, value: str) -> object: ...
    def update2(self, path: str, settings: Settings, flags: int) -> None: ...


@dataclass(frozen=True)
class PinSource:
    """Everything read before setup. ``original_policy`` is the in-memory
    backup used for the revert; ``address`` never reaches a repr.

    Only :py:meth:`NMProfilePinner.read_source` can build one (a module-private
    origin token), so the pin value always comes from ``Device.HwAddress``.
    ``dataclasses.replace`` copies the token; :py:meth:`NMProfilePinner.pin`
    still re-checks the address is locally administered unicast."""

    settings_path: str
    profile_uuid: str = field(repr=False)
    address: str = field(repr=False)
    original_policy: Optional[str] = field(repr=False)
    facts: ProfileFacts = field(repr=False)
    wifi_device_count: int = 0
    _origin: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._origin is not _READ_SOURCE_TOKEN:
            raise TypeError("PinSource is built only by NMProfilePinner.read_source")


@dataclass(frozen=True)
class ReadResult:
    outcome: ReadOutcome
    source: Optional[PinSource] = None


def _with_assigned(settings: Settings, value: Optional[object]) -> Settings:
    """New dict: ``assigned-mac-address`` set (or removed for None), the
    deprecated ``cloned-mac-address`` stripped, everything else untouched."""
    wireless = {
        k: v for k, v in settings.get(_WIRELESS, {}).items() if k not in (_ASSIGNED, _CLONED)
    }
    if value is not None:
        wireless[_ASSIGNED] = value
    return {**settings, _WIRELESS: wireless}


def _is_wifi_profile(plain: dict) -> bool:
    return (
        _WIRELESS in plain
        and plain.get("connection", {}).get("type") == _WIRELESS
    )


class NMProfilePinner:
    def __init__(self, transport: NMTransport, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self._t = transport
        self._sleep = sleep

    def _unpacked(self, settings: Settings) -> dict:
        return {
            section: {k: self._t.unpack(v) for k, v in values.items()}
            for section, values in settings.items()
            if isinstance(values, dict)
        }

    def _assigned(self, settings: Settings) -> Optional[str]:
        value = self._t.unpack(settings.get(_WIRELESS, {}).get(_ASSIGNED))
        return value if isinstance(value, str) else None

    def _activated(self, device: str) -> bool:
        return self._t.get_property(device, f"{_NM}.Device", "State") == _DEVICE_STATE_ACTIVATED

    def _wifi_count(self) -> int:
        return sum(
            1
            for path in self._t.device_paths()
            if self._t.get_property(path, f"{_NM}.Device", "DeviceType") == _DEVICE_TYPE_WIFI
        )

    def read_source(self, interface: str) -> ReadResult:
        """Read the pin value and profile while the device is ACTIVATED."""
        try:
            return self._read_source(interface)
        except Exception as exc:  # noqa: BLE001 - every NM/D-Bus failure is typed
            log_nm_error("read", exc)
            return ReadResult(ReadOutcome.NM_ERROR)

    def _active(self, device: str) -> str:
        return str(self._t.get_property(device, f"{_NM}.Device", "ActiveConnection"))

    def _stable_activation(self, device: str, active: str) -> bool:
        """Still ACTIVATED on the same active connection, which is itself
        ACTIVATED: the address read in between belongs to that profile."""
        return (
            self._activated(device)
            and self._active(device) == active
            and self._t.get_property(active, f"{_NM}.Connection.Active", "State")
            == _ACTIVE_CONNECTION_ACTIVATED
        )

    def _read_source(self, interface: str) -> ReadResult:
        device = self._t.device_path(interface)
        if self._t.get_property(device, f"{_NM}.Device", "DeviceType") != _DEVICE_TYPE_WIFI:
            return ReadResult(ReadOutcome.NOT_WIFI)
        if not self._activated(device):
            return ReadResult(ReadOutcome.NOT_ACTIVATED)
        active = self._active(device)
        address = normalise_mac(self._t.get_property(device, f"{_NM}.Device", "HwAddress"))
        # Re-check: an address read across a state change could be the
        # permanent one, or belong to a different profile.
        if not self._stable_activation(device, active):
            return ReadResult(ReadOutcome.NOT_ACTIVATED)
        if address is None:
            return ReadResult(ReadOutcome.ADDRESS_UNREADABLE)
        path = str(self._t.get_property(active, f"{_NM}.Connection.Active", "Connection"))
        plain = self._unpacked(self._t.get_settings(path))
        if not _is_wifi_profile(plain):
            return ReadResult(ReadOutcome.NOT_WIFI)
        uuid = plain.get("connection", {}).get("uuid")
        if not isinstance(uuid, str) or not uuid:
            return ReadResult(ReadOutcome.PROFILE_UNREADABLE)
        facts = profile_facts(plain)
        source = PinSource(
            path, uuid, address, facts.policy, facts, self._wifi_count(), _READ_SOURCE_TOKEN
        )
        return ReadResult(ReadOutcome.OK, source)

    def _pin_refusal(self, source: PinSource, current: Settings) -> Optional[PinOutcome]:
        """Re-validate on the settings about to be replaced, not on the read
        taken before setup: the profile may have been edited since."""
        plain = self._unpacked(current)
        if not _is_wifi_profile(plain):
            return PinOutcome.NOT_WIFI
        facts = profile_facts(plain)
        unchanged = (
            plain.get("connection", {}).get("uuid") == source.profile_uuid
            and not facts.secured
            and not facts.legacy_cloned_mac
            and self._assigned(current) == source.original_policy
            and is_locally_administered_unicast(source.address)
        )
        return None if unchanged else PinOutcome.PROFILE_CHANGED

    def pin(self, source: PinSource) -> PinResult:
        """Pin ``source.address`` in memory. Refuses if the profile's policy
        changed since :py:meth:`read_source` (someone else edited it)."""
        try:
            current = self._t.get_settings(source.settings_path)
        except Exception as exc:  # noqa: BLE001
            log_nm_error("pin (read)", exc)
            return PinResult(PinOutcome.NOT_APPLIED)
        refusal = self._pin_refusal(source, current)
        if refusal is not None:
            logger.warning("MAC pin: not pinning (%s)", refusal.value)
            return PinResult(refusal)
        pinned = _with_assigned(current, self._t.pack_string(source.address))
        unsaved_before = self._read_unsaved(source.settings_path)
        try:
            self._t.update2(source.settings_path, pinned, PIN_UPDATE2_FLAGS)
        except (NMRejected, ConnectionNotFound) as exc:
            log_nm_error("pin (Update2 rejected)", exc)
            return PinResult(PinOutcome.NOT_APPLIED)
        except Exception as exc:  # noqa: BLE001 - NM may have applied it anyway
            log_nm_error("pin (Update2, outcome unknown)", exc)
            return PinResult(PinOutcome.AMBIGUOUS)
        logger.info("MAC pin: pinned in memory")
        seen = self._flag_seen(source.settings_path, unsaved_before)
        return PinResult(PinOutcome.PINNED, unsaved_flag_seen=seen)

    def _read_unsaved(self, settings_path: str) -> Optional[bool]:
        """The Unsaved bit, or None if Flags could not be read."""
        try:
            return self._unsaved(settings_path)
        except Exception as exc:  # noqa: BLE001
            log_nm_error("read Flags", exc)
            return None

    def _flag_seen(self, settings_path: str, before: Optional[bool]) -> bool:
        """Our in-memory pin turned Unsaved from clear to set. Read again once
        after a short pause if it did not (a late flag, a transient error)."""
        if before is not False:
            logger.warning("MAC pin: profile was already Unsaved (or unreadable); flag unverified")
            return False
        after = self._read_unsaved(settings_path)
        if after is not True:
            self._sleep(FLAG_RECHECK_SECONDS)
            after = self._read_unsaved(settings_path)
        if after is not True:
            logger.warning("MAC pin: NM did not mark the in-memory pin Unsaved; disk saves undetectable")
        return after is True

    def revert(
        self,
        settings_path: str,
        matches: Callable[[Optional[str]], bool],
        original_policy: Optional[str],
        *,
        unsaved_flag_verified: bool = False,
    ) -> RevertResult:
        """Compare-and-revert: restore ``original_policy`` (None removes the
        key) only if the current value still ``matches`` the pin. In memory,
        no reapply, same flags as the pin. ``unsaved_flag_verified``: NM was
        seen to mark our pin Unsaved, so "not Unsaved" now means saved to
        disk (PIN_PERSISTED); without it the result is UNSAVED_FLAG_UNRELIABLE."""
        try:
            current = self._t.get_settings(settings_path)
            if _WIRELESS not in current:
                logger.warning("MAC pin: profile has no Wi-Fi section; not reverting")
                return RevertResult(RevertOutcome.NOT_WIFI)
            assigned = self._assigned(current)
            cloned = self._cloned_text(current)
            if not (matches(assigned) and (cloned is None or matches(cloned))):
                return self._not_ours(assigned, cloned, original_policy)
            if not self._unsaved(settings_path) and not self._unsaved_on_recheck(
                settings_path, unsaved_flag_verified
            ):
                return self._not_unsaved(unsaved_flag_verified)
            packed = None if original_policy is None else self._t.pack_string(original_policy)
            update = _with_assigned(current, packed)
        except Exception as exc:  # noqa: BLE001
            log_nm_error("revert (read)", exc)
            return RevertResult(RevertOutcome.NM_ERROR)
        try:
            self._t.update2(settings_path, update, PIN_UPDATE2_FLAGS)
        except Exception as exc:  # noqa: BLE001
            log_nm_error("revert (Update2)", exc)
            return RevertResult(RevertOutcome.NM_ERROR, Observed.PIN)
        logger.info("MAC pin: reverted in memory")
        return RevertResult(RevertOutcome.REVERTED, Observed.PIN)

    def _unsaved_on_recheck(self, settings_path: str, verified: bool) -> bool:
        """Before concluding UNSAVED_FLAG_UNRELIABLE, read Flags once more
        after a short pause. A verified flag needs no second look."""
        if verified:
            return False
        self._sleep(FLAG_RECHECK_SECONDS)
        return self._unsaved(settings_path)

    def _not_unsaved(self, verified: bool) -> RevertResult:
        if not verified:
            logger.warning("MAC pin: profile not marked Unsaved and the flag is unverified; not reverting")
            return RevertResult(RevertOutcome.UNSAVED_FLAG_UNRELIABLE, Observed.PIN)
        logger.warning(
            "MAC pin: the pinned address was saved to disk by another tool; "
            "Gatepath does not edit disk. Reset the profile's MAC policy by hand."
        )
        return RevertResult(RevertOutcome.PIN_PERSISTED, Observed.PIN)

    def _unsaved(self, settings_path: str) -> bool:
        """Raises ValueError for a Flags value that is not an integer, so a
        caller treats it as a failed read (retry), not as "saved"."""
        flags = self._t.get_property(settings_path, f"{_NM}.Settings.Connection", "Flags")
        if not isinstance(flags, int) or isinstance(flags, bool):
            raise ValueError("Flags is not an integer")
        return bool(flags & SETTINGS_FLAG_UNSAVED)

    def _cloned_text(self, settings: Settings) -> Optional[str]:
        """The legacy byte-array ``cloned-mac-address`` as colon hex, or None
        if absent. NM mirrors an explicit assigned MAC into it."""
        value = self._t.unpack(settings.get(_WIRELESS, {}).get(_CLONED))
        if isinstance(value, (bytes, bytearray, list, tuple)) and len(value) > 0:
            return ":".join(f"{b:02x}" for b in bytes(value))
        return None

    @staticmethod
    def _not_ours(
        assigned: Optional[str], cloned: Optional[str], original_policy: Optional[str]
    ) -> RevertResult:
        if assigned == original_policy and cloned is None:
            logger.info("MAC pin: profile shows the original value; pin not (yet) applied")
            return RevertResult(RevertOutcome.VALUE_CHANGED, Observed.ORIGINAL)
        logger.warning("MAC pin: value changed by someone else; leaving it alone")
        return RevertResult(RevertOutcome.VALUE_CHANGED, Observed.OTHER)

    def read_state(self, profile_uuid: str) -> ProfileState:
        """Current assigned value and the Unsaved flag, for startup recovery."""
        try:
            path = self._t.connection_path_by_uuid(profile_uuid)
        except ConnectionNotFound:
            logger.info("MAC pin: journaled profile no longer exists")
            return ProfileState(ReadOutcome.PROFILE_GONE)
        except Exception as exc:  # noqa: BLE001
            log_nm_error("read profile", exc)
            return ProfileState(ReadOutcome.NM_ERROR)
        try:
            value = self._assigned(self._t.get_settings(path))
            flags = self._t.get_property(path, f"{_NM}.Settings.Connection", "Flags")
        except Exception as exc:  # noqa: BLE001
            log_nm_error("read profile", exc)
            return ProfileState(ReadOutcome.NM_ERROR)
        unsaved = isinstance(flags, int) and bool(flags & SETTINGS_FLAG_UNSAVED)
        return ProfileState(ReadOutcome.OK, path, value, unsaved)
