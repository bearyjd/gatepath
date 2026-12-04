"""The bounded NM safety re-read (RecheckTimer): window anchoring, hourly tick
caps, per-device state pruning, the Wi-Fi-only rule, and release. Manual clock.
"""

from __future__ import annotations

import logging
from typing import List

from gatepath.nm_recheck_timer import RecheckTimer
from tests.nm_device_fakes import ACTIVE_CONNECTION, DEVICE_PATH, FakeScheduler

WIFI = 2
ETHERNET = 1


def _path(n: int) -> str:
    return f"/org/freedesktop/NetworkManager/Devices/{n}"


def _timer(sched: FakeScheduler, calls: List[float], **kwargs) -> RecheckTimer:  # type: ignore[no-untyped-def]
    timer = RecheckTimer(lambda: calls.append(sched.now), sched, clock=sched.clock, **kwargs)
    timer.note_type(DEVICE_PATH, WIFI)
    return timer


# ── window ──────────────────────────────────────────────────────────────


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
    timer.note(DEVICE_PATH, {"State": 70})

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


def test_repeated_activated_state_does_not_extend_the_window() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 3})
    for _ in range(10):
        sched.advance(100)
        timer.note(DEVICE_PATH, {"State": 100})

    assert max(calls) < 300.0


def test_same_connection_path_does_not_extend_the_window() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "ActiveConnection": ACTIVE_CONNECTION})
    for _ in range(10):
        sched.advance(100)
        timer.note(DEVICE_PATH, {"ActiveConnection": ACTIVE_CONNECTION})

    assert max(calls) < 300.0


def test_connection_cleared_does_not_extend_the_window() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "ActiveConnection": ACTIVE_CONNECTION})
    sched.advance(250)
    timer.note(DEVICE_PATH, {"ActiveConnection": "/"})
    sched.advance(100)
    timer.note(DEVICE_PATH, {"ActiveConnection": ACTIVE_CONNECTION})  # same path again

    sched.advance(600)

    assert max(calls) < 300.0


def test_new_connection_after_full_arms_without_a_connectivity_update() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "ActiveConnection": ACTIVE_CONNECTION})
    timer.note(DEVICE_PATH, {"Ip4Connectivity": 4})
    sched.advance(30)  # the first tick sees FULL and stops
    assert not timer.armed and calls == []

    timer.note(DEVICE_PATH, {"ActiveConnection": ACTIVE_CONNECTION + "1"})

    assert timer.armed


def test_reactivation_opens_a_fresh_bounded_window() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 3})
    sched.advance(1000)
    timer.note(DEVICE_PATH, {"ActiveConnection": ACTIVE_CONNECTION})

    sched.advance(1000)

    assert len(calls) == 28  # two windows of 14 ticks
    assert sched.timeouts == {}


# ── hourly caps ─────────────────────────────────────────────────────────


def _reassociate(timer: RecheckTimer, path: str, n: int) -> None:
    timer.note(path, {"State": 30})
    timer.note(path, {"State": 100, "ActiveConnection": f"{ACTIVE_CONNECTION}{n}"})
    timer.note(path, {"Ip4Connectivity": 3})


def test_reassociation_flapping_is_capped_per_device_per_hour() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    for n in range(18):  # re-associate every 200 s for an hour
        _reassociate(timer, DEVICE_PATH, n)
        sched.advance(200)

    assert len(calls) <= 30


def test_global_cap_bounds_ticks_across_devices() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls, per_device_max=1000)
    for n in range(4):
        timer.note_type(_path(n), WIFI)
    for step in range(36):  # devices take turns re-associating, 100 s apart
        _reassociate(timer, _path(step % 4), step)
        sched.advance(100)

    assert len(calls) <= 60


def test_caps_age_out_after_an_hour() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls, per_device_max=3)
    _reassociate(timer, DEVICE_PATH, 0)
    sched.advance(300)
    assert len(calls) == 3

    sched.advance(3600)
    _reassociate(timer, DEVICE_PATH, 1)
    sched.advance(300)

    assert len(calls) == 6


# ── per-device state ────────────────────────────────────────────────────


def test_disconnected_device_is_pruned_and_disarms() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 3})

    timer.note(DEVICE_PATH, {"State": 30})
    sched.advance(100)

    assert timer.tracked == 0
    assert calls == []


def test_tracked_devices_are_capped_at_64() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    for n in range(100):
        timer.note(_path(n), {"State": 100})

    assert timer.tracked == 64


def test_non_wifi_device_never_arms() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note_type(_path(3), ETHERNET)

    timer.note(_path(3), {"State": 100, "Ip4Connectivity": 3})

    assert not timer.armed


def test_unknown_type_never_arms_and_a_later_wifi_type_does() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(_path(3), {"State": 100, "Ip4Connectivity": 3})
    timer.note_type(_path(3), None)
    assert not timer.armed

    timer.note_type(_path(3), WIFI)

    assert timer.armed


def test_type_read_is_claimed_once_per_device_and_retried_after_failure() -> None:
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(_path(3), {"State": 100})

    assert timer.claim_type_read(_path(3)) is True
    assert timer.claim_type_read(_path(3)) is False
    timer.note_type(_path(3), None)  # the read failed
    assert timer.claim_type_read(_path(3)) is True
    timer.note_type(_path(3), WIFI)
    assert timer.claim_type_read(_path(3)) is False
    assert timer.claim_type_read(DEVICE_PATH) is False  # already known
    assert timer.claim_type_read(_path(9)) is False  # not tracked


# ── release and failure ─────────────────────────────────────────────────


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
    sched, calls = FakeScheduler(), []
    timer = _timer(sched, calls)
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 3})
    ((_, fn, _),) = sched.timeouts.values()
    timer.stop()

    assert fn() is False
    assert calls == []


def test_raising_recheck_is_logged_and_the_timer_keeps_running(caplog) -> None:
    sched = FakeScheduler()

    def boom() -> None:
        raise RuntimeError("probe dispatch failed")

    timer = RecheckTimer(boom, sched, clock=sched.clock)
    timer.note_type(DEVICE_PATH, WIFI)
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 3})
    ((_, fn, _),) = sched.timeouts.values()

    with caplog.at_level(logging.WARNING, logger="gatepath.portal_monitor"):
        assert fn() is True

    assert any("re-read failed" in r.message for r in caplog.records)


# ── clock ───────────────────────────────────────────────────────────────


def test_clock_uses_boottime_when_the_platform_has_it(monkeypatch) -> None:
    import gatepath.nm_recheck_timer as mod

    seen = []
    monkeypatch.setattr(mod.time, "CLOCK_BOOTTIME", 77, raising=False)
    monkeypatch.setattr(mod.time, "clock_gettime", lambda cid: seen.append(cid) or 1234.5)

    assert mod.boottime_clock() == 1234.5
    assert seen == [77]


def test_clock_falls_back_to_monotonic_without_boottime(monkeypatch) -> None:
    import gatepath.nm_recheck_timer as mod

    monkeypatch.delattr(mod.time, "CLOCK_BOOTTIME", raising=False)
    monkeypatch.setattr(mod.time, "monotonic", lambda: 42.0)

    assert mod.boottime_clock() == 42.0


def test_timer_and_signals_default_to_the_boottime_clock() -> None:
    import inspect

    import gatepath.nm_recheck_timer as mod
    from gatepath.nm_device_signals import DbusNMConnectivitySignals

    for fn in (mod.RecheckTimer.__init__, DbusNMConnectivitySignals.__init__):
        assert inspect.signature(fn).parameters["clock"].default is mod.boottime_clock


def test_time_suspended_counts_toward_the_window() -> None:
    # Injected clock: a 10-minute suspend right after activation. GLib's
    # timeout fires 20 s of loop time later, but the clock (BOOTTIME in
    # production) says 620 s: the window is over, so no re-read runs.
    sched, calls, now = FakeScheduler(), [], [0.0]
    timer = RecheckTimer(lambda: calls.append(now[0]), sched, clock=lambda: now[0])
    timer.note_type(DEVICE_PATH, WIFI)
    timer.note(DEVICE_PATH, {"State": 100, "Ip4Connectivity": 3})
    now[0] = 620.0

    sched.advance(20)

    assert calls == [] and not timer.armed
