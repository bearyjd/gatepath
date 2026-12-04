"""Decision table for gatepath.mac_pin_policy (pure, no NetworkManager)."""

from __future__ import annotations

import dataclasses

import pytest

from gatepath.mac_pin_policy import (
    PinReason,
    PinSnapshot,
    ProfileFacts,
    decide_pin,
    is_locally_administered_unicast,
    profile_facts,
)

# Documentation-style locally administered unicast address (0x02 bit set,
# 0x01 bit clear). Not a real device.
LA = "02:00:5e:10:00:01"
UNIVERSAL = "00:00:5e:00:53:01"
LA_MULTICAST = "03:00:5e:10:00:01"


def _ok(**overrides: object) -> PinSnapshot:
    base = PinSnapshot(
        setting_enabled=True,
        allow_unset_policy=False,
        helper_available=True,
        device_activated=True,
        address=LA,
        facts=ProfileFacts(policy="random", stable_id=None, secured=False, bound_to_device=False),
        wifi_device_count=1,
        profile_journaled=False,
    )
    return dataclasses.replace(base, **overrides)


def _facts(**overrides: object) -> ProfileFacts:
    return dataclasses.replace(_ok().facts, **overrides)


# One case per refusal reason; the coverage test below keeps this exhaustive.
_REFUSAL_CASES = {
    PinReason.SETTING_OFF: _ok(setting_enabled=False),
    PinReason.HELPER_UNAVAILABLE: _ok(helper_available=False),
    PinReason.DEVICE_NOT_ACTIVATED: _ok(device_activated=False),
    PinReason.SECURED_PROFILE: _ok(facts=_facts(secured=True)),
    PinReason.LEGACY_CLONED_MAC_SET: _ok(facts=_facts(legacy_cloned_mac=True)),
    PinReason.POLICY_NOT_RANDOMISING: _ok(facts=_facts(policy="preserve")),
    PinReason.POLICY_UNSET_NOT_OPTED_IN: _ok(facts=_facts(policy=None)),
    PinReason.ADDRESS_UNREADABLE: _ok(address=None),
    PinReason.ADDRESS_NOT_LOCAL_UNICAST: _ok(address=UNIVERSAL),
    PinReason.UNBOUND_WITH_MULTIPLE_WIFI_DEVICES: _ok(wifi_device_count=2),
    PinReason.PROFILE_ALREADY_JOURNALED: _ok(profile_journaled=True),
}


def test_every_refusal_reason_has_a_case() -> None:
    refusals = {r for r in PinReason if r is not PinReason.ALLOWED}
    assert refusals == set(_REFUSAL_CASES)


@pytest.mark.parametrize("reason", sorted(_REFUSAL_CASES, key=lambda r: r.value))
def test_each_refusal(reason: PinReason) -> None:
    decision = decide_pin(_REFUSAL_CASES[reason])
    assert decision.allowed is False
    assert decision.reason is reason


def test_allowed_for_random_policy() -> None:
    decision = decide_pin(_ok())
    assert decision.allowed is True
    assert decision.reason is PinReason.ALLOWED


def test_allowed_for_stable_with_random_stable_id() -> None:
    snap = _ok(facts=_facts(policy="stable", stable_id="${CONNECTION}/${RANDOM}"))
    assert decide_pin(snap).allowed is True


@pytest.mark.parametrize("stable_id", [None, "", "${CONNECTION}", "${BOOT}", "RANDOM"])
def test_stable_without_random_stable_id_refused(stable_id: object) -> None:
    snap = _ok(facts=_facts(policy="stable", stable_id=stable_id))
    assert decide_pin(snap).reason is PinReason.POLICY_NOT_RANDOMISING


@pytest.mark.parametrize(
    "policy", ["preserve", "permanent", "stable-ssid", "explicit", LA, "RANDOM", ""]
)
def test_other_policies_refused(policy: str) -> None:
    assert decide_pin(_ok(facts=_facts(policy=policy))).reason is PinReason.POLICY_NOT_RANDOMISING


def test_unset_policy_allowed_only_with_explicit_opt_in() -> None:
    snap = _ok(facts=_facts(policy=None), allow_unset_policy=True)
    assert decide_pin(snap).allowed is True


def test_unset_opt_in_does_not_relax_other_policies() -> None:
    snap = _ok(facts=_facts(policy="preserve"), allow_unset_policy=True)
    assert decide_pin(snap).reason is PinReason.POLICY_NOT_RANDOMISING


def test_multicast_address_refused() -> None:
    assert decide_pin(_ok(address=LA_MULTICAST)).reason is PinReason.ADDRESS_NOT_LOCAL_UNICAST


def test_bound_profile_allowed_with_multiple_wifi_devices() -> None:
    snap = _ok(facts=_facts(bound_to_device=True), wifi_device_count=3)
    assert decide_pin(snap).allowed is True


def test_secured_refused_even_when_everything_else_allows() -> None:
    snap = _ok(facts=_facts(secured=True, bound_to_device=True))
    assert decide_pin(snap).reason is PinReason.SECURED_PROFILE


def test_snapshot_repr_hides_address() -> None:
    assert LA not in repr(_ok())


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (LA, True),
        ("02:00:5E:10:00:01", True),
        ("06:11:22:33:44:55", True),
        (UNIVERSAL, False),
        (LA_MULTICAST, False),
        ("ff:ff:ff:ff:ff:ff", False),
        ("not-a-mac", False),
        ("", False),
        (None, False),
    ],
)
def test_locally_administered_unicast(value: object, expected: bool) -> None:
    assert is_locally_administered_unicast(value) is expected


# ── profile_facts: extraction from an (unpacked) GetSettings dict ─────────


def test_facts_open_random_unbound() -> None:
    facts = profile_facts({
        "connection": {"id": "Cafe", "uuid": "u"},
        "802-11-wireless": {"ssid": b"Cafe", "assigned-mac-address": "random"},
    })
    assert facts == ProfileFacts(policy="random", stable_id=None, secured=False, bound_to_device=False)


@pytest.mark.parametrize("section", ["802-11-wireless-security", "802-1x"])
def test_facts_secured(section: str) -> None:
    facts = profile_facts({"connection": {}, "802-11-wireless": {}, section: {}})
    assert facts.secured is True


@pytest.mark.parametrize(
    "settings",
    [
        {"connection": {"interface-name": "wlan0"}},
        {"802-11-wireless": {"mac-address": b"\x02\x00\x5e\x10\x00\x01"}},
        {"802-11-wireless": {"mac-address": [2, 0, 94, 16, 0, 1]}},
    ],
)
def test_facts_bound(settings: dict) -> None:
    assert profile_facts(settings).bound_to_device is True


@pytest.mark.parametrize(
    "settings",
    [
        {"connection": {"interface-name": ""}},
        {"802-11-wireless": {"mac-address": b""}},
        {"802-11-wireless": {"mac-address": []}},
        {"802-11-wireless": {"mac-address": "02:00:5e:10:00:01"}},
        {},
    ],
)
def test_facts_not_bound(settings: dict) -> None:
    assert profile_facts(settings).bound_to_device is False


def test_facts_stable_id_and_non_string_policy() -> None:
    facts = profile_facts({
        "connection": {"stable-id": "${RANDOM}"},
        "802-11-wireless": {"assigned-mac-address": [1, 2]},
    })
    assert facts.stable_id == "${RANDOM}"
    assert facts.policy is None


def test_facts_tolerates_garbage() -> None:
    assert profile_facts({"connection": "nope", "802-11-wireless": 7}) == ProfileFacts(
        policy=None, stable_id=None, secured=False, bound_to_device=False
    )


@pytest.mark.parametrize("value", [b"\x02\x00\x5e\x10\x00\x01", [2, 0, 94, 16, 0, 1]])
def test_facts_legacy_cloned_mac_set(value: object) -> None:
    facts = profile_facts({"802-11-wireless": {"cloned-mac-address": value}})
    assert facts.legacy_cloned_mac is True


@pytest.mark.parametrize("value", [b"", [], None, "random"])
def test_facts_legacy_cloned_mac_absent(value: object) -> None:
    wireless = {} if value is None else {"cloned-mac-address": value}
    assert profile_facts({"802-11-wireless": wireless}).legacy_cloned_mac is False


def test_legacy_cloned_mac_refused_before_policy() -> None:
    snap = _ok(facts=_facts(legacy_cloned_mac=True, policy="random"))
    assert decide_pin(snap).reason is PinReason.LEGACY_CLONED_MAC_SET


def test_a_profile_with_a_journal_entry_is_never_pinned_again() -> None:
    decision = decide_pin(_ok(profile_journaled=True))
    assert not decision.allowed
    assert decision.reason is PinReason.PROFILE_ALREADY_JOURNALED


def test_profile_journaled_has_no_default() -> None:
    fields = {f.name: f for f in dataclasses.fields(PinSnapshot)}
    assert fields["profile_journaled"].default is dataclasses.MISSING
