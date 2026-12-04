"""Bounded safety re-read for the NM trigger, driven by device property changes.

A missed NM signal must not strand the trigger, so while a Wi-Fi device is
ACTIVATED and its last reported ``Ip4Connectivity`` is not FULL, a re-read runs
every ``interval`` seconds. Bounds, all independent of NM's signal rate:

- a ``window`` per activation: anchored only when the device goes from not
  activated to ACTIVATED, or its active connection moves to a different
  non-``/`` path; a repeated ACTIVATED, the same path again, ``/`` or a
  connectivity change never extend it;
- at most ``per_device_max`` ticks per device and ``global_max`` ticks in total
  per rolling ``cap_window``, so re-association or VPN flapping (each of which
  re-anchors) is still capped;
- only Wi-Fi devices (``DeviceType`` 2, read once per device by the caller);
  an unknown type never arms;
- at most ``device_cap`` tracked devices; a device at ``State`` <= 30
  (DISCONNECTED, UNAVAILABLE, UNMANAGED, UNKNOWN) is dropped.

Stdlib only. Runs on the GLib main loop in production (scheduler injected).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional, Protocol

logger = logging.getLogger("gatepath.portal_monitor")

_CONNECTIVITY_FULL = 4
_DEVICE_STATE_ACTIVATED = 100
_DEVICE_STATE_FLOOR = 30  # DISCONNECTED and below: the device is gone for us
_DEVICE_TYPE_WIFI = 2
_WATCHED = frozenset({"Ip4Connectivity", "State", "ActiveConnection"})

RECHECK_INTERVAL_SECONDS = 20
RECHECK_WINDOW_SECONDS = 300.0
RECHECK_DEVICE_CAP = 64
RECHECK_PER_DEVICE_MAX = 30
RECHECK_GLOBAL_MAX = 60
RECHECK_CAP_WINDOW_SECONDS = 3600.0


def boottime_clock() -> float:
    """Seconds on ``CLOCK_BOOTTIME`` where available (Linux), else monotonic.

    BOOTTIME keeps counting while the machine is suspended, so the 5-minute
    window and the hourly caps age across a suspend instead of resuming where
    they stopped. Like ``mac_pin_clock`` (not imported: that module is the
    unwired Stage-2 MAC pin)."""
    if hasattr(time, "CLOCK_BOOTTIME") and hasattr(time, "clock_gettime"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.monotonic()


class TimeoutScheduler(Protocol):
    def timeout(self, seconds: int, fn: Callable[[], bool]) -> int: ...

    def remove(self, source_id: int) -> None: ...


class _DeviceWatch:
    __slots__ = ("activated", "connectivity", "deadline", "connection")

    def __init__(self) -> None:
        self.activated = False
        self.connectivity: Optional[int] = None
        self.deadline = 0.0
        self.connection: Optional[str] = None  # last non-"/" ActiveConnection


class RecheckTimer:
    """Runs *recheck* every ``interval`` s within the bounds in the module doc.

    Holds at most one main-loop source; :py:meth:`stop` removes it and nothing
    re-arms afterwards.
    """

    def __init__(
        self,
        recheck: Callable[[], None],
        scheduler: TimeoutScheduler,
        *,
        interval: int = RECHECK_INTERVAL_SECONDS,
        window: float = RECHECK_WINDOW_SECONDS,
        clock: Callable[[], float] = boottime_clock,
        device_cap: int = RECHECK_DEVICE_CAP,
        per_device_max: int = RECHECK_PER_DEVICE_MAX,
        global_max: int = RECHECK_GLOBAL_MAX,
        cap_window: float = RECHECK_CAP_WINDOW_SECONDS,
    ) -> None:
        self._recheck = recheck
        self._scheduler = scheduler
        self._interval = interval
        self._window = window
        self._clock = clock
        self._device_cap = device_cap
        self._per_device_max = per_device_max
        self._global_max = global_max
        self._cap_window = cap_window
        self._lock = threading.Lock()
        self._devices: dict[str, _DeviceWatch] = {}
        self._types: dict[str, int] = {}
        self._type_reads: set[str] = set()
        self._device_ticks: dict[str, tuple[float, ...]] = {}
        self._ticks: tuple[float, ...] = ()
        self._source: Optional[int] = None
        self._stopped = False

    @property
    def armed(self) -> bool:
        return self._source is not None

    @property
    def tracked(self) -> int:
        return len(self._devices)

    def note(self, path: str, changed: dict[str, Any]) -> None:
        """Record one device's changed properties; arm the timer if needed.

        Disarming is lazy: the next tick sees nothing pending and stops.
        """
        with self._lock:
            if self._stopped or not changed.keys() & _WATCHED:
                return
            state = changed.get("State")
            if isinstance(state, int) and state <= _DEVICE_STATE_FLOOR:
                self._devices.pop(path, None)
                return
            watch = self._devices.get(path)
            if watch is None:
                if len(self._devices) >= self._device_cap:
                    return
                watch = self._devices[path] = _DeviceWatch()
            now = self._clock()
            if isinstance(state, int):
                activated = state == _DEVICE_STATE_ACTIVATED
                if activated and not watch.activated:
                    watch.deadline = now + self._window
                watch.activated = activated
            connection = changed.get("ActiveConnection")
            if (
                isinstance(connection, str)
                and connection not in ("", "/")
                and connection != watch.connection
            ):
                watch.connection = connection
                watch.connectivity = None
                watch.deadline = now + self._window
            connectivity = changed.get("Ip4Connectivity")
            if isinstance(connectivity, int):
                watch.connectivity = connectivity
            self._arm_locked(now)

    def claim_type_read(self, path: str) -> bool:
        """True once per tracked device whose ``DeviceType`` is unknown and not
        already being read; the caller must then report via :py:meth:`note_type`."""
        with self._lock:
            if (
                self._stopped
                or path not in self._devices
                or path in self._types
                or path in self._type_reads
            ):
                return False
            self._type_reads.add(path)
            return True

    def note_type(self, path: str, device_type: Optional[int]) -> None:
        """Record a device's ``DeviceType``; ``None`` (read failed) allows a retry."""
        with self._lock:
            self._type_reads.discard(path)
            if self._stopped or not isinstance(device_type, int):
                return
            if path not in self._types and len(self._types) >= self._device_cap:
                self._types.pop(next(iter(self._types)))
            self._types[path] = device_type
            self._arm_locked(self._clock())

    def stop(self) -> None:
        """Remove the timer source. Idempotent; nothing re-arms afterwards."""
        with self._lock:
            self._stopped = True
            source, self._source = self._source, None
        if source is not None:
            try:
                self._scheduler.remove(source)
            except Exception as exc:  # noqa: BLE001
                logger.warning("NM re-read timer removal raised: %s", exc)

    def _arm_locked(self, now: float) -> None:
        if self._source is None and self._due_locked(now):
            self._source = self._scheduler.timeout(self._interval, self._tick)

    def _due_locked(self, now: float) -> list[str]:
        """Devices a tick would re-read now; empty when the global cap is hit."""
        horizon = now - self._cap_window
        if sum(1 for t in self._ticks if t > horizon) >= self._global_max:
            return []
        return [
            path
            for path, w in self._devices.items()
            if w.activated
            and w.connectivity != _CONNECTIVITY_FULL
            and now < w.deadline
            and self._types.get(path) == _DEVICE_TYPE_WIFI
            and sum(1 for t in self._device_ticks.get(path, ()) if t > horizon)
            < self._per_device_max
        ]

    def _tick(self) -> bool:
        with self._lock:
            now = self._clock()
            due = [] if self._stopped else self._due_locked(now)
            if not due:
                # Returning False destroys the source, so forget its id:
                # removing a dead id again would be a GLib-CRITICAL.
                self._source = None
                return False
            self._record_locked(due, now)
        try:
            self._recheck()
        except Exception as exc:  # noqa: BLE001 — runs from the main loop
            logger.warning("NM safety re-read failed: %s", exc)
        return True

    def _record_locked(self, due: list[str], now: float) -> None:
        horizon = now - self._cap_window
        self._ticks = tuple(t for t in self._ticks if t > horizon) + (now,)
        ticks = {
            path: kept
            for path, times in self._device_ticks.items()
            if (kept := tuple(t for t in times if t > horizon))
        }
        for path in due:
            ticks[path] = ticks.get(path, ()) + (now,)
        self._device_ticks = ticks
