"""NetworkManager connectivity-change signals for the event-driven monitor.

Stdlib only at import time; dasbus and GLib are imported lazily, and only when
no bus, scheduler or type reader is injected. Re-exported by ``portal_monitor``.

Two signal sources feed the subscriber's ``callback``:

- the manager's ``StateChanged`` (global NMState), and
- ``org.freedesktop.DBus.Properties.PropertiesChanged`` for interface
  ``org.freedesktop.NetworkManager.Device`` on any numbered device object. A
  real NM capture showed a device's ``Ip4Connectivity`` going to LIMITED with
  the manager state staying at CONNECTED_SITE (60) and no manager
  ``StateChanged``, so the manager signal alone can miss a device-only change.

``callback`` also runs once right after subscribing, so a network that is
already captive when the app starts is evaluated. Each signal is only a
*trigger*: ``NMSignalMonitor`` re-probes and the NM retrigger gate decides.
Bursts are coalesced into one call per main-loop idle.

A separate ``recheck`` (if given) is driven by the bounded safety re-read in
:py:mod:`gatepath.nm_recheck_timer`. It is kept apart from ``callback`` because
a re-read may only lead to an NM offer through the gate, never auto-open a
plain probe URL; when a signal and a re-read land in the same idle, the signal
wins.

Sender pinning: the device subscription matches sender
``org.freedesktop.NetworkManager``. Gio only enforces that pin against spoofing
by other local processes from GLib 2.80.1 (CVE-2024-34397) or a distro
backport; on an older GLib any local process can wake a check or a re-read,
which the coalescing, the re-read caps and the gate reduce to noise.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any, Callable, Optional, Protocol

from gatepath.nm_recheck_timer import RecheckTimer, boottime_clock

# Same logger name as portal_monitor (as nm_retrigger_gate does), so log
# filters and caplog assertions keep matching after the extraction.
logger = logging.getLogger("gatepath.portal_monitor")

NM_BUS_NAME = "org.freedesktop.NetworkManager"
NM_OBJECT_PATH = "/org/freedesktop/NetworkManager"
NM_DEVICE_INTERFACE = "org.freedesktop.NetworkManager.Device"
DBUS_PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
_DEVICE_PATH = re.compile(r"/org/freedesktop/NetworkManager/Devices/[0-9]+")
_DEVICE_STATE_ACTIVATED = 100
_TYPE_READ_TIMEOUT_MS = 5000

# (device path, done) -> None; done(DeviceType or None) may run later.
DeviceTypeReader = Callable[[str, Callable[[Optional[int]], None]], None]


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


def gio_device_type_reader(connection) -> DeviceTypeReader:  # type: ignore[no-untyped-def]
    """Async ``DeviceType`` read over a Gio connection (never blocks the loop)."""

    def read(path: str, done: Callable[[Optional[int]], None]) -> None:
        from gi.repository import GLib  # noqa: PLC0415

        def finish(conn, result) -> None:  # type: ignore[no-untyped-def]
            try:
                (value,) = conn.call_finish(result).unpack()
            except Exception as exc:  # noqa: BLE001
                logger.debug("NM DeviceType read failed for %s: %s", path, exc)
                value = None
            done(value if isinstance(value, int) else None)

        try:
            connection.call(
                NM_BUS_NAME,
                path,
                DBUS_PROPERTIES_INTERFACE,
                "Get",
                GLib.Variant("(ss)", (NM_DEVICE_INTERFACE, "DeviceType")),
                GLib.VariantType.new("(v)"),
                0,
                _TYPE_READ_TIMEOUT_MS,
                None,
                finish,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("NM DeviceType read not started for %s: %s", path, exc)
            done(None)

    return read


def parse_device_change(path: object, parameters: object) -> Optional[dict[str, Any]]:
    """The changed-properties dict of a Device ``PropertiesChanged``, or None.

    *parameters* is a GLib variant (``unpack()``-able) or an already-unpacked
    ``(interface, changed, invalidated)`` tuple. Anything malformed, from a
    path other than ``/org/freedesktop/NetworkManager/Devices/<n>``, or for
    another interface is None. Never raises.
    """
    try:
        if not isinstance(path, str) or not _DEVICE_PATH.fullmatch(path):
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


class _Coalescer:
    """Collapses triggers into one call on the next idle: ``callback`` if any
    signal arrived, otherwise ``recheck``."""

    def __init__(
        self,
        callback: Callable[[], None],
        recheck: Callable[[], None],
        scheduler: Scheduler,
    ) -> None:
        self._callback = callback
        self._recheck = recheck
        self._scheduler = scheduler
        self._lock = threading.Lock()
        self._source: Optional[int] = None
        self._signal = False
        self._stopped = False

    def signal(self) -> None:
        self._queue(signal=True)

    def recheck(self) -> None:
        self._queue(signal=False)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            source, self._source = self._source, None
        if source is not None:
            try:
                self._scheduler.remove(source)
            except Exception as exc:  # noqa: BLE001
                logger.warning("NM signal idle removal raised: %s", exc)

    def _queue(self, *, signal: bool) -> None:
        with self._lock:
            if self._stopped:
                return
            self._signal = self._signal or signal
            if self._source is None:
                self._source = self._scheduler.idle(self._run)

    def _run(self) -> bool:
        with self._lock:
            self._source = None
            signal, self._signal = self._signal, False
            if self._stopped:
                return False
        try:
            (self._callback if signal else self._recheck)()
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
        clock: Callable[[], float] = boottime_clock,
        device_type_reader: Optional[DeviceTypeReader] = None,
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
        self._type_reader = device_type_reader
        self._device_warned = False

    def subscribe(
        self,
        callback: Callable[[], None],
        recheck: Optional[Callable[[], None]] = None,
    ) -> Subscription:
        """Subscribe *callback* to NM signals; *recheck*, if given, also gets
        the bounded safety re-read (without it, no re-read runs)."""
        if self._proxy is None:
            self._proxy = self._bus.get_proxy(NM_BUS_NAME, NM_OBJECT_PATH)
        coalescer = _Coalescer(callback, recheck or (lambda: None), self._scheduler)
        timer = (
            RecheckTimer(coalescer.recheck, self._scheduler, clock=self._clock)
            if recheck is not None
            else None
        )

        def on_manager_state(_state: int) -> None:
            # The NMState argument is ignored: the probe is authoritative.
            coalescer.signal()

        proxy = self._proxy
        handler_id = proxy.StateChanged.connect(on_manager_state)
        device = self._subscribe_devices(coalescer, timer)
        coalescer.signal()  # one initial check: already connected at start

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
            if timer is not None:
                timer.stop()
            coalescer.stop()

        return _Subscription(release)

    def _subscribe_devices(
        self, coalescer: _Coalescer, timer: Optional[RecheckTimer]
    ) -> Optional[tuple[Any, int]]:
        try:
            connection = self._bus.connection
            reader = self._type_reader or gio_device_type_reader(connection)

            def on_properties_changed(_conn, _sender, path, _iface, _signal, params):  # type: ignore[no-untyped-def]
                changed = parse_device_change(path, params)
                if changed is None:
                    return
                if timer is not None:
                    self._note(timer, reader, path, changed)
                if is_relevant(changed):
                    coalescer.signal()

            # arg0 pins the Device interface; object_path=None because Gio
            # matches paths exactly, so the device path is checked above.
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

    @staticmethod
    def _note(
        timer: RecheckTimer, reader: DeviceTypeReader, path: str, changed: dict[str, Any]
    ) -> None:
        """Feed the re-read timer; never raises into the GLib dispatcher."""
        try:
            # Every change, not only relevant ones: State leaving ACTIVATED or
            # dropping to DISCONNECTED must reach the timer.
            timer.note(path, changed)
            if timer.claim_type_read(path):
                reader(path, lambda device_type: timer.note_type(path, device_type))
        except Exception as exc:  # noqa: BLE001
            logger.warning("NM re-read timer update failed: %s", exc)
