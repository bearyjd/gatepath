"""Should Gatepath pin the current MAC onto the profile? (pure decision logic)

Stage 2 of the desktop MAC-privacy plan: for a profile whose MAC policy is
per-connection random, the app can pin the address NetworkManager chose onto
the profile IN MEMORY so the reconnect after the netns handoff reuses it and
the portal still recognises the device. This module only DECIDES; it never
talks to NetworkManager. Every refusal has its own :py:class:`PinReason`.

Refusals, in the order they are checked:

* the opt-in setting is off (the default);
* the privileged netns helper is unavailable (Flatpak without the helper has
  no handoff, so a pin would only cost privacy);
* the device is not ACTIVATED (the address could be the permanent one);
* the profile is secured (``802-11-wireless-security`` or ``802-1x``);
* the profile carries the deprecated byte-array ``cloned-mac-address``: the
  pin strips it from the settings it sends and the revert never restores it,
  so pinning would silently lose it;
* the policy is not per-connection random: only ``random``, or ``stable``
  with a ``connection.stable-id`` containing ``${RANDOM}``; an unset policy
  only with the separate ``allow_unset_policy`` opt-in;
* the address is unreadable or is not a locally administered unicast one
  (pinning a burned-in address would gain nothing and leak it into a profile);
* the profile is not bound to one device (``connection.interface-name`` or
  ``802-11-wireless.mac-address``) while more than one Wi-Fi device exists:
  another card activating the same profile would then clone the same MAC.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Mapping, Optional

from gatepath.mac_handoff import normalise_mac

_SECURED_SECTIONS = ("802-11-wireless-security", "802-1x")
_RANDOM_TOKEN = "${RANDOM}"


class PinReason(enum.Enum):
    ALLOWED = "allowed"
    SETTING_OFF = "setting_off"
    HELPER_UNAVAILABLE = "helper_unavailable"
    DEVICE_NOT_ACTIVATED = "device_not_activated"
    SECURED_PROFILE = "secured_profile"
    LEGACY_CLONED_MAC_SET = "legacy_cloned_mac_set"
    POLICY_NOT_RANDOMISING = "policy_not_randomising"
    POLICY_UNSET_NOT_OPTED_IN = "policy_unset_not_opted_in"
    ADDRESS_UNREADABLE = "address_unreadable"
    ADDRESS_NOT_LOCAL_UNICAST = "address_not_local_unicast"
    UNBOUND_WITH_MULTIPLE_WIFI_DEVICES = "unbound_with_multiple_wifi_devices"
    PROFILE_ALREADY_JOURNALED = "profile_already_journaled"


@dataclass(frozen=True)
class ProfileFacts:
    """What the decision needs from the profile's settings."""

    policy: Optional[str]
    stable_id: Optional[str]
    secured: bool
    bound_to_device: bool
    legacy_cloned_mac: bool = False


@dataclass(frozen=True)
class PinSnapshot:
    setting_enabled: bool
    allow_unset_policy: bool
    helper_available: bool
    device_activated: bool
    # repr=False: the raw address must never reach a log or traceback.
    address: Optional[str] = field(repr=False)
    facts: ProfileFacts
    wifi_device_count: int
    #: The journal already holds an entry for this profile: an earlier pin may
    #: still be queued in NM, so pinning again would lose its record. No
    #: default, so the wiring has to supply it.
    profile_journaled: bool


@dataclass(frozen=True)
class PinDecision:
    allowed: bool
    reason: PinReason


def is_locally_administered_unicast(value: object) -> bool:
    """True iff ``value`` is a colon-hex MAC with the 0x02 bit set and the
    0x01 (multicast) bit clear in the first octet."""
    mac = normalise_mac(value)
    if mac is None:
        return False
    first = int(mac[:2], 16)
    return bool(first & 0x02) and not first & 0x01


def _section(settings: Mapping[str, object], name: str) -> Mapping[str, object]:
    value = settings.get(name)
    return value if isinstance(value, Mapping) else {}


def _non_empty_str(value: object) -> bool:
    return isinstance(value, str) and value != ""


def _non_empty_bytes(value: object) -> bool:
    """``802-11-wireless.mac-address`` is ``ay``: bytes or a list of ints."""
    if isinstance(value, (bytes, bytearray)):
        return len(value) > 0
    if isinstance(value, (list, tuple)):
        return len(value) > 0 and all(isinstance(b, int) for b in value)
    return False


def profile_facts(settings: Mapping[str, object]) -> ProfileFacts:
    """Extract :py:class:`ProfileFacts` from an unpacked ``GetSettings`` dict.
    Wrong-typed values count as absent. Never raises."""
    connection = _section(settings, "connection")
    wireless = _section(settings, "802-11-wireless")
    policy = wireless.get("assigned-mac-address")
    stable_id = connection.get("stable-id")
    bound = _non_empty_str(connection.get("interface-name")) or _non_empty_bytes(
        wireless.get("mac-address")
    )
    return ProfileFacts(
        policy=policy if isinstance(policy, str) else None,
        stable_id=stable_id if isinstance(stable_id, str) else None,
        secured=any(name in settings for name in _SECURED_SECTIONS),
        bound_to_device=bound,
        legacy_cloned_mac=_non_empty_bytes(wireless.get("cloned-mac-address")),
    )


def _policy_refusal(facts: ProfileFacts, allow_unset: bool) -> Optional[PinReason]:
    if facts.policy is None:
        return None if allow_unset else PinReason.POLICY_UNSET_NOT_OPTED_IN
    if facts.policy == "random":
        return None
    if facts.policy == "stable" and _RANDOM_TOKEN in (facts.stable_id or ""):
        return None
    return PinReason.POLICY_NOT_RANDOMISING


def _refusal(snapshot: PinSnapshot) -> Optional[PinReason]:
    if not snapshot.setting_enabled:
        return PinReason.SETTING_OFF
    if snapshot.profile_journaled:
        return PinReason.PROFILE_ALREADY_JOURNALED
    if not snapshot.helper_available:
        return PinReason.HELPER_UNAVAILABLE
    if not snapshot.device_activated:
        return PinReason.DEVICE_NOT_ACTIVATED
    if snapshot.facts.secured:
        return PinReason.SECURED_PROFILE
    if snapshot.facts.legacy_cloned_mac:
        return PinReason.LEGACY_CLONED_MAC_SET
    policy = _policy_refusal(snapshot.facts, snapshot.allow_unset_policy)
    if policy is not None:
        return policy
    if snapshot.address is None:
        return PinReason.ADDRESS_UNREADABLE
    if not is_locally_administered_unicast(snapshot.address):
        return PinReason.ADDRESS_NOT_LOCAL_UNICAST
    if not snapshot.facts.bound_to_device and snapshot.wifi_device_count > 1:
        return PinReason.UNBOUND_WITH_MULTIPLE_WIFI_DEVICES
    return None


def decide_pin(snapshot: PinSnapshot) -> PinDecision:
    """Allow the pin only when every guard passes."""
    reason = _refusal(snapshot)
    if reason is None:
        return PinDecision(allowed=True, reason=PinReason.ALLOWED)
    return PinDecision(allowed=False, reason=reason)
