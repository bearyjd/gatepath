"""Device-level NM signal wiring: subscription, coalescing, the bounded safety
re-read, and release. Headless: fake bus, fake Gio connection, manual clock.
"""

from __future__ import annotations

import logging
import sys
from typing import List

from gatepath.nm_device_signals import RecheckTimer, parse_device_change
from gatepath.portal_monitor import DbusNMConnectivitySignals
from tests.nm_device_fakes import (
    ACTIVE_CONNECTION,
    DEVICE_PATH,
    FakeBus,
    FakeScheduler,
)


def _subscribe(bus: FakeBus, sched: FakeScheduler):  # type: ignore[no-untyped-def]
    calls: List[float] = []
    signals = DbusNMConnectivitySignals(bus=bus, scheduler=sched, clock=sched.clock)
    sub = signals.subscribe(lambda: calls.append(sched.now))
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


# ── safety re-read timer ────────────────────────────────────────────────


def _timer(sched: FakeScheduler, calls: List[float]) -> RecheckTimer:
    return RecheckTimer(lambda: calls.append(sched.now), sched, clock=sched.clock)


def test_timer_rereads_every_20s_and_stops_after_the_window() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 3})

    sched.advance(1000)

    assert calls == [float(t) for t in range(20, 300, 20)]
    assert not timer.armed and sched.timeouts == {}


def test_timer_not_armed_without_activation() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"Ip4Connectivity": 2})

    assert not timer.armed and sched.timeouts == {}


def test_timer_stops_once_the_device_reads_full() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 1})
    sched.advance(45)
    timer.note(DEVICE_PATH, {"Ip4Connectivity": 4})

    sched.advance(200)

    assert calls == [20.0, 40.0]
    assert not timer.armed and sched.timeouts == {}


def test_timer_stops_when_the_device_leaves_activated() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 2})
    sched.advance(25)
    timer.note(DEVICE_PATH, {"State": 30})

    sched.advance(200)

    assert calls == [20.0]
    assert not timer.armed


def test_connectivity_flapping_does_not_extend_the_window() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 1})
    for step in range(60):  # 600 s of PORTAL/LIMITED flaps
        timer.note(DEVICE_PATH, {"Ip4Connectivity": 2 if step % 2 else 3})
        sched.advance(10)

    assert max(calls) < 300.0
    assert not timer.armed and sched.timeouts == {}


def test_reactivation_opens_a_fresh_bounded_window() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 3})
    sched.advance(1000)
    timer.note(DEVICE_PATH, {"ActiveConnection": ACTIVE_CONNECTION})

    sched.advance(1000)

    assert len(calls) == 28  # two windows of 14 ticks
    assert sched.timeouts == {}


def test_timer_holds_a_single_source() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    for _ in range(50):
        timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 3})

    assert len(sched.timeouts) == 1


def test_stopped_timer_never_rearms_or_fires() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 3})
    timer.stop()
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 3})
    assert not timer.armed
    timer.stop()

    sched.advance(600)

    assert calls == [] and sched.timeouts == {} and sched.bad_removes == []


def test_tick_after_stop_returns_false() -> None:
    # A tick already dispatched by the main loop when stop() runs.
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 3})
    ((_, fn, _),) = sched.timeouts.values()
    timer.stop()

    assert fn() is False
    assert calls == []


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
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, changed)
    assert timer.armed
