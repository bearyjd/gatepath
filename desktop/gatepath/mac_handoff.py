"""Detect a MAC change across the captive-portal netns handoff (read-only).

The privileged helper moves the Wi-Fi PHY into a netns and, on teardown, the
kernel gives it back to NetworkManager, which re-associates under its own
profile. If that profile says ``cloned-mac-address=random`` NetworkManager picks
a NEW address on that reconnect, and the portal (which authorised the old one)
forgets the sign-in. This module only OBSERVES that: it reads the device
``HwAddress`` and the profile policy from NetworkManager before setup and again
after teardown. It never writes NetworkManager state.

Forward note: the opt-in Stage 2 pin (``nm_profile_pin``) WOULD make the app
write in-memory NetworkManager state with the user's own polkit rights. It is
not reachable from the app today (``tests/test_mac_pin_unreachable.py``), so
the statement above stays true. The helper's authority bound is unchanged.

The raw address is never logged or surfaced: only derived booleans reach the
debug log, and the UI warning names no address.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol

logger = logging.getLogger(__name__)

POLICY_RANDOM = "random"

#: Shown when the profile randomises per connection and the MAC changed.
MAC_CHANGED_WARNING = (
    "This network's profile uses a random MAC address per connection, so your "
    "address changed after sign-in and the portal may not recognise you. "
    "Set the profile's cloned MAC address to \"stable\" to keep sign-in."
)


class DeviceMacSource(Protocol):
    """Read-only view of NetworkManager's idea of one Wi-Fi device."""

    def hw_address(self, interface: str) -> Optional[str]:
        ...

    def cloned_mac_policy(self, interface: str) -> Optional[str]:
        ...

    def is_activated(self, interface: str) -> bool:
        ...


@dataclass(frozen=True)
class MacSnapshot:
    """A validated address (or None) plus the profile's MAC policy."""

    # repr=False: the raw address must never reach a log or traceback.
    address: Optional[str] = field(repr=False)
    policy: Optional[str]


@dataclass(frozen=True)
class HandoffOutcome:
    """Result of comparing the before/after snapshots. ``changed`` is None when
    either side could not be read."""

    changed: Optional[bool]
    policy: Optional[str]

    @property
    def should_warn(self) -> bool:
        return self.changed is True and self.policy == POLICY_RANDOM


_MAC_RE = re.compile(r"[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}")


def normalise_mac(value: object) -> Optional[str]:
    """Return the lower-case colon-hex form, or None for anything else."""
    if isinstance(value, str) and _MAC_RE.fullmatch(value):
        return value.lower()
    return None


def is_current_session(captured: int, current: int) -> bool:
    """True iff a background result still belongs to the live session.

    The handoff check can run for ~20 s after a session ends; if a new session
    has opened since, its result must be dropped, not shown in the new one.
    """
    return captured == current


def take_snapshot(source: DeviceMacSource, interface: str) -> MacSnapshot:
    """Read address + policy. Never raises: an unreadable side is just None."""
    try:
        address = normalise_mac(source.hw_address(interface))
    except Exception as exc:  # noqa: BLE001 - NM/dasbus can fail many ways
        logger.debug("MAC snapshot: address unreadable (%s)", type(exc).__name__)
        address = None
    try:
        policy = source.cloned_mac_policy(interface)
    except Exception as exc:  # noqa: BLE001
        logger.debug("MAC snapshot: policy unreadable (%s)", type(exc).__name__)
        policy = None
    return MacSnapshot(address=address, policy=policy)


def take_snapshot_if_activated(
    source: DeviceMacSource, interface: str
) -> Optional[MacSnapshot]:
    """Like :py:func:`take_snapshot`, but None unless NM reports the device
    activated. While NM is mid re-activation (e.g. right after a previous
    handoff) the address can be the permanent one, so a snapshot then would
    make the next session's comparison unreliable; skipping it just skips the
    check. Never raises."""
    try:
        if not source.is_activated(interface):
            logger.info("MAC snapshot skipped: device not activated; handoff check disabled for this session")
            return None
    except Exception:  # noqa: BLE001
        logger.info("MAC snapshot skipped: device state unreadable; handoff check disabled for this session")
        return None
    return take_snapshot(source, interface)


def evaluate_handoff(before: MacSnapshot, after: MacSnapshot) -> HandoffOutcome:
    """Compare the snapshots. The policy is the one read BEFORE setup."""
    if before.address is None or after.address is None:
        changed: Optional[bool] = None
    else:
        changed = before.address != after.address
    logger.debug(
        "MAC handoff: changed=%s policy=%s", changed, before.policy or "unknown"
    )
    return HandoffOutcome(changed=changed, policy=before.policy)


def await_handoff_outcome(
    source: DeviceMacSource,
    interface: str,
    before: MacSnapshot,
    *,
    timeout_seconds: float = 20.0,
    interval_seconds: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> HandoffOutcome:
    """Wait for NetworkManager to re-activate the device, then compare.

    The address is only read once the device is activated again: while it is
    down NM can show the permanent address, which would look like a change
    under a ``random`` policy and raise a false warning. If it never comes
    back inside the timeout the outcome is "unknown" and nothing is shown.
    Pure of side effects on NetworkManager.
    """
    if before.address is None:
        logger.debug("MAC handoff: no address before setup; skipping check")
        return HandoffOutcome(changed=None, policy=before.policy)
    deadline = monotonic() + timeout_seconds
    while True:
        try:
            activated = source.is_activated(interface)
        except Exception as exc:  # noqa: BLE001
            logger.debug("MAC handoff: state unreadable (%s)", type(exc).__name__)
            activated = False
        if activated:
            return evaluate_handoff(before, take_snapshot(source, interface))
        if monotonic() >= deadline:
            logger.debug("MAC handoff: device not re-activated in time; unknown")
            return HandoffOutcome(changed=None, policy=before.policy)
        sleep(interval_seconds)


# ── Production source: NetworkManager over dasbus (read-only) ─────────────

_NM = "org.freedesktop.NetworkManager"
_NM_DEVICE_STATE_ACTIVATED = 100


def _unpack(value: object) -> object:
    """dasbus normally unpacks variants; tolerate a raw GLib.Variant too."""
    unpack = getattr(value, "unpack", None)
    return unpack() if callable(unpack) else value


class NMDeviceMacSource:
    """Reads ``HwAddress``, device state and the profile's
    ``802-11-wireless.assigned-mac-address`` keyword from NetworkManager.

    Uses the same system-bus access the app already needs for
    :py:class:`gatepath.portal_monitor.NMCaptiveInterfaceLookup`; every call
    is a property read or ``GetSettings`` (no writes). dasbus is imported
    lazily so the module stays importable without it. ``bus`` is injectable
    for tests.
    """

    def __init__(self, bus: object = None) -> None:
        self._bus = bus

    def _get_bus(self) -> object:
        if self._bus is None:
            from dasbus.connection import SystemMessageBus  # noqa: PLC0415

            self._bus = SystemMessageBus()
        return self._bus

    def _proxy(self, path: str, interface: str) -> object:
        return self._get_bus().get_proxy(  # type: ignore[attr-defined]
            service_name=_NM, object_path=path, interface_name=interface
        )

    def _device_path(self, interface: str) -> str:
        manager = self._proxy("/org/freedesktop/NetworkManager", _NM)
        return str(manager.GetDeviceByIpIface(interface))  # type: ignore[attr-defined]

    def hw_address(self, interface: str) -> Optional[str]:
        path = self._device_path(interface)
        try:
            # Generic Device.HwAddress (NM >= 1.24); Device.Wireless.HwAddress
            # is the older, deprecated spelling.
            value = self._proxy(path, f"{_NM}.Device").HwAddress  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - property absent on older NM
            value = self._proxy(path, f"{_NM}.Device.Wireless").HwAddress  # type: ignore[attr-defined]
        return value if isinstance(value, str) else None

    def is_activated(self, interface: str) -> bool:
        device = self._proxy(self._device_path(interface), f"{_NM}.Device")
        return device.State == _NM_DEVICE_STATE_ACTIVATED  # type: ignore[attr-defined]

    def cloned_mac_policy(self, interface: str) -> Optional[str]:
        device = self._proxy(self._device_path(interface), f"{_NM}.Device")
        active_path = str(device.ActiveConnection)  # type: ignore[attr-defined]
        if active_path in ("", "/"):
            return None
        active = self._proxy(active_path, f"{_NM}.Connection.Active")
        settings_path = str(active.Connection)  # type: ignore[attr-defined]
        profile = self._proxy(settings_path, f"{_NM}.Settings.Connection")
        settings = _unpack(profile.GetSettings())  # type: ignore[attr-defined]
        wireless = (settings or {}).get("802-11-wireless", {})  # type: ignore[union-attr]
        # NOT `cloned-mac-address`: on D-Bus that is the deprecated BYTE-ARRAY
        # form and only ever holds an explicit address. The keywords live in
        # the string property `assigned-mac-address`.
        return _policy_word(_unpack(wireless.get("assigned-mac-address")))


_POLICY_KEYWORDS = frozenset(
    {"preserve", "permanent", "random", "stable", "stable-ssid"}
)


def _policy_word(value: object) -> Optional[str]:
    """A known keyword, ``"explicit"`` for a literal MAC, else None.

    A literal address is collapsed to the word so a MAC can never be returned,
    stored in a snapshot, or logged.
    """
    if not isinstance(value, str):
        return None
    if value in _POLICY_KEYWORDS:
        return value
    if normalise_mac(value.replace("-", ":")) is not None:
        return "explicit"
    return None
