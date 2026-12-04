"""Unit tests for NMSignalMonitor — event-driven captive-portal detection.

Fully headless: no dasbus, no gi, no network. A fake NMConnectivitySignals
records the subscribed callback and lets the test fire it; a fake probe_fn
returns a portal URL (or None), and worker-thread completion is awaited
deterministically via threading.Events — never sleeps.
"""

from __future__ import annotations

import threading
from typing import Callable, List, Optional

from gatepath.portal_monitor import (
    Monitor,
    NMConnectivitySignals,
    NMSignalMonitor,
    Subscription,
    start_nm_monitor,
)


class FakeSubscription:
    """Records unsubscribe() and detaches itself from the fake signals."""

    def __init__(self, signals: "FakeNMConnectivitySignals") -> None:
        self._signals = signals
        self.unsubscribed = False

    def unsubscribe(self) -> None:
        self.unsubscribed = True
        self._signals._active_callback = None


class FakeNMConnectivitySignals(NMConnectivitySignals):
    """Records the subscribed callback and lets tests fire it manually."""

    def __init__(self) -> None:
        self._active_callback: Optional[Callable[[], None]] = None
        self.recheck: Optional[Callable[[], None]] = None
        self.subscribe_count = 0
        self.last_subscription: Optional[FakeSubscription] = None

    def subscribe(
        self, callback: Callable[[], None], recheck: Optional[Callable[[], None]] = None
    ) -> Subscription:
        self._active_callback = callback
        self.recheck = recheck
        self.subscribe_count += 1
        self.last_subscription = FakeSubscription(self)
        return self.last_subscription

    def fire(self) -> None:
        """Invoke the subscribed callback synchronously (mimics a signal)."""
        if self._active_callback is not None:
            self._active_callback()


class BlockingProbe:
    """A probe_fn that blocks inside the call until its gate is released.

    Lets a test observe a probe *in flight* and assert on debounce without
    sleeps. Records how many times it was entered.
    """

    def __init__(self, url: Optional[str]) -> None:
        self._url = url
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.calls = 0
        self._lock = threading.Lock()

    def __call__(self) -> Optional[str]:
        with self._lock:
            self.calls += 1
        self.entered.set()
        self.gate.wait()
        return self._url


def _join_worker(monitor: NMSignalMonitor) -> None:
    """Deterministically wait for the worker, and any rerun it started, to finish."""
    while True:
        worker = monitor._worker  # noqa: SLF001 — test owns the fake's internals
        if worker is None:
            return
        # _spawn publishes a worker before start(); a rerun read mid-spawn is
        # not started yet, and join() on it raises instead of waiting.
        assert worker._started.wait(timeout=5)  # noqa: SLF001
        worker.join(timeout=5)
        assert not worker.is_alive()
        if monitor._worker is worker:  # noqa: SLF001 — no rerun was started
            return


def test_signal_fires_and_probe_returns_url_detects_once() -> None:
    signals = FakeNMConnectivitySignals()
    detected: List[str] = []

    monitor = NMSignalMonitor(
        signals=signals,
        probe_fn=lambda: "http://portal.example/login",
        on_portal_detected=detected.append,
    )
    monitor.start()
    signals.fire()
    _join_worker(monitor)

    assert detected == ["http://portal.example/login"]


def test_signal_fires_and_probe_returns_none_does_not_detect() -> None:
    signals = FakeNMConnectivitySignals()
    detected: List[str] = []

    monitor = NMSignalMonitor(
        signals=signals,
        probe_fn=lambda: None,
        on_portal_detected=detected.append,
    )
    monitor.start()
    signals.fire()
    _join_worker(monitor)

    assert detected == []


def test_debounce_coalesces_rapid_signals_into_one_probe() -> None:
    signals = FakeNMConnectivitySignals()
    detected: List[str] = []
    probe = BlockingProbe("http://portal.example/login")

    monitor = NMSignalMonitor(
        signals=signals,
        probe_fn=probe,
        on_portal_detected=detected.append,
    )
    monitor.start()

    # First signal spawns a worker that enters the probe and blocks.
    signals.fire()
    assert probe.entered.wait(timeout=5)
    first_worker = monitor._worker  # noqa: SLF001

    # Second signal while the probe is in flight must be debounced — no new
    # worker, no second probe entry.
    signals.fire()
    assert monitor._worker is first_worker  # noqa: SLF001
    assert probe.calls == 1

    # Release the in-flight probe. The signal that arrived meanwhile is not
    # lost: exactly one full probe follows (the first may have read NM before
    # the change). Further signals during that window would still be one.
    probe.gate.set()
    _join_worker(monitor)
    assert probe.calls == 2
    assert detected == [
        "http://portal.example/login",
        "http://portal.example/login",
    ]

    # A later signal (after completion) probes again, once.
    signals.fire()
    _join_worker(monitor)
    assert probe.calls == 3


def test_probe_exception_clears_in_flight_and_does_not_detect() -> None:
    signals = FakeNMConnectivitySignals()
    detected: List[str] = []
    calls: List[int] = []

    def raising_probe() -> Optional[str]:
        calls.append(1)
        raise RuntimeError("probe boom")

    monitor = NMSignalMonitor(
        signals=signals,
        probe_fn=raising_probe,
        on_portal_detected=detected.append,
    )
    monitor.start()

    # First signal: probe raises, worker swallows it, in-flight is cleared.
    signals.fire()
    _join_worker(monitor)
    assert detected == []
    assert len(calls) == 1

    # A subsequent signal still probes (flag was cleared in the finally).
    signals.fire()
    _join_worker(monitor)
    assert detected == []
    assert len(calls) == 2


def test_stop_unsubscribes() -> None:
    signals = FakeNMConnectivitySignals()
    monitor = NMSignalMonitor(
        signals=signals,
        probe_fn=lambda: None,
        on_portal_detected=lambda _url: None,
    )
    monitor.start()
    subscription = signals.last_subscription
    assert subscription is not None
    assert not subscription.unsubscribed

    monitor.stop()
    assert subscription.unsubscribed
    # Idempotent: a second stop is safe.
    monitor.stop()


def test_start_twice_does_not_double_subscribe() -> None:
    signals = FakeNMConnectivitySignals()
    monitor = NMSignalMonitor(
        signals=signals,
        probe_fn=lambda: None,
        on_portal_detected=lambda _url: None,
    )
    monitor.start()
    monitor.start()
    assert signals.subscribe_count == 1


# ── start_nm_monitor path selection ─────────────────────────────────────


def test_start_nm_monitor_uses_signal_path_when_factory_succeeds() -> None:
    signals = FakeNMConnectivitySignals()

    monitor = start_nm_monitor(
        lambda _url: None,
        signals_factory=lambda: signals,
    )

    try:
        assert isinstance(monitor, NMSignalMonitor)
        # Started: the fake recorded exactly one subscription.
        assert signals.subscribe_count == 1
    finally:
        monitor.stop()


def test_start_nm_monitor_falls_back_to_polling_when_factory_raises() -> None:
    def raising_factory() -> NMConnectivitySignals:
        raise RuntimeError("no dasbus / no bus / no NM")

    monitor = start_nm_monitor(
        lambda _url: None,
        signals_factory=raising_factory,
    )

    try:
        assert isinstance(monitor, Monitor)
        # Started: the polling thread is alive.
        assert monitor._thread is not None  # noqa: SLF001
        assert monitor._thread.is_alive()  # noqa: SLF001
    finally:
        monitor.stop()


def test_start_nm_monitor_public_two_arg_form_still_works() -> None:
    signals = FakeNMConnectivitySignals()

    # 2-arg positional/kw form (as app.py calls it) plus the injected factory.
    monitor = start_nm_monitor(
        lambda _url: None,
        probe_url="http://probe.example/generate_204",
        signals_factory=lambda: signals,
    )

    try:
        assert isinstance(monitor, NMSignalMonitor)
        assert signals.subscribe_count == 1
    finally:
        monitor.stop()


def test_recheck_routes_an_nm_offer_but_drops_a_plain_probe_url() -> None:
    # A safety re-read must never auto-open a plain probe URL: a user who
    # closed the window without signing in would get it back every 20 s.
    from gatepath.portal_monitor import NMTriggered

    results: List[object] = ["http://portal.example/login", NMTriggered("http://c/", 1, "wlp-synth0")]
    signals = FakeNMConnectivitySignals()
    detected: List[object] = []
    monitor = NMSignalMonitor(signals, lambda: results.pop(0), detected.append)
    monitor.start()
    assert signals.recheck is not None

    signals.recheck()
    _join_worker(monitor)
    signals.recheck()
    _join_worker(monitor)

    assert detected == [NMTriggered("http://c/", 1, "wlp-synth0")]


def test_recheck_shares_the_in_flight_debounce() -> None:
    signals = FakeNMConnectivitySignals()
    probe = BlockingProbe(None)
    monitor = NMSignalMonitor(signals, probe, lambda _u: None)
    monitor.start()

    signals.fire()
    assert probe.entered.wait(timeout=5)
    signals.recheck()
    probe.gate.set()
    _join_worker(monitor)

    assert probe.calls == 1


# ── signals arriving while a probe is in flight ─────────────────────────


class _GatedProbe:
    """First call blocks until released; every call returns ``url``."""

    def __init__(self, url: Optional[str]) -> None:
        self.url = url
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def __call__(self) -> Optional[str]:
        self.calls += 1
        if self.calls == 1:
            self.entered.set()
            self.release.wait(5)
        return self.url


def _monitor(probe: _GatedProbe):  # type: ignore[no-untyped-def]
    signals = FakeNMConnectivitySignals()
    detected: List[object] = []
    monitor = NMSignalMonitor(signals, probe, detected.append)
    monitor.start()
    return signals, monitor, detected


def test_signal_during_a_reread_runs_one_full_probe_afterwards() -> None:
    probe = _GatedProbe("http://portal.example/login")
    signals, monitor, detected = _monitor(probe)

    signals.recheck()  # re-read in flight: drops plain URLs
    assert probe.entered.wait(5)
    signals.fire()
    probe.release.set()
    _join_worker(monitor)

    assert probe.calls == 2
    assert detected == ["http://portal.example/login"]


def test_two_signals_during_a_reread_rerun_once() -> None:
    probe = _GatedProbe("http://portal.example/login")
    signals, monitor, detected = _monitor(probe)

    signals.recheck()
    assert probe.entered.wait(5)
    signals.fire()
    signals.fire()
    probe.release.set()
    _join_worker(monitor)

    assert probe.calls == 2
    assert detected == ["http://portal.example/login"]


def test_signal_during_a_signal_probe_reruns_once() -> None:
    # The probe in flight may have read NM before the change: the signal must
    # not be lost either (this predates the re-read; it was lossy too).
    probe = _GatedProbe(None)
    signals, monitor, _ = _monitor(probe)

    signals.fire()
    assert probe.entered.wait(5)
    signals.fire()
    signals.fire()
    probe.release.set()
    _join_worker(monitor)

    assert probe.calls == 2


def test_recheck_during_a_probe_does_not_rerun() -> None:
    probe = _GatedProbe(None)
    signals, monitor, _ = _monitor(probe)

    signals.fire()
    assert probe.entered.wait(5)
    signals.recheck()
    probe.release.set()
    _join_worker(monitor)

    assert probe.calls == 1


def test_stop_during_an_in_flight_reread_leaves_no_rerun() -> None:
    probe = _GatedProbe("http://portal.example/login")
    signals, monitor, detected = _monitor(probe)

    signals.recheck()
    assert probe.entered.wait(5)
    signals.fire()
    monitor.stop()
    probe.release.set()
    _join_worker(monitor)

    assert probe.calls == 1
    assert detected == []


def test_signal_delivered_late_after_stop_leaves_no_rerun() -> None:
    probe = _GatedProbe(None)
    signals, monitor, _ = _monitor(probe)

    signals.recheck()
    assert probe.entered.wait(5)
    monitor.stop()
    monitor._on_connectivity_change()  # noqa: SLF001 — dispatched before unsubscribe landed
    probe.release.set()
    _join_worker(monitor)

    assert probe.calls == 1


def test_restart_during_an_in_flight_probe_drops_the_old_rerun() -> None:
    probe = _GatedProbe(None)
    signals, monitor, _ = _monitor(probe)

    signals.recheck()
    assert probe.entered.wait(5)
    signals.fire()  # queued for the old subscription
    monitor.stop()
    monitor.start()
    probe.release.set()
    _join_worker(monitor)

    assert probe.calls == 1


# ── stop() racing the worker ────────────────────────────────────────────


class _PausingLock:
    """Wraps the monitor's lock: the probe worker pauses right after the
    release that cleared the queued rerun flag (the end of its ``finally``),
    so a test can call stop() in exactly that gap. Spot-check critic's repro."""

    def __init__(self, monitor: NMSignalMonitor) -> None:
        self._lock = threading.Lock()
        self._monitor = monitor
        self.paused = threading.Event()
        self.resume = threading.Event()
        self.armed = False

    def __enter__(self) -> None:
        self._lock.acquire()

    def __exit__(self, *exc: object) -> None:
        self._lock.release()
        if (
            self.armed
            and threading.current_thread().name == "gatepath-nm-probe"
            and not self._monitor._rerun_signal  # noqa: SLF001
            and not self.paused.is_set()
        ):
            self.paused.set()
            self.resume.wait(5)


def test_stop_in_the_gap_before_a_queued_rerun_starts_nothing() -> None:
    probe = _GatedProbe("http://portal.example/login")
    signals = FakeNMConnectivitySignals()
    detected: List[object] = []
    monitor = NMSignalMonitor(signals, probe, detected.append)
    lock = _PausingLock(monitor)
    monitor._lock = lock  # type: ignore[assignment]  # noqa: SLF001
    monitor.start()

    signals.fire()
    assert probe.entered.wait(5)
    signals.fire()  # queues a rerun
    lock.armed = True
    probe.release.set()
    assert lock.paused.wait(5)
    monitor.stop()
    detections_before_stop = len(detected)
    calls_at_stop = probe.calls
    lock.resume.set()
    _join_worker(monitor)

    assert probe.calls == calls_at_stop  # no probe started after stop()
    assert len(detected) == detections_before_stop  # nothing delivered after stop()


def test_result_of_a_probe_in_flight_at_stop_is_dropped() -> None:
    probe = _GatedProbe("http://portal.example/login")
    signals, monitor, detected = _monitor(probe)

    signals.fire()
    assert probe.entered.wait(5)
    monitor.stop()
    probe.release.set()
    _join_worker(monitor)

    assert detected == []


def test_restart_delivers_again() -> None:
    probe = _GatedProbe(None)
    probe.calls = 1  # skip the gated first call
    probe.url = "http://portal.example/login"
    signals, monitor, detected = _monitor(probe)
    monitor.stop()
    monitor.start()

    signals.fire()
    _join_worker(monitor)

    assert detected == ["http://portal.example/login"]


def test_late_signal_after_stop_starts_no_probe() -> None:
    probe = _GatedProbe(None)
    probe.calls = 1  # no gating
    signals, monitor, _ = _monitor(probe)
    monitor.stop()

    monitor._on_connectivity_change()  # noqa: SLF001 — dispatched before unsubscribe landed

    assert monitor._worker is None  # noqa: SLF001
    assert probe.calls == 1


def test_a_signal_in_the_gap_cannot_take_the_claimed_rerun_slot() -> None:
    probe = _GatedProbe(None)
    signals = FakeNMConnectivitySignals()
    monitor = NMSignalMonitor(signals, probe, lambda _u: None)
    lock = _PausingLock(monitor)
    monitor._lock = lock  # type: ignore[assignment]  # noqa: SLF001
    monitor.start()

    signals.fire()
    assert probe.entered.wait(5)
    signals.fire()  # queues a rerun
    lock.armed = True
    probe.release.set()
    assert lock.paused.wait(5)
    paused = monitor._worker  # noqa: SLF001
    signals.fire()  # lands between the claim and the spawn
    newer = monitor._worker  # noqa: SLF001
    if newer is not paused and newer is not None:
        newer.join(5)
    calls_in_gap = probe.calls
    lock.resume.set()
    _join_worker(monitor)

    assert calls_in_gap == 1  # no second, concurrent probe started
