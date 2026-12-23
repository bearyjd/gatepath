"""End-to-end (headless) NM device-signal trigger: fake bus -> real
DbusNMConnectivitySignals -> real NMSignalMonitor -> real with_nm_portal_fallback
-> real NMRetriggerGate, on one manual clock.

The capture replay is a SYNTHETIC version of a real NetworkManager capture
(passive gdbus monitor): the manager state stayed at CONNECTED_SITE (60) while
the Wi-Fi device's ``Ip4Connectivity`` changed, with no manager
``StateChanged``. The probe always finds nothing (the VPN hides the portal).
"""

from __future__ import annotations

import threading
from typing import Callable, List, Optional

from gatepath.nm_retrigger_gate import NMRetriggerGate, NMTriggered
from gatepath.portal_monitor import (
    DbusNMConnectivitySignals,
    NMSignalMonitor,
    with_nm_portal_fallback,
)
from tests.nm_device_fakes import (
    ACTIVE_CONNECTION,
    IFACE,
    DeviceLookup,
    FakeBus,
    FakeScheduler,
)

CHECK_URL = "http://check.example/"


class _Rig:
    def __init__(
        self,
        bus: Optional[FakeBus] = None,
        on_offer: Optional[Callable[["_Rig", NMTriggered], None]] = None,
        wrap: Optional[Callable[[Callable[[], object]], Callable[[], object]]] = None,
        probe_url: Optional[str] = None,
        vpn: bool = True,
    ) -> None:
        self.sched = FakeScheduler()
        self.bus = bus or FakeBus()
        self.lookup = DeviceLookup()
        self.gate = NMRetriggerGate(clock=self.sched.clock)
        self.offers: List[float] = []
        self.opened: List[float] = []  # plain probe URLs (auto-open path)
        self._on_offer = on_offer
        probe = with_nm_portal_fallback(
            lambda: probe_url, self.lookup, CHECK_URL, self.gate, vpn_active=lambda: vpn,
            helper_reachable=lambda: True,
        )
        signals = DbusNMConnectivitySignals(
            bus=self.bus,
            scheduler=self.sched,
            clock=self.sched.clock,
            device_type_reader=lambda path, done: done(2),
        )
        self.monitor = NMSignalMonitor(signals, wrap(probe) if wrap else probe, self._detected)
        self.monitor.start()

    def _detected(self, item) -> None:  # type: ignore[no-untyped-def]
        if not isinstance(item, NMTriggered):
            self.opened.append(self.sched.now)
            return
        assert item.interface == IFACE
        self.offers.append(self.sched.now)
        if self._on_offer is not None:
            self._on_offer(self, item)

    def join(self) -> None:
        while True:  # also wait for a rerun the worker started
            worker = self.monitor._worker  # noqa: SLF001
            if worker is None:
                return
            assert worker._started.wait(timeout=5)  # noqa: SLF001 — published before start()
            worker.join(timeout=5)
            assert not worker.is_alive()
            if self.monitor._worker is worker:  # noqa: SLF001
                return

    def settle(self) -> None:
        self.sched.run_idle()
        self.join()

    def advance(self, seconds: float) -> None:
        self.sched.advance(seconds, on_fire=self.join)

    def device(self, connectivity: int) -> None:
        self.lookup.connectivity = connectivity
        self.bus.wire.emit({"Ip4Connectivity": connectivity})

    def activate(self) -> None:
        self.bus.proxy.StateChanged.fire(60)  # CONNECTED_SITE
        self.bus.wire.emit({"State": 100, "ActiveConnection": ACTIVE_CONNECTION})
        self.device(1)  # NONE right at activation


def test_capture_replay_device_only_portal_change_offers() -> None:
    rig = _Rig()
    rig.activate()
    rig.settle()
    assert rig.offers == [] and rig.lookup.reads == 1

    rig.advance(15)  # before the first safety re-read is due
    rig.device(2)  # NONE -> PORTAL; the manager stays at 60, no StateChanged
    rig.settle()

    assert rig.offers == [15.0]


def test_old_manager_only_subscription_never_wakes_for_that_sequence() -> None:
    # The device subscription cannot be made: exactly the pre-fix behaviour
    # (manager StateChanged only). The device's PORTAL change is never seen.
    rig = _Rig(bus=FakeBus(connection_error=RuntimeError("no device signals")))
    rig.activate()
    rig.settle()
    assert rig.lookup.reads == 1

    rig.advance(15)
    rig.device(2)
    rig.settle()
    rig.advance(600)

    assert rig.offers == []
    assert rig.lookup.reads == 1


def test_capture_limited_then_full_never_offers() -> None:
    rig = _Rig()
    rig.activate()
    rig.settle()
    rig.advance(55)
    rig.device(3)  # LIMITED, as in the capture
    rig.settle()
    rig.advance(56)
    rig.device(4)
    rig.bus.proxy.StateChanged.fire(70)
    rig.settle()
    rig.advance(600)

    assert rig.offers == []
    assert rig.sched.timeouts == {}


def test_change_that_landed_during_a_probe_is_caught_by_the_rerun() -> None:
    # The PORTAL signal arrives after the in-flight probe already read NM: the
    # monitor queues one full probe for when it finishes, which offers at once.
    release = threading.Event()
    entered = threading.Event()
    first = [True]

    def wrap(probe):  # type: ignore[no-untyped-def]
        def blocking():  # type: ignore[no-untyped-def]
            result = probe()
            if first[0]:
                first[0] = False
                entered.set()
                release.wait(timeout=5)
            return result

        return blocking

    rig = _Rig(wrap=wrap)
    rig.activate()
    rig.sched.run_idle()
    assert entered.wait(timeout=5)
    rig.device(2)
    rig.sched.run_idle()  # a probe is in flight: queued, not dropped
    release.set()
    rig.join()

    assert rig.offers == [0.0]


def test_safety_reread_catches_a_change_that_had_no_signal() -> None:
    rig = _Rig()
    rig.activate()
    rig.device(3)
    rig.settle()
    rig.lookup.connectivity = 2  # NM changed, but no signal was delivered
    assert rig.offers == []

    rig.advance(20)

    assert rig.offers == [20.0]


def test_rereads_without_an_offer_spend_no_budget() -> None:
    rig = _Rig()
    rig.activate()
    rig.device(3)
    rig.settle()

    rig.advance(400)

    assert rig.lookup.reads >= 14
    assert rig.offers == []
    assert rig.gate._attempts == ()  # noqa: SLF001


def test_rereads_while_an_offer_is_pending_add_no_offer_or_spend() -> None:
    rig = _Rig()
    rig.activate()
    rig.device(2)
    rig.settle()
    assert rig.offers == [0.0]

    rig.advance(400)  # offer never answered: still in flight

    assert rig.offers == [0.0]
    assert rig.gate._attempts == ()  # noqa: SLF001


def test_closing_the_window_without_login_is_not_reopened_by_rereads() -> None:
    # No VPN: the HTTP probe finds the portal, so the plain path auto-opens.
    # After the user closes the window (still captive), safety re-reads must
    # not reopen it; only a real NM signal may.
    rig = _Rig(probe_url="http://portal.example/login", vpn=False)
    rig.activate()
    rig.device(3)
    rig.settle()
    assert rig.opened == [0.0]

    rig.advance(600)
    assert rig.opened == [0.0]

    rig.device(2)
    rig.settle()
    assert rig.opened == [0.0, 600.0]


# ── flood: event volume rises, the gate still bounds OFFERS ──────────────


def _flood(rig: _Rig, pattern: Callable[[int], int], seconds: int = 7200) -> None:
    for step in range(seconds // 2):
        rig.advance(2)
        if step % 150 == 0:
            rig.bus.wire.emit({"State": 100, "ActiveConnection": ACTIVE_CONNECTION})
        for _ in range(3):  # a same-tick burst every 2 s
            rig.device(pattern(step))
        rig.bus.proxy.StateChanged.fire(60)
        rig.settle()


def _max_per_rolling_hour(times: List[float]) -> int:
    return max(sum(1 for u in times if t <= u < t + 3600) for t in times)


def _gaps(times: List[float]) -> List[float]:
    return [b - a for a, b in zip(times, times[1:])]


def test_flood_of_portal_signals_with_declines_is_bounded() -> None:
    rig = _Rig(on_offer=lambda r, item: r.gate.decline(item.offer_id))

    _flood(rig, lambda step: 2)

    assert rig.lookup.reads > 3000
    assert len(rig.offers) >= 2
    assert _max_per_rolling_hour(rig.offers) <= 3  # max_declines per hour
    assert min(_gaps(rig.offers)) >= 300  # decline cooldown


def test_flood_with_faked_full_and_opens_is_bounded_by_the_hourly_budget() -> None:
    # A network cycling FULL (12 s, long enough to re-arm) and PORTAL (8 s)
    # with every offer opened: re-arming works, but the 60 s cooldown and the
    # 4-per-hour budget still bound the offers.
    rig = _Rig(on_offer=lambda r, item: r.gate.consume(item.offer_id))

    _flood(rig, lambda step: 4 if step % 10 < 6 else 2)

    assert len(rig.offers) >= 5  # the budget, not the latch, is what binds
    assert _max_per_rolling_hour(rig.offers) <= 4
    assert min(_gaps(rig.offers)) >= 60


def test_flood_of_short_full_bursts_cannot_rearm() -> None:
    # FULL for two 2 s steps, then PORTAL: every FULL burst is shorter than the
    # gate's 5 s re-arm spacing, so an opened interface stays spent until the
    # 30-minute latch expiry, however many device signals arrive.
    rig = _Rig(on_offer=lambda r, item: r.gate.consume(item.offer_id))

    _flood(rig, lambda step: 4 if step % 3 < 2 else 2)

    assert len(rig.offers) >= 2
    assert min(_gaps(rig.offers)) >= 1800


def test_flood_of_portal_signals_with_opens_keeps_the_latch() -> None:
    rig = _Rig(on_offer=lambda r, item: r.gate.consume(item.offer_id))

    _flood(rig, lambda step: 2)

    assert _max_per_rolling_hour(rig.offers) <= 4
    # Never FULL: only the 30-minute latch expiry releases the interface.
    assert min(_gaps(rig.offers)) >= 1800


# ── a real signal must not be swallowed by a re-read in flight ───────────


def test_real_signal_during_an_in_flight_reread_is_not_swallowed() -> None:
    # Spot-check critic's repro: a safety re-read (NM offers only) is in
    # flight when the real PORTAL signal arrives. The in-flight guard used to
    # drop the signal and the re-read discarded the plain probe URL, so no
    # window ever opened (no VPN involved).
    gate, started, state = threading.Event(), threading.Event(), {"conn": 1}

    def probe():  # type: ignore[no-untyped-def]
        if not gate.is_set():
            started.set()
            gate.wait(5)
        return "http://portal.example/login" if state["conn"] == 2 else None

    gate.set()
    sched, bus = FakeScheduler(), FakeBus()
    signals = DbusNMConnectivitySignals(
        bus, scheduler=sched, clock=sched.clock, device_type_reader=lambda p, done: done(2)
    )
    detected: List[object] = []
    monitor = NMSignalMonitor(signals, probe, detected.append)
    monitor.start()

    def drain() -> None:
        while True:
            worker = monitor._worker  # noqa: SLF001
            if worker is None:
                return
            assert worker._started.wait(timeout=5)  # noqa: SLF001 — published before start()
            worker.join(5)
            if monitor._worker is worker:  # noqa: SLF001
                return

    sched.run_idle()
    drain()
    bus.wire.emit({"State": 100, "ActiveConnection": ACTIVE_CONNECTION})
    sched.run_idle()
    drain()
    bus.wire.emit({"Ip4Connectivity": 1})
    sched.run_idle()
    drain()
    gate.clear()
    sched.advance(20)  # tick: a re-read probe is now blocked in flight
    assert started.wait(2)
    state["conn"] = 2
    bus.wire.emit({"Ip4Connectivity": 2})  # the real signal
    sched.run_idle()
    gate.set()
    drain()

    assert detected == ["http://portal.example/login"]
