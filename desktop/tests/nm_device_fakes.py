"""Test doubles for NM device-signal tests: a manual-clock main-loop scheduler,
a fake Gio connection that delivers device ``PropertiesChanged``, a fake bus,
and a lookup whose reading follows a synthetic device's ``Ip4Connectivity``.

All names are synthetic (``wlp-synth0``, ``Devices/7``); no real SSID, UUID or
access-point path.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Optional

from gatepath.nm_retrigger_gate import CaptiveReading, CaptiveState

DEVICE_PATH = "/org/freedesktop/NetworkManager/Devices/7"
ACTIVE_CONNECTION = "/org/freedesktop/NetworkManager/ActiveConnection/42"
IFACE = "wlp-synth0"
TOKEN = "synthtoken000000"


class FakeScheduler:
    """Manual-clock stand-in for GLib timeouts and idles.

    ``remove`` of an id that is not live is recorded in ``bad_removes``: on
    GLib that is a ``source_remove`` of a dead id (a GLib-CRITICAL).
    """

    def __init__(self) -> None:
        self.now = 0.0
        self._next = 1
        self.timeouts: dict[int, list[Any]] = {}  # id -> [interval, fn, due]
        self.idles: dict[int, Callable[[], bool]] = {}
        self.removed: list[int] = []
        self.bad_removes: list[int] = []

    def clock(self) -> float:
        return self.now

    def timeout(self, seconds: int, fn: Callable[[], bool]) -> int:
        sid = self._take_id()
        self.timeouts[sid] = [seconds, fn, self.now + seconds]
        return sid

    def idle(self, fn: Callable[[], bool]) -> int:
        sid = self._take_id()
        self.idles[sid] = fn
        return sid

    def remove(self, source_id: int) -> None:
        if self.timeouts.pop(source_id, None) is None and self.idles.pop(source_id, None) is None:
            self.bad_removes.append(source_id)
        self.removed.append(source_id)

    def run_idle(self) -> int:
        """Run every pending idle once; return how many ran."""
        pending, self.idles = self.idles, {}
        for fn in pending.values():
            fn()
        return len(pending)

    def advance(self, seconds: float, on_fire: Optional[Callable[[], None]] = None) -> None:
        """Move the clock, firing due timeouts in order (and running idles after each)."""
        end = self.now + seconds
        while True:
            due = [(entry[2], sid) for sid, entry in self.timeouts.items() if entry[2] <= end]
            if not due:
                break
            when, sid = min(due)
            self.now = when
            interval, fn, _ = self.timeouts[sid]
            if fn():
                if sid in self.timeouts:
                    self.timeouts[sid][2] = when + interval
            else:
                self.timeouts.pop(sid, None)
            self.run_idle()
            if on_fire is not None:
                on_fire()
        self.now = end

    def _take_id(self) -> int:
        sid = self._next
        self._next += 1
        return sid


class FakeSignal:
    """dasbus-style signal helper: connect(handler) -> id; disconnect(id)."""

    def __init__(self) -> None:
        self.handlers: dict[int, Callable[[int], None]] = {}
        self.disconnected: list[int] = []
        self._next = 1

    def connect(self, handler: Callable[[int], None]) -> int:
        hid = self._next
        self._next += 1
        self.handlers[hid] = handler
        return hid

    def disconnect(self, handler_id: int) -> None:
        self.disconnected.append(handler_id)
        self.handlers.pop(handler_id, None)

    def fire(self, state: int) -> None:
        for handler in list(self.handlers.values()):
            handler(state)


class FakeConnection:
    """Gio.DBusConnection subset: signal_subscribe / signal_unsubscribe.

    ``emit`` honours the sender, member and arg0 match the subscriber asked
    for (Gio does the same on a real bus); the path is not pre-filtered.
    """

    def __init__(self) -> None:
        self.subscriptions: dict[int, tuple[tuple[Any, ...], Callable[..., None]]] = {}
        self.unsubscribed: list[int] = []
        self._next = 1

    def signal_subscribe(self, sender, interface, member, path, arg0, flags, callback):  # type: ignore[no-untyped-def]
        sid = self._next
        self._next += 1
        self.subscriptions[sid] = ((sender, interface, member, path, arg0, flags), callback)
        return sid

    def signal_unsubscribe(self, sid: int) -> None:
        self.unsubscribed.append(sid)
        self.subscriptions.pop(sid, None)

    def emit(
        self,
        changed: dict[str, Any],
        path: str = DEVICE_PATH,
        interface: str = "org.freedesktop.NetworkManager.Device",
    ) -> None:
        params = (interface, changed, [])
        for (sender, iface, member, sub_path, arg0, _), callback in list(
            self.subscriptions.values()
        ):
            if sender != "org.freedesktop.NetworkManager" or member != "PropertiesChanged":
                continue
            if iface != "org.freedesktop.DBus.Properties":
                continue
            if arg0 is not None and arg0 != interface:
                continue
            if sub_path is not None and sub_path != path:
                continue
            callback(None, ":1.5", path, iface, member, params)


class _Proxy:
    def __init__(self) -> None:
        self.StateChanged = FakeSignal()


class FakeBus:
    """dasbus bus subset: ``get_proxy`` and ``connection``.

    ``connection_error`` makes ``connection`` raise, mimicking a bus whose
    device subscription cannot be made (manager subscription still works).
    """

    def __init__(self, connection_error: Optional[Exception] = None) -> None:
        self.proxy = _Proxy()
        self._connection = FakeConnection()
        self._connection_error = connection_error

    def get_proxy(self, bus_name: str, object_path: str) -> _Proxy:
        return self.proxy

    @property
    def wire(self) -> FakeConnection:
        """The bus side of the connection: emits even when ``connection`` raises."""
        return self._connection

    @property
    def connection(self) -> FakeConnection:
        if self._connection_error is not None:
            raise self._connection_error
        return self._connection


class DeviceLookup:
    """CaptiveInterfaceLookup whose answer follows ``self.connectivity``
    (NM ``Ip4Connectivity``: 2 = PORTAL, 4 = FULL, anything else UNKNOWN)."""

    def __init__(self) -> None:
        self.connectivity = 1
        self.reads = 0
        self._lock = threading.Lock()

    def get_captive_interface(self) -> Optional[str]:
        reading = self.read_captive_state()
        return reading.interface if reading.state is CaptiveState.CAPTIVE else None

    def read_captive_state(self) -> CaptiveReading:
        with self._lock:
            self.reads += 1
        links = frozenset({(IFACE, TOKEN, 100)})
        if self.connectivity == 2:
            return CaptiveReading(CaptiveState.CAPTIVE, IFACE, frozenset(), links)
        if self.connectivity == 4:
            return CaptiveReading(CaptiveState.NOT_CAPTIVE, None, frozenset({IFACE}), links)
        return CaptiveReading(CaptiveState.UNKNOWN, None, frozenset(), links)
