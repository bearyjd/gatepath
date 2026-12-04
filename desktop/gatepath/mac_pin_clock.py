"""Stage 2 (NOT WIRED): the one clock source for MAC-pin timing.

Ages and deadlines use ``CLOCK_BOOTTIME``: monotonic (wall-clock steps from
NTP or the user do not move it) and it counts time spent suspended. It
restarts at zero each boot, so a stored boot-time value is only meaningful
together with the ``boot_id`` it was taken under; the journal stores both.
The wall clock is kept for display only. The session (deadlines) and
recovery (the pending window) must be given the SAME :py:class:`PinClock`.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class PinClock:
    boottime: Callable[[], float]
    wall: Callable[[], float]


def _boottime() -> float:
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def _wall() -> float:
    return time.time()


SYSTEM_CLOCK = PinClock(boottime=_boottime, wall=_wall)
