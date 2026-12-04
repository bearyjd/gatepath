"""Device-level NM signal wiring: subscription, coalescing, the bounded safety
re-read, and release. Headless: fake bus, fake Gio connection, manual clock.
"""

from __future__ import annotations

import logging
import sys
from typing import List, Optional

from gatepath.nm_device_signals import parse_device_change
from gatepath.nm_recheck_timer import RecheckTimer
from gatepath.portal_monitor import DbusNMConnectivitySignals
from tests.nm_device_fakes import (
    ACTIVE_CONNECTION,
    DEVICE_PATH,
    FakeBus,
    FakeScheduler,
)


class TypeReader:
    """Fake async DeviceType reader: answers from ``types`` (default Wi-Fi)."""

    def __init__(self, types: Optional[dict] = None) -> None:
        self.types = types or {}
        self.reads: List[str] = []

    def __call__(self, path: str, done) -> None:  # type: ignore[no-untyped-def]
        self.reads.append(path)
        done(self.types.get(path, 2))


def _subscribe_full(bus: FakeBus, sched: FakeScheduler, reader: Optional[TypeReader] = None):  # type: ignore[no-untyped-def]
    """Subscribe with a recheck, then drain the one-shot initial check so
    tests start clean. Returns (signals, subscription, calls, rechecks)."""
    calls: List[float] = []
    rechecks: List[float] = []
    signals = DbusNMConnectivitySignals(
        bus=bus, scheduler=sched, clock=sched.clock, device_type_reader=reader or TypeReader()
    )
    sub = signals.subscribe(
        lambda: calls.append(sched.now), recheck=lambda: rechecks.append(sched.now)
    )
    sched.run_idle()
    calls.clear()
    return signals, sub, calls, rechecks


def _subscribe(bus: FakeBus, sched: FakeScheduler):  # type: ignore[no-untyped-def]
    signals, sub, calls, _ = _subscribe_full(bus, sched)
    return signals, sub, calls


def _activate(bus: FakeBus) -> None:
    bus.connection.emit({"State": 100, "ActiveConnection": ACTIVE_CONNECTION})


# ── subscription shape ──────────────────────────────────────────────────


def test_subscribes_to_device_properties_changed_with_arg0_filter() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _subscribe(bus, sched)

    ((match, _),) = bus.connection.subscriptions.values()
    assert match[:5] == (
        "org.freedesktop.NetworkManager",
        "org.freedesktop.DBus.Properties",
        "PropertiesChanged",
        None,
        "org.freedesktop.NetworkManager.Device",
    )
    assert len(bus.proxy.StateChanged.handlers) == 1


def test_device_connectivity_change_alone_triggers_the_callback() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _, _, calls = _subscribe(bus, sched)

    bus.connection.emit({"Ip4Connectivity": 2})
    sched.run_idle()

    assert calls == [0.0]


def test_irrelevant_device_property_does_not_trigger() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _, _, calls = _subscribe(bus, sched)

    bus.connection.emit({"Autoconnect": True})
    bus.connection.emit({"State": 70})  # not ACTIVATED
    sched.run_idle()

    assert calls == []


def test_activation_and_connection_change_trigger() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _, _, calls = _subscribe(bus, sched)

    bus.connection.emit({"State": 100})
    sched.run_idle()
    bus.connection.emit({"ActiveConnection": ACTIVE_CONNECTION})
    sched.run_idle()

    assert len(calls) == 2


def test_non_device_path_and_wrong_interface_are_ignored() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _, _, calls = _subscribe(bus, sched)
    ((_, callback),) = bus.connection.subscriptions.values()

    params = ("org.freedesktop.NetworkManager.Device", {"Ip4Connectivity": 2}, [])
    callback(None, ":1.5", "/org/freedesktop/NetworkManager/Settings/1", "", "", params)
    callback(None, ":1.5", DEVICE_PATH, "", "", ("org.example.Other", {"Ip4Connectivity": 2}, []))
    sched.run_idle()

    assert calls == []


def test_malformed_parameters_never_raise() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _, _, calls = _subscribe(bus, sched)
    ((_, callback),) = bus.connection.subscriptions.values()

    for params in (None, (), ("x",), ("org.freedesktop.NetworkManager.Device", ["no"], []), 7):
        callback(None, ":1.5", DEVICE_PATH, "", "", params)
    callback(None, ":1.5", 42, "", "", None)
    sched.run_idle()

    assert calls == []


def test_parse_accepts_a_variant_like_object() -> None:
    class _Variant:
        def unpack(self):  # type: ignore[no-untyped-def]
            return ("org.freedesktop.NetworkManager.Device", {"Ip4Connectivity": 3}, [])

    assert parse_device_change(DEVICE_PATH, _Variant()) == {"Ip4Connectivity": 3}


# ── coalescing ──────────────────────────────────────────────────────────


def test_same_tick_burst_collapses_to_one_callback() -> None:
    # Activation in the capture: State, a NONE reading, then FULL within the
    # same second, plus the manager StateChanged.
    bus, sched = FakeBus(), FakeScheduler()
    _, _, calls = _subscribe(bus, sched)

    _activate(bus)
    bus.connection.emit({"Ip4Connectivity": 1})
    bus.connection.emit({"Ip4Connectivity": 4})
    bus.proxy.StateChanged.fire(60)
    assert sched.run_idle() == 1

    assert len(calls) == 1


def test_manager_state_changed_still_triggers() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _, _, calls = _subscribe(bus, sched)

    bus.proxy.StateChanged.fire(70)
    sched.run_idle()

    assert calls == [0.0]


# ── degraded device subscription ────────────────────────────────────────


def test_device_subscription_failure_warns_once_and_keeps_manager(caplog) -> None:
    bus, sched = FakeBus(connection_error=RuntimeError("no gio")), FakeScheduler()
    signals = DbusNMConnectivitySignals(bus=bus, scheduler=sched, clock=sched.clock)
    calls: List[int] = []

    with caplog.at_level(logging.WARNING, logger="gatepath.portal_monitor"):
        sub1 = signals.subscribe(lambda: calls.append(1))
        sub2 = signals.subscribe(lambda: calls.append(2))
    bus.proxy.StateChanged.fire(60)
    sched.run_idle()

    warnings = [r for r in caplog.records if "device connectivity signals" in r.message]
    assert len(warnings) == 1
    assert sorted(calls) == [1, 2]
    sub1.unsubscribe()
    sub2.unsubscribe()


def test_injected_bus_and_scheduler_import_neither_dasbus_nor_gi() -> None:
    before = (sys.modules.get("dasbus"), sys.modules.get("gi"))
    bus, sched = FakeBus(), FakeScheduler()
    _, sub, _ = _subscribe(bus, sched)
    _activate(bus)
    bus.connection.emit({"Ip4Connectivity": 2})
    sched.run_idle()
    sched.advance(60)
    sub.unsubscribe()

    assert (sys.modules.get("dasbus"), sys.modules.get("gi")) == before


# ── release ─────────────────────────────────────────────────────────────


def test_unsubscribe_releases_both_handlers_timer_and_idle() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _, sub, calls = _subscribe(bus, sched)
    _activate(bus)
    bus.connection.emit({"Ip4Connectivity": 3})  # armed + an idle pending
    assert sched.timeouts and sched.idles

    sub.unsubscribe()

    assert bus.proxy.StateChanged.disconnected == [1]
    assert bus.connection.unsubscribed == [1]
    assert sched.timeouts == {} and sched.idles == {}
    assert sched.bad_removes == []
    # Late deliveries after release do nothing.
    bus.proxy.StateChanged.fire(60)
    sched.advance(120)
    assert calls == [] and sched.timeouts == {} and sched.idles == {}


def test_unsubscribe_is_idempotent() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _, sub, _ = _subscribe(bus, sched)
    _activate(bus)
    bus.connection.emit({"Ip4Connectivity": 3})

    sub.unsubscribe()
    removed = list(sched.removed)
    sub.unsubscribe()

    assert sched.removed == removed
    assert bus.proxy.StateChanged.disconnected == [1]
    assert bus.connection.unsubscribed == [1]


def test_unsubscribe_after_window_expired_removes_no_dead_source() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _, sub, _ = _subscribe(bus, sched)
    _activate(bus)
    bus.connection.emit({"Ip4Connectivity": 3})
    sched.run_idle()
    sched.advance(400)  # the tick returned False; GLib destroyed the source
    assert sched.timeouts == {}

    sub.unsubscribe()

    assert sched.bad_removes == []


def test_unsubscribe_swallows_disconnect_errors() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _, sub, _ = _subscribe(bus, sched)

    def boom(_id: int) -> None:
        raise RuntimeError("boom")

    bus.proxy.StateChanged.disconnect = boom  # type: ignore[assignment]
    bus.connection.signal_unsubscribe = boom  # type: ignore[assignment]

    sub.unsubscribe()


def test_real_glib_variant_parses_to_native_types_and_arms_the_timer() -> None:
    import pytest

    glib = pytest.importorskip("gi.repository.GLib")
    from gatepath.nm_device_signals import is_relevant

    v = glib.Variant
    params = v(
        "(sa{sv}as)",
        (
            "org.freedesktop.NetworkManager.Device",
            {
                "Ip4Connectivity": v("u", 2),
                "State": v("u", 100),
                "ActiveConnection": v("o", ACTIVE_CONNECTION),
            },
            [],
        ),
    )

    changed = parse_device_change(DEVICE_PATH, params)

    assert changed == {"Ip4Connectivity": 2, "State": 100, "ActiveConnection": ACTIVE_CONNECTION}
    assert is_relevant(changed)
    sched = FakeScheduler()
    timer = RecheckTimer(lambda: None, sched, clock=sched.clock)
    timer.note_type(DEVICE_PATH, 2)
    timer.note(DEVICE_PATH, changed)
    assert timer.armed


# ── initial check, recheck routing, device types ────────────────────────


def test_subscribe_runs_one_initial_check() -> None:
    # Already connected at start: no signal will come, so check once.
    bus, sched = FakeBus(), FakeScheduler()
    signals = DbusNMConnectivitySignals(bus=bus, scheduler=sched, clock=sched.clock)
    calls: List[int] = []
    signals.subscribe(lambda: calls.append(1))

    sched.run_idle()
    sched.run_idle()

    assert calls == [1]


def test_safety_ticks_call_recheck_never_the_signal_callback() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _, _, calls, rechecks = _subscribe_full(bus, sched)
    _activate(bus)
    bus.connection.emit({"Ip4Connectivity": 3})
    sched.run_idle()
    assert calls == [0.0]

    sched.advance(100)

    assert calls == [0.0]
    assert rechecks == [20.0, 40.0, 60.0, 80.0, 100.0]


def test_a_signal_in_the_same_idle_as_a_tick_wins() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _, _, calls, rechecks = _subscribe_full(bus, sched)
    _activate(bus)
    bus.connection.emit({"Ip4Connectivity": 3})
    sched.run_idle()
    calls.clear()
    ((_, tick, _),) = sched.timeouts.values()

    tick()  # queues a recheck
    bus.proxy.StateChanged.fire(60)  # then a real signal before the idle runs
    sched.run_idle()

    assert calls == [0.0] and rechecks == []


def test_without_a_recheck_no_timer_and_no_type_reads() -> None:
    bus, sched, reader = FakeBus(), FakeScheduler(), TypeReader()
    signals = DbusNMConnectivitySignals(
        bus=bus, scheduler=sched, clock=sched.clock, device_type_reader=reader
    )
    signals.subscribe(lambda: None)
    _activate(bus)
    bus.connection.emit({"Ip4Connectivity": 3})

    assert sched.timeouts == {} and reader.reads == []


def test_device_type_is_read_once_per_device() -> None:
    bus, sched, reader = FakeBus(), FakeScheduler(), TypeReader()
    _subscribe_full(bus, sched, reader)
    for _ in range(5):
        _activate(bus)
        bus.connection.emit({"Ip4Connectivity": 3})

    assert reader.reads == [DEVICE_PATH]


def test_non_wifi_device_signals_wake_but_never_arm_the_timer() -> None:
    # A VPN (tun/WireGuard) or wired device is an NM Device too.
    bus, sched = FakeBus(), FakeScheduler()
    _, _, calls, _ = _subscribe_full(bus, sched, TypeReader({DEVICE_PATH: 29}))
    _activate(bus)
    bus.connection.emit({"Ip4Connectivity": 3})
    sched.run_idle()

    assert calls == [0.0]
    assert sched.timeouts == {}


def test_only_numbered_device_paths_are_accepted() -> None:
    params = ("org.freedesktop.NetworkManager.Device", {"Ip4Connectivity": 2}, [])
    base = "/org/freedesktop/NetworkManager/Devices/"

    assert parse_device_change(base + "12", params) == {"Ip4Connectivity": 2}
    for bad in (base, base + "x", base + "1/2", base + "1 ", base + "../Settings"):
        assert parse_device_change(bad, params) is None


def test_raising_signal_callback_is_logged_and_the_idle_ends(caplog) -> None:
    bus, sched = FakeBus(), FakeScheduler()
    signals = DbusNMConnectivitySignals(bus=bus, scheduler=sched, clock=sched.clock)

    def boom() -> None:
        raise RuntimeError("monitor dispatch failed")

    signals.subscribe(boom)
    ((_, run),) = sched.idles.items()

    with caplog.at_level(logging.WARNING, logger="gatepath.portal_monitor"):
        assert run() is False

    assert any("callback failed" in r.message for r in caplog.records)


def test_raising_timer_update_is_logged_and_still_triggers(caplog, monkeypatch) -> None:
    def boom(self, path, changed):  # type: ignore[no-untyped-def]
        raise RuntimeError("timer broke")

    monkeypatch.setattr(RecheckTimer, "note", boom)
    bus, sched = FakeBus(), FakeScheduler()
    _, _, calls, _ = _subscribe_full(bus, sched)

    with caplog.at_level(logging.WARNING, logger="gatepath.portal_monitor"):
        bus.connection.emit({"Ip4Connectivity": 2})
    sched.run_idle()

    assert any("timer update failed" in r.message for r in caplog.records)
    assert calls == [0.0]


def test_a_tick_after_a_signal_in_the_same_idle_does_not_demote_it() -> None:
    bus, sched = FakeBus(), FakeScheduler()
    _, _, calls, rechecks = _subscribe_full(bus, sched)
    _activate(bus)
    bus.connection.emit({"Ip4Connectivity": 3})
    sched.run_idle()
    calls.clear()
    ((_, tick, _),) = sched.timeouts.values()

    bus.proxy.StateChanged.fire(60)
    tick()
    sched.run_idle()

    assert calls == [0.0] and rechecks == []
