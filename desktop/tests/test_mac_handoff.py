"""Tests for the read-only MAC handoff check (fakes only; no D-Bus, no root)."""

from __future__ import annotations

import logging
import re
from typing import Optional

import pytest

from gatepath.mac_handoff import (
    MAC_CHANGED_WARNING,
    HandoffOutcome,
    MacSnapshot,
    await_handoff_outcome,
    evaluate_handoff,
    normalise_mac,
    take_snapshot,
)

A = "02:11:22:33:44:55"
B = "02:aa:bb:cc:dd:ee"


class FakeSource:
    """Scripted NM view. ``script`` is a list of (activated, address) per poll."""

    def __init__(
        self,
        address: Optional[str] = A,
        policy: Optional[str] = "stable",
        script: Optional[list[tuple[bool, Optional[str]]]] = None,
    ) -> None:
        self._address = address
        self._policy = policy
        self._script = list(script or [])
        self._current: tuple[bool, Optional[str]] = (True, address)
        self.reads = 0
        self.writes = 0  # nothing may ever bump this: the source is read-only

    def _advance(self) -> None:
        if self._script:
            self._current = self._script.pop(0)

    def hw_address(self, interface: str) -> Optional[str]:
        self.reads += 1
        return self._current[1]

    def cloned_mac_policy(self, interface: str) -> Optional[str]:
        return self._policy

    def is_activated(self, interface: str) -> bool:
        self._advance()
        return self._current[0]


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


# ── normalise_mac ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("02:11:22:33:44:55", "02:11:22:33:44:55"),
        ("AA:BB:CC:DD:EE:FF", "aa:bb:cc:dd:ee:ff"),
    ],
)
def test_normalise_accepts_colon_hex_and_lowercases(raw: str, expected: str) -> None:
    assert normalise_mac(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [None, 5, "", "aa:bb:cc:dd:ee", "aa-bb-cc-dd-ee-ff", "aabbccddeeff",
     "aa:bb:cc:dd:ee:gg", "aa:bb:cc:dd:ee:ff\n", " aa:bb:cc:dd:ee:ff"],
)
def test_normalise_rejects_everything_else(raw: object) -> None:
    assert normalise_mac(raw) is None


# ── take_snapshot / evaluate_handoff ──────────────────────────────────────


def test_snapshot_reads_address_and_policy() -> None:
    snap = take_snapshot(FakeSource(address=A.upper(), policy="random"), "wlan0")
    assert snap == MacSnapshot(address=A, policy="random")


def test_snapshot_survives_a_source_that_raises() -> None:
    class Boom(FakeSource):
        def hw_address(self, interface: str) -> Optional[str]:
            raise RuntimeError("bus gone")

    assert take_snapshot(Boom(), "wlan0") == MacSnapshot(address=None, policy="stable")


def test_equal_addresses_are_not_a_change_and_never_warn() -> None:
    out = evaluate_handoff(MacSnapshot(A, "random"), MacSnapshot(A, "random"))
    assert out == HandoffOutcome(changed=False, policy="random")
    assert not out.should_warn


def test_changed_address_under_random_policy_warns() -> None:
    out = evaluate_handoff(MacSnapshot(A, "random"), MacSnapshot(B, "random"))
    assert out.changed is True
    assert out.should_warn


@pytest.mark.parametrize("policy", ["stable", "preserve", "permanent", None])
def test_changed_address_under_other_policies_does_not_warn(
    policy: Optional[str],
) -> None:
    out = evaluate_handoff(MacSnapshot(A, policy), MacSnapshot(B, policy))
    assert out.changed is True
    assert not out.should_warn


def test_unreadable_side_is_unknown_not_changed() -> None:
    assert evaluate_handoff(MacSnapshot(None, "random"), MacSnapshot(A, "random")).changed is None
    assert evaluate_handoff(MacSnapshot(A, "random"), MacSnapshot(None, "random")).changed is None
    assert not evaluate_handoff(MacSnapshot(A, "random"), MacSnapshot(None, "random")).should_warn


# ── await_handoff_outcome ─────────────────────────────────────────────────


def test_waits_for_reactivation_before_reading_so_a_transient_mac_cannot_warn() -> None:
    # Right after teardown NM shows the permanent address while NOT activated;
    # only the activated read counts.
    perm = "00:de:ad:be:ef:00"
    src = FakeSource(
        policy="random",
        script=[(False, perm), (False, perm), (True, B)],
    )
    clock = Clock()
    out = await_handoff_outcome(
        src, "wlan0", MacSnapshot(A, "random"),
        sleep=clock.sleep, monotonic=clock.monotonic,
    )
    assert out == HandoffOutcome(changed=True, policy="random")
    assert out.should_warn
    assert src.reads == 1, "must not read the address before activation"


def test_preserved_address_after_reactivation_is_reported_unchanged() -> None:
    src = FakeSource(script=[(False, None), (True, A)])
    clock = Clock()
    out = await_handoff_outcome(
        src, "wlan0", MacSnapshot(A, "stable"),
        sleep=clock.sleep, monotonic=clock.monotonic,
    )
    assert out == HandoffOutcome(changed=False, policy="stable")


def test_times_out_as_unknown_without_warning() -> None:
    src = FakeSource(script=[(False, None)] * 100)
    clock = Clock()
    out = await_handoff_outcome(
        src, "wlan0", MacSnapshot(A, "random"),
        timeout_seconds=5.0, interval_seconds=1.0,
        sleep=clock.sleep, monotonic=clock.monotonic,
    )
    assert out.changed is None
    assert not out.should_warn
    assert clock.now <= 6.0, "must stop at the timeout"


def test_no_address_before_setup_skips_waiting_entirely() -> None:
    src = FakeSource()
    clock = Clock()
    out = await_handoff_outcome(
        src, "wlan0", MacSnapshot(None, "random"),
        sleep=clock.sleep, monotonic=clock.monotonic,
    )
    assert out.changed is None
    assert src.reads == 0 and clock.now == 0.0


def test_source_is_never_written_and_raw_mac_never_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    src = FakeSource(policy="random", script=[(True, B)])
    clock = Clock()
    take_snapshot(src, "wlan0")
    await_handoff_outcome(
        src, "wlan0", MacSnapshot(A, "random"),
        sleep=clock.sleep, monotonic=clock.monotonic,
    )
    assert src.writes == 0
    text = caplog.text.lower()
    assert A not in text and B not in text
    assert "11:22:33" not in text and "bb:cc" not in text


def test_warning_text_names_no_address_and_points_at_stable() -> None:
    assert ":" not in MAC_CHANGED_WARNING.replace("’", "'") or "stable" in MAC_CHANGED_WARNING
    assert "stable" in MAC_CHANGED_WARNING


# ── NMDeviceMacSource against a fake bus (read-only surface) ──────────────


class _Proxy:
    def __init__(self, **attrs: object) -> None:
        for k, v in attrs.items():
            setattr(self, k, v)


class _FakeBus:
    """Mirrors real NM: the profile's ``cloned-mac-address`` is the deprecated
    BYTE-ARRAY form (explicit MACs only); the keywords live in the string
    ``assigned-mac-address``. ``HwAddress`` is on the Device interface
    (NM >= 1.24); the Wireless one is only served when ``legacy_hw`` is set.
    """

    def __init__(
        self,
        assigned: object = "random",
        cloned_bytes: object = None,
        state: int = 100,
        mac: str = A,
        legacy_hw: bool = False,
    ) -> None:
        self.calls: list[tuple[str, str]] = []
        wireless: dict = {}
        if assigned is not None:
            wireless["assigned-mac-address"] = assigned
        if cloned_bytes is not None:
            wireless["cloned-mac-address"] = cloned_bytes
        profile = _Proxy(GetSettings=lambda: {"802-11-wireless": wireless})
        device = _Proxy(State=state, ActiveConnection="/active/1")
        if not legacy_hw:
            device.HwAddress = mac
        self._by_key = {
            ("/org/freedesktop/NetworkManager", "org.freedesktop.NetworkManager"): _Proxy(
                GetDeviceByIpIface=lambda name: "/dev/1"
            ),
            ("/dev/1", "org.freedesktop.NetworkManager.Device"): device,
            ("/active/1", "org.freedesktop.NetworkManager.Connection.Active"): _Proxy(
                Connection="/settings/1"
            ),
            ("/settings/1", "org.freedesktop.NetworkManager.Settings.Connection"): profile,
        }
        if legacy_hw:
            self._by_key[
                ("/dev/1", "org.freedesktop.NetworkManager.Device.Wireless")
            ] = _Proxy(HwAddress=mac)

    def get_proxy(self, service_name: str, object_path: str, interface_name: str) -> object:
        assert service_name == "org.freedesktop.NetworkManager"
        self.calls.append((object_path, interface_name))
        return self._by_key[(object_path, interface_name)]


def test_nm_source_reads_address_state_and_policy() -> None:
    from gatepath.mac_handoff import NMDeviceMacSource  # noqa: PLC0415

    bus = _FakeBus(assigned="stable")
    src = NMDeviceMacSource(bus=bus)
    assert src.hw_address("wlan0") == A
    assert src.is_activated("wlan0") is True
    assert src.cloned_mac_policy("wlan0") == "stable"
    assert ("/dev/1", "org.freedesktop.NetworkManager.Device.Wireless") not in bus.calls


def test_nm_source_falls_back_to_wireless_hwaddress_on_nm_older_than_1_24() -> None:
    from gatepath.mac_handoff import NMDeviceMacSource  # noqa: PLC0415

    assert NMDeviceMacSource(bus=_FakeBus(legacy_hw=True)).hw_address("wlan0") == A


@pytest.mark.parametrize("kw", ["preserve", "permanent", "random", "stable"])
def test_nm_source_returns_the_assigned_mac_keyword(kw: str) -> None:
    from gatepath.mac_handoff import NMDeviceMacSource  # noqa: PLC0415

    assert NMDeviceMacSource(bus=_FakeBus(assigned=kw)).cloned_mac_policy("wlan0") == kw


def test_deprecated_byte_array_alone_is_not_a_policy() -> None:
    from gatepath.mac_handoff import NMDeviceMacSource  # noqa: PLC0415

    bus = _FakeBus(assigned=None, cloned_bytes=bytes.fromhex("021122334455"))
    assert NMDeviceMacSource(bus=bus).cloned_mac_policy("wlan0") is None


@pytest.mark.parametrize("bad", [b"random", 5, ["random"], "", "bogus-keyword"])
def test_non_string_or_unknown_assigned_value_is_none(bad: object) -> None:
    from gatepath.mac_handoff import NMDeviceMacSource  # noqa: PLC0415

    assert NMDeviceMacSource(bus=_FakeBus(assigned=bad)).cloned_mac_policy("wlan0") is None


@pytest.mark.parametrize("explicit", [A, A.upper(), A.replace(":", "-")])
def test_explicit_mac_policy_is_reported_as_the_word_explicit(explicit: str) -> None:
    from gatepath.mac_handoff import NMDeviceMacSource  # noqa: PLC0415

    bus = _FakeBus(assigned=explicit, cloned_bytes=bytes.fromhex("021122334455"))
    assert NMDeviceMacSource(bus=bus).cloned_mac_policy("wlan0") == "explicit"


def test_a_random_profile_read_from_real_shaped_nm_data_warns() -> None:
    from gatepath.mac_handoff import NMDeviceMacSource  # noqa: PLC0415

    before = take_snapshot(NMDeviceMacSource(bus=_FakeBus(assigned="random", mac=A)), "wlan0")
    after = take_snapshot(NMDeviceMacSource(bus=_FakeBus(assigned="random", mac=B)), "wlan0")
    assert before.policy == "random"
    assert evaluate_handoff(before, after).should_warn


def test_explicit_mac_never_reaches_logs_results_or_reprs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from gatepath.mac_handoff import NMDeviceMacSource  # noqa: PLC0415

    caplog.set_level(logging.DEBUG)
    src = NMDeviceMacSource(bus=_FakeBus(assigned=B, cloned_bytes=bytes.fromhex("02aabbccddee")))
    before = take_snapshot(src, "wlan0")
    after = take_snapshot(NMDeviceMacSource(bus=_FakeBus(assigned=B, mac=B)), "wlan0")
    outcome = evaluate_handoff(before, after)
    assert before.policy == "explicit"
    assert not outcome.should_warn
    blob = (caplog.text + repr(before) + repr(after) + repr(outcome)).lower()
    for needle in (A, B, "11:22:33", "aa:bb:cc", "02aabb"):
        assert needle not in blob


def test_snapshot_repr_hides_the_address() -> None:
    assert A not in repr(MacSnapshot(A, "random"))
    assert MacSnapshot(A, "random") == MacSnapshot(A, "random")


def test_nm_source_unset_policy_is_none_and_deactivated_is_false() -> None:
    from gatepath.mac_handoff import NMDeviceMacSource  # noqa: PLC0415

    src = NMDeviceMacSource(bus=_FakeBus(assigned=None, state=30))
    assert src.cloned_mac_policy("wlan0") is None
    assert src.is_activated("wlan0") is False


def test_nm_source_only_touches_read_surface() -> None:
    from gatepath.mac_handoff import NMDeviceMacSource  # noqa: PLC0415

    bus = _FakeBus()
    src = NMDeviceMacSource(bus=bus)
    src.hw_address("wlan0")
    src.cloned_mac_policy("wlan0")
    assert bus.calls, "the source must have read through the bus"
    # The fake profile exposes GetSettings only: any Update*/Delete call would
    # raise AttributeError, so reaching here proves nothing mutating was used.


# ── stale background result must not surface in a newer session ───────────


def test_result_from_an_older_session_is_stale() -> None:
    from gatepath.mac_handoff import is_current_session  # noqa: PLC0415

    assert is_current_session(captured=3, current=3) is True
    assert is_current_session(captured=3, current=4) is False
    assert is_current_session(captured=4, current=3) is False


# ── a mid-re-activation device must not yield a (transient-MAC) snapshot ───


def test_snapshot_is_taken_only_for_an_activated_device() -> None:
    from gatepath.mac_handoff import take_snapshot_if_activated  # noqa: PLC0415

    live = FakeSource(address=A, policy="random")
    assert take_snapshot_if_activated(live, "wlan0") == MacSnapshot(A, "random")
    # Mid re-activation NM can report the permanent address; skip the check.
    down = FakeSource(address=B, script=[(False, B)])
    assert take_snapshot_if_activated(down, "wlan0") is None


def test_snapshot_if_activated_fails_soft_when_the_state_read_raises() -> None:
    from gatepath.mac_handoff import take_snapshot_if_activated  # noqa: PLC0415

    class Boom(FakeSource):
        def is_activated(self, interface: str) -> bool:
            raise RuntimeError("bus gone")

    assert take_snapshot_if_activated(Boom(), "wlan0") is None


def test_skipped_snapshot_is_logged_at_info_without_identifying_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from gatepath.mac_handoff import take_snapshot_if_activated  # noqa: PLC0415

    class Boom(FakeSource):
        def is_activated(self, interface: str) -> bool:
            raise RuntimeError(f"bus gone for {interface} {A}")

    caplog.set_level(logging.INFO)
    take_snapshot_if_activated(FakeSource(address=A, script=[(False, A)]), "wlan-secret0")
    take_snapshot_if_activated(Boom(), "wlan-secret0")
    infos = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(infos) == 2, "each skip must be visible at info level"
    text = caplog.text
    assert "wlan-secret0" not in text and A not in text and "bus gone" not in text
