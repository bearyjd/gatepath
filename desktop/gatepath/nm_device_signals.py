"""NetworkManager connectivity-change signals for the event-driven monitor.

Stdlib only at import time; dasbus and GLib are imported lazily, and only when
no bus or scheduler is injected. Re-exported by ``portal_monitor``.

Two sources feed one zero-argument callback:

- the manager's ``StateChanged`` (global NMState), and
- ``org.freedesktop.DBus.Properties.PropertiesChanged`` for interface
  ``org.freedesktop.NetworkManager.Device`` on any device object. A real NM
  capture showed a device's ``Ip4Connectivity`` going to LIMITED with the
  manager state staying at CONNECTED_SITE (60) and no manager ``StateChanged``,
  so the manager signal alone can miss a device-only connectivity change.

Each signal is only a *trigger*: ``NMSignalMonitor`` re-probes and the NM
retrigger gate decides. Bursts are coalesced into one callback per main-loop
idle, and a bounded safety re-read covers a missed signal: while a device that
activated in the last ``window`` seconds is ACTIVATED and its last reported
``Ip4Connectivity`` is not FULL, the callback also runs every ``interval``
seconds. The window is anchored only on activation or a connection change, so
connectivity flapping cannot extend it.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional, Protocol

# Same logger name as portal_monitor (as nm_retrigger_gate does), so log
# filters and caplog assertions keep matching after the extraction.
logger = logging.getLogger("gatepath.portal_monitor")

NM_BUS_NAME = "org.freedesktop.NetworkManager"
NM_OBJECT_PATH = "/org/freedesktop/NetworkManager"
NM_DEVICE_INTERFACE = "org.freedesktop.NetworkManager.Device"
NM_DEVICES_PREFIX = "/org/freedesktop/NetworkManager/Devices/"
DBUS_PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"

_CONNECTIVITY_FULL = 4
_DEVICE_STATE_ACTIVATED = 100

# Safety re-read cadence and bound (seconds).
RECHECK_INTERVAL_SECONDS = 20
RECHECK_WINDOW_SECONDS = 300.0
_WATCHED = frozenset({"Ip4Connectivity", "State", "ActiveConnection"})


class Subscription(Protocol):
    def unsubscribe(self) -> None: ...


class Scheduler(Protocol):
    """Main-loop timer surface (GLib in production, a fake in tests).

    ``timeout`` runs *fn* every *seconds* until it returns False; ``idle``
    runs *fn* once on the next idle. Both return a source id for ``remove``.
    """

    def timeout(self, seconds: int, fn: Callable[[], bool]) -> int: ...

    def idle(self, fn: Callable[[], bool]) -> int: ...

    def remove(self, source_id: int) -> None: ...


class GLibScheduler:
    """:py:class:`Scheduler` on the default GLib main context (lazy import)."""

    def timeout(self, seconds: int, fn: Callable[[], bool]) -> int:
        from gi.repository import GLib  # noqa: PLC0415

        return GLib.timeout_add_seconds(seconds, fn)

    def idle(self, fn: Callable[[], bool]) -> int:
        from gi.repository import GLib  # noqa: PLC0415

        return GLib.idle_add(fn)

    def remove(self, source_id: int) -> None:
        from gi.repository import GLib  # noqa: PLC0415

        GLib.source_remove(source_id)


def parse_device_change(path: object, parameters: object) -> Optional[dict[str, Any]]:
    """The changed-properties dict of a Device ``PropertiesChanged``, or None.

    *parameters* is a GLib variant (``unpack()``-able) or an already-unpacked
    ``(interface, changed, invalidated)`` tuple. Anything malformed, from a
    non-device path, or for another interface is None. Never raises.
    """
    try:
        if not isinstance(path, str) or not path.startswith(NM_DEVICES_PREFIX):
            return None
        unpacked = parameters.unpack() if hasattr(parameters, "unpack") else parameters
        if not isinstance(unpacked, tuple) or len(unpacked) < 2:
            return None
        interface, changed = unpacked[0], unpacked[1]
        if interface != NM_DEVICE_INTERFACE or not isinstance(changed, dict):
            return None
        return changed
    except Exception:  # noqa: BLE001 — a signal handler must never raise
        return None


def is_relevant(changed: dict[str, Any]) -> bool:
    """A change that can make a captive reading valid or different."""
    return (
        "Ip4Connectivity" in changed
        or "ActiveConnection" in changed
        or changed.get("State") == _DEVICE_STATE_ACTIVATED
    )


class _DeviceWatch:
    """Per-device state for the safety re-read: (activated, connectivity, deadline)."""

    __slots__ = ("activated", "connectivity", "deadline")

    def __init__(self) -> None:
        self.activated = False
        self.connectivity: Optional[int] = None
        self.deadline = 0.0


class RecheckTimer:
    """Bounded safety re-read, driven by device property changes.

    Runs *callback* every ``interval`` seconds while some device is ACTIVATED,
    its last reported ``Ip4Connectivity`` is not FULL, and it activated (or
    changed connection) less than ``window`` seconds ago. Holds at most one
    main-loop source; :py:meth:`stop` removes it and nothing re-arms after.
    """

    def __init__(
        self,
        callback: Callable[[], None],
        scheduler: Scheduler,
        *,
        interval: int = RECHECK_INTERVAL_SECONDS,
        window: float = RECHECK_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._callback = callback
        self._scheduler = scheduler
        self._interval = interval
        self._window = window
        self._clock = clock
        self._lock = threading.Lock()
        self._devices: dict[str, _DeviceWatch] = {}
        self._source: Optional[int] = None
        self._stopped = False

    def note(self, path: str, changed: dict[str, Any]) -> None:
        """Record one device's changed properties; arm the timer if needed.

        Disarming is lazy: the next tick sees nothing pending and stops.
        """
        with self._lock:
            if self._stopped or not changed.keys() & _WATCHED:
                return
            watch = self._devices.setdefault(path, _DeviceWatch())
            now = self._clock()
            state = changed.get("State")
            if isinstance(state, int):
                watch.activated = state == _DEVICE_STATE_ACTIVATED
                if watch.activated:
                    watch.deadline = now + self._window
            connection = changed.get("ActiveConnection")
            if isinstance(connection, str) and connection not in ("", "/"):
                watch.connectivity = None
                watch.deadline = now + self._window
            connectivity = changed.get("Ip4Connectivity")
            if isinstance(connectivity, int):
                watch.connectivity = connectivity
            if self._pending(now) and self._source is None:
                self._source = self._scheduler.timeout(self._interval, self._tick)

    def stop(self) -> None:
        """Remove the timer source. Idempotent; nothing re-arms afterwards."""
        with self._lock:
            self._stopped = True
            source, self._source = self._source, None
            self._devices = {}
        if source is not None:
            self._remove(source)

    @property
    def armed(self) -> bool:
        return self._source is not None

    def _pending(self, now: float) -> bool:
        return any(
            w.activated and w.connectivity != _CONNECTIVITY_FULL and now < w.deadline
            for w in self._devices.values()
        )

    def _tick(self) -> bool:
        with self._lock:
            if self._stopped or not self._pending(self._clock()):
                # Returning False destroys the source, so forget its id:
                # removing a dead id again would be a GLib-CRITICAL.
                self._source = None
                return False
        try:
            self._callback()
        except Exception as exc:  # noqa: BLE001 — runs from the main loop
            logger.warning("NM safety re-read failed: %s", exc)
        return True

    def _remove(self, source: int) -> None:
        try:
            self._scheduler.remove(source)
        except Exception as exc:  # noqa: BLE001
            logger.warning("NM re-read timer removal raised: %s", exc)


class _Coalescer:
    """Collapses a burst of triggers into one callback on the next idle."""

    def __init__(self, callback: Callable[[], None], scheduler: Scheduler) -> None:
        self._callback = callback
        self._scheduler = scheduler
        self._lock = threading.Lock()
        self._source: Optional[int] = None
        self._stopped = False

    def trigger(self) -> None:
        with self._lock:
            if self._stopped or self._source is not None:
                return
            self._source = self._scheduler.idle(self._run)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            source, self._source = self._source, None
        if source is not None:
            try:
                self._scheduler.remove(source)
            except Exception as exc:  # noqa: BLE001
                logger.warning("NM signal idle removal raised: %s", exc)

    def _run(self) -> bool:
        with self._lock:
            self._source = None
            if self._stopped:
                return False
        try:
            self._callback()
        except Exception as exc:  # noqa: BLE001 — runs from the main loop
            logger.warning("NM connectivity callback failed: %s", exc)
        return False


class _Subscription:
    def __init__(self, release: Callable[[], None]) -> None:
        self._release: Optional[Callable[[], None]] = release

    def unsubscribe(self) -> None:
        release, self._release = self._release, None
        if release is not None:
            release()


class DbusNMConnectivitySignals:
    """System-bus subscription to NM manager ``StateChanged`` and to device
    ``Ip4Connectivity`` / ``State`` / ``ActiveConnection`` changes.

    Lazy dasbus import: constructing this with no injected bus raises
    ``RuntimeError`` if dasbus or the bus is unavailable, so
    ``start_nm_monitor`` can fall back to polling. If only the device
    subscription fails, it logs one WARNING and keeps the manager one (the
    pre-device-signal behaviour). Live delivery is not unit-tested against a
    real NetworkManager; the wiring is tested with a fake bus.
    """

    def __init__(
        self,
        bus=None,  # type: ignore[no-untyped-def]
        *,
        scheduler: Optional[Scheduler] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if bus is None:
            try:
                from dasbus.connection import SystemMessageBus  # noqa: PLC0415
            except ImportError as exc:
                raise RuntimeError(f"dasbus not available: {exc}") from exc
            bus = SystemMessageBus()
        self._bus = bus
        self._proxy = None  # constructed on first subscribe
        self._scheduler = scheduler or GLibScheduler()
        self._clock = clock
        self._device_warned = False

    def subscribe(self, callback: Callable[[], None]) -> Subscription:
        if self._proxy is None:
            self._proxy = self._bus.get_proxy(NM_BUS_NAME, NM_OBJECT_PATH)
        coalescer = _Coalescer(callback, self._scheduler)
        timer = RecheckTimer(coalescer.trigger, self._scheduler, clock=self._clock)

        def on_manager_state(_state: int) -> None:
            # The NMState argument is ignored: the probe is authoritative.
            coalescer.trigger()

        proxy = self._proxy
        handler_id = proxy.StateChanged.connect(on_manager_state)
        device = self._subscribe_devices(coalescer, timer)

        def release() -> None:
            try:
                proxy.StateChanged.disconnect(handler_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("signal disconnect raised: %s", exc)
            if device is not None:
                connection, device_id = device
                try:
                    connection.signal_unsubscribe(device_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("device signal unsubscribe raised: %s", exc)
            timer.stop()
            coalescer.stop()

        return _Subscription(release)

    def _subscribe_devices(
        self, coalescer: _Coalescer, timer: RecheckTimer
    ) -> Optional[tuple[Any, int]]:
        def on_properties_changed(_conn, _sender, path, _iface, _signal, params):  # type: ignore[no-untyped-def]
            changed = parse_device_change(path, params)
            if changed is None:
                return
            try:
                # Every change, not only relevant ones: State leaving
                # ACTIVATED must disarm the re-read.
                timer.note(path, changed)
            except Exception as exc:  # noqa: BLE001 — never raise into GLib
                logger.warning("NM re-read timer update failed: %s", exc)
            if is_relevant(changed):
                coalescer.trigger()

        try:
            connection = self._bus.connection
            # arg0 pins the Device interface; object_path=None because Gio
            # matches paths exactly, so the Devices/ prefix is checked above.
            device_id = connection.signal_subscribe(
                NM_BUS_NAME,
                DBUS_PROPERTIES_INTERFACE,
                "PropertiesChanged",
                None,
                NM_DEVICE_INTERFACE,
                0,  # Gio.DBusSignalFlags.NONE
                on_properties_changed,
            )
        except Exception as exc:  # noqa: BLE001
            if not self._device_warned:
                self._device_warned = True
                logger.warning(
                    "NM device connectivity signals unavailable (%s); "
                    "only manager StateChanged will trigger a check",
                    exc,
                )
            return None
        return connection, device_id
