"""Test helper: a fixed :py:class:`gatepath.mac_pin_clock.PinClock`."""

from typing import Optional

from gatepath.mac_pin_clock import PinClock

WALL_BASE = 1_700_000_000.0


def clock_at(boottime: float, wall: Optional[float] = None) -> PinClock:
    """Boot-time ``boottime``; the wall clock defaults to a plausible date."""
    wall_value = WALL_BASE + boottime if wall is None else wall
    return PinClock(boottime=lambda: boottime, wall=lambda: wall_value)
