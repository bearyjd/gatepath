"""Fake-NM tests for gatepath.nm_profile_pin (the in-memory pin writer).

Only fakes: nothing here proves real NetworkManager behaviour.
"""

from __future__ import annotations

import copy
from typing import Optional

import pytest

from gatepath.mac_pin_journal import new_entry, value_matches
from gatepath.nm_profile_pin import (
    PIN_UPDATE2_FLAGS,
    UPDATE2_FLAG_IN_MEMORY,
    UPDATE2_FLAG_IN_MEMORY_ONLY,
    UPDATE2_FLAG_NO_REAPPLY,
    UPDATE2_FLAG_TO_DISK,
    NMProfilePinner,
    PinOutcome,
    ReadOutcome,
    RevertOutcome,
)
from tests.pin_clock import clock_at

NM = "org.freedesktop.NetworkManager"
MAC_NM = "02:00:5E:10:00:01"  # NM reports upper case
MAC = MAC_NM.lower()
UUID = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
BOOT = "c0ffee00-1111-4222-8333-444455556666"


class Opaque:
    """Stands in for a typed D-Bus variant the adapter must pass through untouched."""

    def __init__(self, value: object) -> None:
        self.value = value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Opaque) and other.value == self.value


class FakeTransport:
    def __init__(
        self,
        *,
        assigned: Optional[str] = "random",
        state: object = 100,
        hw: object = MAC_NM,
        active: object = "/active/1",
        active_state: int = 2,
        device_type: int = 2,
        conn_type: str = "802-11-wireless",
        unsaved: bool = False,
        marks_unsaved: bool = True,
        wifi_devices: int = 1,
        fail: frozenset = frozenset(),
    ) -> None:
        wireless = {"ssid": Opaque(b"Cafe")}
        if assigned is not None:
            wireless["assigned-mac-address"] = Opaque(assigned)
        self.settings = {
            "connection": {"id": Opaque("Cafe"), "uuid": Opaque(UUID), "type": Opaque(conn_type)},
            "802-11-wireless": wireless,
            "ipv4": {"method": Opaque("auto")},
        }
        self.state = state
        self.active = active
        self.active_state = active_state
        self.device_type = device_type
        self.hw = hw
        self.unsaved = unsaved  # a saved profile, as NM shows one at rest
        self.marks_unsaved = marks_unsaved  # an in-memory Update2 sets Unsaved
        self.wifi_devices = wifi_devices
        self.fail = fail
        self.updates: list[tuple[str, dict, int]] = []

    def _maybe_fail(self, op: str) -> None:
        if op in self.fail:
            raise RuntimeError(f"org.freedesktop.NetworkManager.Failed: {op} failed for {MAC_NM}")

    def device_path(self, interface: str) -> str:
        self._maybe_fail("device_path")
        assert interface == "wlan0"
        return "/dev/1"

    def device_paths(self) -> list[str]:
        self._maybe_fail("device_paths")
        return [f"/dev/{i}" for i in range(1, self.wifi_devices + 1)] + ["/dev/eth"]

    @staticmethod
    def _next(value: object) -> object:
        """A list is a sequence of successive reads; its last value repeats."""
        if isinstance(value, list):
            return value.pop(0) if len(value) > 1 else value[0]
        return value

    def get_property(self, path: str, interface: str, name: str) -> object:
        self._maybe_fail(f"prop:{name}")
        if (interface, name) == (f"{NM}.Device", "State"):
            return self._next(self.state)
        if (interface, name) == (f"{NM}.Device", "ActiveConnection"):
            return self._next(self.active)
        table = {
            (f"{NM}.Device", "HwAddress"): self.hw,
            (f"{NM}.Device", "DeviceType"): 1 if path == "/dev/eth" else (
                self.device_type if path == "/dev/1" else 2
            ),
            (f"{NM}.Connection.Active", "Connection"): "/settings/1",
            (f"{NM}.Connection.Active", "State"): self.active_state,
            (f"{NM}.Settings.Connection", "Flags"): 0x1 if self.unsaved else 0x0,
        }
        return table[(interface, name)]

    def connection_path_by_uuid(self, uuid: str) -> str:
        self._maybe_fail("by_uuid")
        assert uuid == UUID
        return "/settings/1"

    def get_settings(self, path: str) -> dict:
        self._maybe_fail("get_settings")
        assert path == "/settings/1"
        return copy.deepcopy(self.settings)

    def unpack(self, value: object) -> object:
        return value.value if isinstance(value, Opaque) else value

    def pack_string(self, value: str) -> object:
        return Opaque(value)

    def update2(self, path: str, settings: dict, flags: int) -> None:
        self._maybe_fail("update2")
        self.updates.append((path, copy.deepcopy(settings), flags))
        self.settings = copy.deepcopy(settings)
        if flags & 0x2 and self.marks_unsaved:  # IN_MEMORY
            self.unsaved = True


def _read(t: FakeTransport):
    return NMProfilePinner(t).read_source("wlan0")


# ── flag constants ─────────────────────────────────────────────────────────


def test_flag_values_match_nm_dbus_api() -> None:
    assert UPDATE2_FLAG_TO_DISK == 0x1
    assert UPDATE2_FLAG_IN_MEMORY == 0x2
    assert UPDATE2_FLAG_IN_MEMORY_ONLY == 0x8
    assert UPDATE2_FLAG_NO_REAPPLY == 0x40
    assert PIN_UPDATE2_FLAGS == 0x42


# ── read_source ────────────────────────────────────────────────────────────


def test_read_source_reads_activated_device() -> None:
    result = _read(FakeTransport())
    assert result.outcome is ReadOutcome.OK
    src = result.source
    assert src is not None
    assert src.address == MAC
    assert src.profile_uuid == UUID
    assert src.original_policy == "random"
    assert src.facts.policy == "random"
    assert src.wifi_device_count == 1
    assert MAC not in repr(result) and MAC_NM not in repr(result)


def test_read_source_refuses_when_not_activated() -> None:
    assert _read(FakeTransport(state=70)).outcome is ReadOutcome.NOT_ACTIVATED


@pytest.mark.parametrize("hw", [None, "", "garbage", 5])
def test_read_source_refuses_unreadable_address(hw: object) -> None:
    assert _read(FakeTransport(hw=hw)).outcome is ReadOutcome.ADDRESS_UNREADABLE


@pytest.mark.parametrize("op", ["device_path", "prop:State", "prop:HwAddress", "get_settings"])
def test_read_source_nm_errors_are_typed_and_logged(op: str, caplog: pytest.LogCaptureFixture) -> None:
    result = _read(FakeTransport(fail=frozenset({op})))
    assert result.outcome is ReadOutcome.NM_ERROR
    assert result.source is None
    assert caplog.records
    assert MAC_NM not in caplog.text and MAC not in caplog.text


def test_read_source_counts_only_wifi_devices() -> None:
    assert _read(FakeTransport(wifi_devices=3)).source.wifi_device_count == 3


# ── pin ────────────────────────────────────────────────────────────────────


def test_pin_sends_in_memory_no_reapply_only_with_string_and_no_cloned() -> None:
    t = FakeTransport()
    pinner = NMProfilePinner(t)
    src = pinner.read_source("wlan0").source
    result = pinner.pin(src)
    assert result.outcome is PinOutcome.PINNED
    assert len(t.updates) == 1
    path, sent, flags = t.updates[0]
    assert path == "/settings/1"
    assert flags == 0x42
    assert not flags & (UPDATE2_FLAG_TO_DISK | UPDATE2_FLAG_IN_MEMORY_ONLY)
    wireless = sent["802-11-wireless"]
    assert wireless["assigned-mac-address"] == Opaque(MAC)
    assert isinstance(wireless["assigned-mac-address"].value, str)
    assert "cloned-mac-address" not in wireless
    # Everything else is passed through untouched (Update2 replaces the whole profile).
    assert sent["connection"] == t.get_settings("/settings/1")["connection"]
    assert wireless["ssid"] == Opaque(b"Cafe")
    assert sent["ipv4"] == {"method": Opaque("auto")}


def test_pin_refuses_if_profile_changed_since_read() -> None:
    t = FakeTransport()
    pinner = NMProfilePinner(t)
    src = pinner.read_source("wlan0").source
    t.settings["802-11-wireless"]["assigned-mac-address"] = Opaque("stable")
    assert pinner.pin(src).outcome is PinOutcome.PROFILE_CHANGED
    assert t.updates == []


def test_pin_read_error_before_update2_is_definitely_not_applied(
    caplog: pytest.LogCaptureFixture,
) -> None:
    t = FakeTransport()
    pinner = NMProfilePinner(t)
    src = pinner.read_source("wlan0").source
    t.fail = frozenset({"get_settings"})
    assert pinner.pin(src).outcome is PinOutcome.NOT_APPLIED
    assert t.updates == []
    assert caplog.records
    assert MAC_NM not in caplog.text and MAC not in caplog.text


def test_pin_update2_error_is_ambiguous(caplog: pytest.LogCaptureFixture) -> None:
    t = FakeTransport()
    pinner = NMProfilePinner(t)
    src = pinner.read_source("wlan0").source
    t.fail = frozenset({"update2"})
    assert pinner.pin(src).outcome is PinOutcome.AMBIGUOUS
    assert MAC_NM not in caplog.text and MAC not in caplog.text


def test_pin_update2_applied_then_reply_lost_is_ambiguous_and_revertible() -> None:
    """NM applied the Update2 but the reply never came (e.g. the 5 s timeout)."""

    class LostReply(FakeTransport):
        def update2(self, path: str, settings: dict, flags: int) -> None:
            super().update2(path, settings, flags)
            if len(self.updates) == 1:
                raise TimeoutError("Timeout was reached")

    t = LostReply()
    pinner = NMProfilePinner(t)
    src = pinner.read_source("wlan0").source
    assert pinner.pin(src).outcome is PinOutcome.AMBIGUOUS
    # The pin IS live in NM, so compare-and-revert must find and revert it.
    assert t.settings["802-11-wireless"]["assigned-mac-address"] == Opaque(MAC)
    assert pinner.revert("/settings/1", lambda v: v == MAC, "random").outcome is RevertOutcome.REVERTED
    assert t.settings["802-11-wireless"]["assigned-mac-address"] == Opaque("random")


# ── revert ─────────────────────────────────────────────────────────────────


def _pinned() -> tuple[FakeTransport, NMProfilePinner]:
    t = FakeTransport()
    pinner = NMProfilePinner(t)
    assert pinner.pin(pinner.read_source("wlan0").source).outcome is PinOutcome.PINNED
    return t, pinner


def test_revert_restores_policy_in_memory_with_no_reapply() -> None:
    t, pinner = _pinned()
    # NM mirrors an explicit assigned MAC into the legacy byte array.
    t.settings["802-11-wireless"]["cloned-mac-address"] = Opaque(b"\x02\x00\x5e\x10\x00\x01")
    result = pinner.revert("/settings/1", lambda v: v == MAC, "random")
    assert result.outcome is RevertOutcome.REVERTED
    _, sent, flags = t.updates[-1]
    assert flags == 0x42
    assert sent["802-11-wireless"]["assigned-mac-address"] == Opaque("random")
    assert "cloned-mac-address" not in sent["802-11-wireless"]


def test_revert_to_unset_removes_key() -> None:
    t, pinner = _pinned()
    assert pinner.revert("/settings/1", lambda v: v == MAC, None).outcome is RevertOutcome.REVERTED
    assert "assigned-mac-address" not in t.updates[-1][1]["802-11-wireless"]


def test_revert_leaves_a_changed_value_alone() -> None:
    t, pinner = _pinned()
    t.settings["802-11-wireless"]["assigned-mac-address"] = Opaque("stable")
    before = len(t.updates)
    result = pinner.revert("/settings/1", lambda v: v == MAC, "random")
    assert result.outcome is RevertOutcome.VALUE_CHANGED
    assert len(t.updates) == before


def test_revert_works_with_journal_matcher() -> None:
    t, pinner = _pinned()
    entry = new_entry(UUID, BOOT, MAC, "random", clock=clock_at(1.0))
    assert pinner.revert("/settings/1", lambda v: value_matches(entry, v), "random").outcome is (
        RevertOutcome.REVERTED
    )


@pytest.mark.parametrize("op", ["get_settings", "update2"])
def test_revert_nm_error_is_typed(op: str) -> None:
    t, pinner = _pinned()
    t.fail = frozenset({op})
    assert pinner.revert("/settings/1", lambda v: v == MAC, "random").outcome is RevertOutcome.NM_ERROR


# ── read_state (recovery) ──────────────────────────────────────────────────


def test_read_state_reports_value_and_unsaved() -> None:
    t, pinner = _pinned()
    state = pinner.read_state(UUID)
    assert state.outcome is ReadOutcome.OK
    assert state.settings_path == "/settings/1"
    assert state.current_value == MAC
    assert state.unsaved is True
    assert MAC not in repr(state)


def test_read_state_saved_profile() -> None:
    t = FakeTransport(unsaved=False)
    assert NMProfilePinner(t).read_state(UUID).unsaved is False


def test_read_state_profile_gone() -> None:
    t = FakeTransport(fail=frozenset({"by_uuid"}))
    assert NMProfilePinner(t).read_state(UUID).outcome is ReadOutcome.NM_ERROR


def test_read_source_never_reads_address_unless_activated() -> None:
    class Recording(FakeTransport):
        def __init__(self) -> None:
            super().__init__(state=70)
            self.props: list[str] = []

        def get_property(self, path: str, interface: str, name: str) -> object:
            self.props.append(name)
            return super().get_property(path, interface, name)

    t = Recording()
    assert NMProfilePinner(t).read_source("wlan0").outcome is ReadOutcome.NOT_ACTIVATED
    assert "HwAddress" not in t.props


# ── Wi-Fi only, atomic read, re-validation at pin time ─────────────────────


def test_read_source_refuses_non_wifi_device() -> None:
    assert _read(FakeTransport(device_type=1)).outcome is ReadOutcome.NOT_WIFI


def test_read_source_refuses_non_wifi_profile() -> None:
    assert _read(FakeTransport(conn_type="802-3-ethernet")).outcome is ReadOutcome.NOT_WIFI


def test_read_source_rechecks_activated_after_address_read() -> None:
    assert _read(FakeTransport(state=[100, 30])).outcome is ReadOutcome.NOT_ACTIVATED


def test_read_source_refuses_if_active_connection_changed_during_read() -> None:
    t = FakeTransport(active=["/active/1", "/active/2"])
    assert _read(t).outcome is ReadOutcome.NOT_ACTIVATED


def test_read_source_refuses_unless_active_connection_activated() -> None:
    assert _read(FakeTransport(active_state=1)).outcome is ReadOutcome.NOT_ACTIVATED


@pytest.mark.parametrize("method", ["pin", "revert"])
def test_pin_and_revert_refuse_without_wireless_section(method: str) -> None:
    t = FakeTransport()
    pinner = NMProfilePinner(t)
    src = pinner.read_source("wlan0").source
    del t.settings["802-11-wireless"]
    if method == "pin":
        assert pinner.pin(src).outcome is PinOutcome.NOT_WIFI
    else:
        assert pinner.revert("/settings/1", lambda v: True, "random").outcome is RevertOutcome.NOT_WIFI
    assert t.updates == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.__setitem__("802-11-wireless-security", {"key-mgmt": Opaque("wpa-psk")}),
        lambda s: s.__setitem__("802-1x", {}),
        lambda s: s["802-11-wireless"].__setitem__("cloned-mac-address", Opaque(b"\x02\x00\x5e\x10\x00\x01")),
        lambda s: s["connection"].__setitem__("uuid", Opaque("3f2504e0-4f89-41d3-9a0c-0305e82c3399")),
        lambda s: s["connection"].__setitem__("type", Opaque("802-3-ethernet")),
    ],
)
def test_pin_revalidates_fresh_settings(mutate) -> None:
    t = FakeTransport()
    pinner = NMProfilePinner(t)
    src = pinner.read_source("wlan0").source
    mutate(t.settings)
    assert pinner.pin(src).outcome in (PinOutcome.PROFILE_CHANGED, PinOutcome.NOT_WIFI)
    assert t.updates == []


def test_pin_refuses_a_non_local_address() -> None:
    import dataclasses

    t = FakeTransport()
    pinner = NMProfilePinner(t)
    src = dataclasses.replace(pinner.read_source("wlan0").source, address="00:00:5e:00:53:01")
    assert pinner.pin(src).outcome is PinOutcome.PROFILE_CHANGED
    assert t.updates == []


# ── error logging and a deleted profile ────────────────────────────────────


def test_error_message_text_is_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    class Chatty(FakeTransport):
        def get_settings(self, path: str) -> dict:
            raise RuntimeError("connection 'Evil SSID\nFORGED LOG LINE' 02.00.5e.10.00.01")

    NMProfilePinner(Chatty()).read_source("wlan0")
    assert caplog.records
    assert "Evil" not in caplog.text and "FORGED" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_nm_call_error_logs_only_its_dbus_name(caplog: pytest.LogCaptureFixture) -> None:
    from gatepath.nm_profile_pin import NMCallError

    class Denied(FakeTransport):
        def get_settings(self, path: str) -> dict:
            raise NMCallError("org.freedesktop.NetworkManager.PermissionDenied")

    NMProfilePinner(Denied()).read_source("wlan0")
    assert "org.freedesktop.NetworkManager.PermissionDenied" in caplog.text


def test_read_state_deleted_profile_is_gone_not_an_error() -> None:
    from gatepath.nm_profile_pin import ConnectionNotFound

    class Gone(FakeTransport):
        def connection_path_by_uuid(self, uuid: str) -> str:
            raise ConnectionNotFound("org.freedesktop.NetworkManager.Settings.InvalidConnection")

    assert NMProfilePinner(Gone()).read_state(UUID).outcome is ReadOutcome.PROFILE_GONE


# ── revert reports what it saw (pin / original / other) ────────────────────


def test_revert_seeing_the_original_reports_original_not_a_change() -> None:
    from gatepath.nm_profile_pin import Observed

    t = FakeTransport()  # never pinned: still "random"
    result = NMProfilePinner(t).revert("/settings/1", lambda v: v == MAC, "random")
    assert result.outcome is RevertOutcome.VALUE_CHANGED
    assert result.observed is Observed.ORIGINAL
    assert t.updates == []


def test_revert_seeing_unset_original_reports_original() -> None:
    from gatepath.nm_profile_pin import Observed

    t = FakeTransport(assigned=None)
    result = NMProfilePinner(t).revert("/settings/1", lambda v: v == MAC, None)
    assert result.observed is Observed.ORIGINAL


def test_revert_seeing_a_third_party_value_reports_other() -> None:
    from gatepath.nm_profile_pin import Observed

    t, pinner = _pinned()
    t.settings["802-11-wireless"]["assigned-mac-address"] = Opaque("stable")
    result = pinner.revert("/settings/1", lambda v: v == MAC, "random")
    assert result.outcome is RevertOutcome.VALUE_CHANGED
    assert result.observed is Observed.OTHER


def test_revert_success_reports_pin() -> None:
    from gatepath.nm_profile_pin import Observed

    _, pinner = _pinned()
    assert pinner.revert("/settings/1", lambda v: v == MAC, "random").observed is Observed.PIN


def test_revert_strips_only_the_nm_mirror_of_the_pin() -> None:
    t, pinner = _pinned()
    t.settings["802-11-wireless"]["cloned-mac-address"] = Opaque(bytes.fromhex(MAC.replace(":", "")))
    assert pinner.revert("/settings/1", lambda v: v == MAC, "random").outcome is RevertOutcome.REVERTED
    assert "cloned-mac-address" not in t.updates[-1][1]["802-11-wireless"]


def test_revert_leaves_a_third_party_legacy_cloned_mac_alone() -> None:
    from gatepath.nm_profile_pin import Observed

    t, pinner = _pinned()
    t.settings["802-11-wireless"]["cloned-mac-address"] = Opaque(b"\x02\x00\x5e\x10\x00\x99")
    before = len(t.updates)
    result = pinner.revert("/settings/1", lambda v: v == MAC, "random")
    assert result.outcome is RevertOutcome.VALUE_CHANGED
    assert result.observed is Observed.OTHER
    assert len(t.updates) == before


def test_pin_source_cannot_be_built_outside_read_source() -> None:
    from gatepath.mac_pin_policy import ProfileFacts
    from gatepath.nm_profile_pin import PinSource

    facts = ProfileFacts(policy="random", stable_id=None, secured=False, bound_to_device=False)
    with pytest.raises(TypeError):
        PinSource("/settings/1", UUID, MAC, "random", facts, 1)


@pytest.mark.parametrize("kind", ["rejected", "not_found"])
def test_update2_explicitly_rejected_is_definitely_not_applied(kind: str) -> None:
    from gatepath.nm_profile_pin import ConnectionNotFound, NMRejected

    class Denied(FakeTransport):
        def update2(self, path: str, settings: dict, flags: int) -> None:
            if kind == "rejected":
                raise NMRejected("org.freedesktop.NetworkManager.Settings.PermissionDenied")
            raise ConnectionNotFound("org.freedesktop.NetworkManager.Settings.InvalidConnection")

    t = Denied()
    pinner = NMProfilePinner(t)
    assert pinner.pin(pinner.read_source("wlan0").source).outcome is PinOutcome.NOT_APPLIED


def test_revert_of_a_pin_saved_to_disk_is_reported_not_edited(caplog: pytest.LogCaptureFixture) -> None:
    from gatepath.nm_profile_pin import Observed

    t, pinner = _pinned()
    t.unsaved = False  # another tool saved the profile while it was pinned
    before = len(t.updates)
    result = pinner.revert("/settings/1", lambda v: v == MAC, "random", unsaved_flag_verified=True)
    assert result.outcome is RevertOutcome.PIN_PERSISTED
    assert result.observed is Observed.PIN
    assert len(t.updates) == before
    assert caplog.records and MAC not in caplog.text and MAC_NM not in caplog.text


def test_original_assigned_with_a_foreign_legacy_cloned_mac_is_other() -> None:
    from gatepath.nm_profile_pin import Observed

    t = FakeTransport()
    t.settings["802-11-wireless"]["cloned-mac-address"] = Opaque(b"\x02\x00\x5e\x10\x00\x99")
    result = NMProfilePinner(t).revert("/settings/1", lambda v: v == MAC, "random")
    assert result.observed is Observed.OTHER


def test_every_revert_rereads_before_its_update2() -> None:
    class Counting(FakeTransport):
        def __init__(self) -> None:
            super().__init__()
            self.trace: list[str] = []

        def get_settings(self, path: str) -> dict:
            self.trace.append("read")
            return super().get_settings(path)

        def update2(self, path: str, settings: dict, flags: int) -> None:
            self.trace.append("write")
            super().update2(path, settings, flags)

    t = Counting()
    pinner = NMProfilePinner(t)
    pinner.pin(pinner.read_source("wlan0").source)
    t.trace.clear()
    pinner.revert("/settings/1", lambda v: v == MAC, "random")
    pinner.revert("/settings/1", lambda v: v == MAC, "random")
    assert t.trace == ["read", "write", "read"]


def test_pin_source_repr_has_no_uuid() -> None:
    assert UUID not in repr(_read(FakeTransport()).source)


_UNKNOWN_OUTCOME_NAMES = [
    "org.freedesktop.DBus.Error.NoReply",
    "org.freedesktop.DBus.Error.Timeout",
    "org.freedesktop.DBus.Error.TimedOut",
    "org.freedesktop.DBus.Error.ServiceUnknown",
    "org.freedesktop.DBus.Error.Disconnected",
    "org.freedesktop.NetworkManager.Settings.Failed",
    "",
]


@pytest.mark.parametrize("name", _UNKNOWN_OUTCOME_NAMES)
def test_update2_nm_call_error_without_a_rejection_is_ambiguous(name: str) -> None:
    from gatepath.nm_profile_pin import NMCallError

    class Lost(FakeTransport):
        def update2(self, path: str, settings: dict, flags: int) -> None:
            raise NMCallError(name)

    pinner = NMProfilePinner(Lost())
    assert pinner.pin(pinner.read_source("wlan0").source).outcome is PinOutcome.AMBIGUOUS



# ── the Unsaved flag is only trusted once it was seen on our own pin ───────


def test_pin_records_that_nm_marked_the_profile_unsaved() -> None:
    t = FakeTransport()
    pinner = NMProfilePinner(t)
    assert pinner.pin(pinner.read_source("wlan0").source).unsaved_flag_seen is True


def test_pin_records_a_missing_unsaved_flag(caplog: pytest.LogCaptureFixture) -> None:
    t = FakeTransport(marks_unsaved=False)  # NM did not set Unsaved for an in-memory Update2
    sleeps: list[float] = []
    pinner = NMProfilePinner(t, sleep=sleeps.append)
    result = pinner.pin(pinner.read_source("wlan0").source)
    assert result.outcome is PinOutcome.PINNED
    assert result.unsaved_flag_seen is False
    assert caplog.records and MAC not in caplog.text
    assert len(sleeps) == 1  # re-read once after a short delay before concluding


def test_pin_treats_an_unreadable_flag_as_not_seen() -> None:
    class NoFlags(FakeTransport):
        def get_property(self, path: str, iface: str, name: str) -> object:
            if name == "Flags":
                raise RuntimeError("gone")
            return super().get_property(path, iface, name)

    pinner = NMProfilePinner(NoFlags(), sleep=lambda _s: None)
    result = pinner.pin(pinner.read_source("wlan0").source)
    assert result.outcome is PinOutcome.PINNED and result.unsaved_flag_seen is False


def test_revert_without_a_verified_flag_never_reports_persisted_or_success() -> None:
    from gatepath.nm_profile_pin import Observed

    t, pinner = _pinned()
    t.unsaved = False
    before = len(t.updates)
    result = pinner.revert("/settings/1", lambda v: v == MAC, "random")
    assert result.outcome is RevertOutcome.UNSAVED_FLAG_UNRELIABLE
    assert result.observed is Observed.PIN
    assert len(t.updates) == before



def test_a_profile_already_unsaved_before_the_pin_does_not_verify_the_flag() -> None:
    # Another tool's in-memory change left it Unsaved: seeing Unsaved after
    # our pin proves nothing about our write.
    t = FakeTransport(unsaved=True)
    pinner = NMProfilePinner(t, sleep=lambda _s: None)
    assert pinner.pin(pinner.read_source("wlan0").source).unsaved_flag_seen is False


def test_unsaved_set_late_is_seen_on_the_delayed_reread() -> None:
    class Late(FakeTransport):
        def __init__(self) -> None:
            super().__init__(marks_unsaved=False)

    t = Late()
    pinner = NMProfilePinner(t, sleep=lambda _s: setattr(t, "unsaved", True))
    assert pinner.pin(pinner.read_source("wlan0").source).unsaved_flag_seen is True


def test_a_transient_flags_error_after_the_pin_is_retried() -> None:
    class Flaky(FakeTransport):
        flags_reads = 0

        def get_property(self, path: str, iface: str, name: str) -> object:
            if name == "Flags":
                self.flags_reads += 1
                if self.flags_reads == 2:  # the first read after the pin
                    raise RuntimeError("NoReply")
            return super().get_property(path, iface, name)

    t = Flaky()
    pinner = NMProfilePinner(t, sleep=lambda _s: None)
    assert pinner.pin(pinner.read_source("wlan0").source).unsaved_flag_seen is True


def test_revert_rereads_the_flag_once_before_concluding_unreliable() -> None:
    t, pinner = _pinned()
    t.unsaved = False
    pinner = NMProfilePinner(t, sleep=lambda _s: setattr(t, "unsaved", True))
    result = pinner.revert("/settings/1", lambda v: v == MAC, "random")
    assert result.outcome is RevertOutcome.REVERTED


@pytest.mark.parametrize("flags", [None, "1", Opaque(1)])
def test_unreadable_flags_on_revert_is_an_nm_error_to_retry(flags: object) -> None:
    class Odd(FakeTransport):
        def get_property(self, path: str, iface: str, name: str) -> object:
            if name == "Flags":
                return flags
            return super().get_property(path, iface, name)

    t = Odd()
    t.settings["802-11-wireless"]["assigned-mac-address"] = Opaque(MAC)
    result = NMProfilePinner(t, sleep=lambda _s: None).revert("/settings/1", lambda v: v == MAC, "random")
    assert result.outcome is RevertOutcome.NM_ERROR
