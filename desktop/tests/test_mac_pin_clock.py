"""Tests for gatepath.mac_pin_clock."""

import time

from gatepath.mac_pin_clock import SYSTEM_CLOCK


def test_system_clock_ages_on_clock_boottime() -> None:
    before = time.clock_gettime(time.CLOCK_BOOTTIME)
    value = SYSTEM_CLOCK.boottime()
    after = time.clock_gettime(time.CLOCK_BOOTTIME)
    assert before <= value <= after


def test_system_clock_wall_is_time_time() -> None:
    before = time.time()
    assert before <= SYSTEM_CLOCK.wall() <= time.time()


def test_system_boottime_ignores_monkeypatched_wall_clock(monkeypatch) -> None:
    monkeypatch.setattr(time, "time", lambda: 0.0)
    assert SYSTEM_CLOCK.boottime() > 0.0
