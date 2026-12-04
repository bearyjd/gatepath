"""Portal monitor — detects captive portals via NetworkManager (dasbus) or polling.

Top-level imports: only stdlib + typing.
GTK / dasbus imports happen INSIDE the start_nm_monitor() function.

For environments without dasbus (or in tests), use the pure-Python
polling Monitor class which accepts an injectable probe_fn callable.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from typing import Callable, Optional, Protocol, runtime_checkable

from gatepath.nm_retrigger_gate import (  # noqa: F401 — re-exported API
    CaptiveReading,
    CaptiveState,
    Link,
    NM_DEVICE_STATE_ACTIVATED,  # noqa: F401
    NM_DEVICE_STATE_DISCONNECTED,  # noqa: F401
    NMRetriggerGate,
    NMTriggered,
    Outcome,  # noqa: F401
    _UNKNOWN_READING,
)

logger = logging.getLogger(__name__)

# NM_CONNECTIVITY_PORTAL — matches the helper's `NM_CONNECTIVITY_PORTAL = 2`.
# A device whose `Ip4Connectivity` property returns this value is currently
# behind a captive portal, per NetworkManager's own classification. NB: the
# Device interface has no bare `Connectivity` property — it was split into
# `Ip4Connectivity` / `Ip6Connectivity` in NetworkManager 1.16 (see
# gatepath-netns-helper's network_manager.rs module docs for the same note
# on the Rust side; this Python client must stay in lockstep with it).
NM_CONNECTIVITY_PORTAL = 2
# NMConnectivityState FULL: the only value that proves the device is not
# captive (UNKNOWN=0, NONE=1, LIMITED=3 also occur while NM re-activates).
NM_CONNECTIVITY_FULL = 4

# DEVICE_TYPE_WIFI — matches the helper's interface validator (which
# accepts only WiFi-prefix names). NetworkManager's NMDeviceType enum:
# 2 = WiFi.
NM_DEVICE_TYPE_WIFI = 2

# Polling interval when using the fallback poller (seconds).
_DEFAULT_POLL_INTERVAL = 30.0


class Monitor:
    """Polling-based captive-portal monitor.

    Calls probe_fn() on a daemon thread every poll_interval seconds.
    When probe_fn returns a portal URL, on_portal_detected is called
    on the same background thread.

    Designed to be fully unit-testable: inject fake probe_fn and
    on_portal_detected callbacks.
    """

    def __init__(
        self,
        probe_fn: Callable[[], Optional[str]],
        on_portal_detected: Callable[[str], None],
        poll_interval: float = _DEFAULT_POLL_INTERVAL,
    ) -> None:
        self._probe_fn = probe_fn
        self._on_portal_detected = on_portal_detected
        self._poll_interval = poll_interval
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Start the background polling thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="gatepath-monitor",
            daemon=True,
        )
        self._thread.start()
        logger.info("Portal monitor started (poll interval %.1fs)", self._poll_interval)

    def stop(self) -> None:
        """Signal the background thread to stop and wait for it."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=self._poll_interval + 2)
        logger.info("Portal monitor stopped")

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                portal_url = self._probe_fn()
                if portal_url is not None:
                    logger.info("Portal detected via probe: %s", portal_url)
                    self._on_portal_detected(portal_url)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Monitor probe error: %s", exc)
            self._stop_event.wait(self._poll_interval)


class Subscription(Protocol):
    """Handle returned by :py:meth:`NMConnectivitySignals.subscribe`.

    Calling :py:meth:`unsubscribe` releases the underlying signal handler.
    Idempotent — multiple unsubscribes are safe. Mirrors
    :py:class:`desktop_isolation.Subscription`; kept local so this module
    stays self-contained (stdlib + typing only at the top).
    """

    def unsubscribe(self) -> None:
        ...


@runtime_checkable
class NMConnectivitySignals(Protocol):
    """Surface for subscribing to NetworkManager connectivity-change signals.

    Real impl (added in a later task) is a lazy-dasbus subscriber to NM's
    manager ``StateChanged`` signal; tests inject a fake. The ``callback``
    fires — on the GLib main loop in production — whenever NM's overall
    connectivity state changes. It takes no arguments: the signal is only a
    *trigger*; :py:class:`NMSignalMonitor` re-probes to confirm captivity.
    """

    def subscribe(self, callback: Callable[[], None]) -> Subscription:
        """Register a connectivity-change callback.

        Returns a :py:class:`Subscription` whose :py:meth:`unsubscribe` MUST
        be called to release the underlying handler.
        """
        ...


class NMSignalMonitor:
    """Event-driven captive-portal monitor.

    Subscribes to NetworkManager connectivity-change signals and, on each
    change, runs ``probe_fn`` on a short-lived daemon thread (never inline —
    the signal fires on the GLib main loop, and the probe does blocking
    network I/O). When ``probe_fn`` returns a portal URL, ``on_portal_detected``
    is invoked with it on that worker thread.

    Debounced: a single in-flight flag coalesces a burst of signals into at
    most one probe at a time, so rapid NM transitions can't spawn a probe
    storm. Same ``start()``/``stop()`` surface as :py:class:`Monitor`.
    """

    def __init__(
        self,
        signals: NMConnectivitySignals,
        probe_fn: Callable[[], Optional[str]],
        on_portal_detected: Callable[[str], None],
    ) -> None:
        self._signals = signals
        self._probe_fn = probe_fn
        self._on_portal_detected = on_portal_detected
        self._subscription: Optional[Subscription] = None
        self._lock = threading.Lock()
        self._probe_in_flight = False
        self._worker: Optional[threading.Thread] = None

    def start(self) -> None:
        """Subscribe to connectivity-change signals. Idempotent."""
        if self._subscription is not None:
            return
        self._subscription = self._signals.subscribe(self._on_connectivity_change)
        logger.info("NM-signal portal monitor started")

    def stop(self) -> None:
        """Unsubscribe from connectivity-change signals. Idempotent."""
        if self._subscription is not None:
            self._subscription.unsubscribe()
            self._subscription = None
        logger.info("NM-signal portal monitor stopped")

    def _on_connectivity_change(self) -> None:
        """Signal handler (runs on the GLib main loop in production).

        Must never raise (it fires from a signal handler) and must never
        probe inline. Spawns a worker only if no probe is already in flight.
        """
        try:
            with self._lock:
                if self._probe_in_flight:
                    return
                self._probe_in_flight = True
            worker = threading.Thread(
                target=self._probe_worker,
                name="gatepath-nm-probe",
                daemon=True,
            )
            self._worker = worker
            worker.start()
        except Exception as exc:  # noqa: BLE001
            # A failure spawning the worker must not escape into the signal
            # dispatcher; clear the flag so a later signal can retry.
            logger.warning("NM-signal probe dispatch error: %s", exc)
            with self._lock:
                self._probe_in_flight = False

    def _probe_worker(self) -> None:
        """Run the probe off the main loop; report a detected portal URL."""
        try:
            portal_url = self._probe_fn()
            if portal_url is not None:
                logger.info("Portal detected via NM-signal probe: %s", portal_url)
                self._on_portal_detected(portal_url)
        except Exception as exc:  # noqa: BLE001
            logger.warning("NM-signal probe error: %s", exc)
        finally:
            with self._lock:
                self._probe_in_flight = False


# ── Production NMConnectivitySignals impl (lazy dasbus import) ───────────
#
# NM's manager emits ``StateChanged(state: u)`` whenever the overall NMState
# changes. We deliberately IGNORE the ``state`` argument: NMState numeric
# semantics vary and can't be exercised against real NM here, and the probe
# (portal_probe.probe) is the authoritative captive check. The signal is only
# a *trigger*; NMSignalMonitor re-probes on every transition to confirm.

NM_BUS_NAME = "org.freedesktop.NetworkManager"
NM_OBJECT_PATH = "/org/freedesktop/NetworkManager"


class DbusNMConnectivitySignals:
    """System-bus subscription to NM manager ``StateChanged``.

    Lazy dasbus import (mirrors :py:class:`desktop_isolation.DbusIsolationSignals`):
    constructing this with no injected bus raises ``RuntimeError`` if dasbus or
    the bus is unavailable, so :py:func:`start_nm_monitor` can fall back to
    polling. Not unit-tested against a real bus — same posture as
    ``DbusIsolationSignals`` (only the integration harness exercises live
    signal delivery); the subscribe/adapter/unsubscribe wiring IS unit-tested
    with a fake bus.
    """

    def __init__(self, bus=None) -> None:  # type: ignore[no-untyped-def]
        """Construct a signals subscriber.

        ``bus`` is an optional dasbus message-bus instance; ``None`` (the
        default) uses the system bus. Tests inject a fake bus to exercise the
        signal-subscription path headless.
        """
        if bus is None:
            try:
                from dasbus.connection import SystemMessageBus  # noqa: PLC0415
            except ImportError as exc:
                raise RuntimeError(f"dasbus not available: {exc}") from exc
            bus = SystemMessageBus()
        self._bus = bus
        self._proxy = None  # constructed on first subscribe

    def subscribe(self, callback: Callable[[], None]) -> Subscription:
        if self._proxy is None:
            self._proxy = self._bus.get_proxy(NM_BUS_NAME, NM_OBJECT_PATH)

        def adapter(state: int) -> None:
            # Drop the NMState arg: the probe is authoritative (see note above).
            callback()

        # dasbus signals: the proxy exposes the signal as an attribute that
        # supports `.connect(handler)` returning a handler ID; disconnect via
        # `.disconnect(id)`. Matches DbusIsolationSignals.
        signal = self._proxy.StateChanged
        handler_id = signal.connect(adapter)

        proxy = self._proxy

        class _DbusSubscription:
            def unsubscribe(self) -> None:
                try:
                    proxy.StateChanged.disconnect(handler_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("signal disconnect raised: %s", exc)

        return _DbusSubscription()


def with_nm_portal_fallback(
    probe_fn: Callable[[], Optional[str]],
    lookup: "CaptiveInterfaceLookup",
    fallback_url: str,
    gate: Optional[NMRetriggerGate] = None,
    *,
    is_session_active: Callable[[], bool] = lambda: False,
    vpn_active: Optional[Callable[[], bool]] = None,
) -> Callable[[], "Optional[str | NMTriggered]"]:
    """Wrap *probe_fn* so NM's per-device ``PORTAL`` verdict can also offer a window.

    The HTTP probe runs in the host netns and follows the host's routes: behind
    a full-tunnel VPN or kill switch it errors or reaches the internet (204),
    so it reports no portal. The working assumption (hypothesis H1, NOT yet
    validated on real hardware) is that NM's ``Ip4Connectivity`` for the Wi-Fi
    device still says ``PORTAL`` in that situation. When the probe finds
    nothing but *lookup* names a captive interface that *gate* allows (see
    :py:class:`NMRetriggerGate`), report *fallback_url* as an
    :py:class:`NMTriggered`.

    Order of checks, cheapest first, so nothing touches D-Bus unnecessarily:
    a live session (also noted on the gate for its cooldown), then a VPN
    (*vpn_active*, default ``vpn_detector.detect_vpn_interfaces``; without one
    the probe is trustworthy and the NM trigger must not widen detection),
    then the NM lookup. A lookup exception or a wrong-shaped result is treated
    as UNKNOWN and logged at WARNING once per distinct failure. A probe URL
    always wins and suppresses the interface so NM's stale PORTAL does not
    offer a second window afterwards.
    """
    gate = gate or NMRetriggerGate()
    warned: set[str] = set()

    def _warn_once(failure: str) -> None:
        if failure in warned:
            logger.debug("NM captive lookup failed again: %s", failure)
            return
        warned.add(failure)
        logger.warning("NM captive lookup failed: %s", failure)

    def _vpn_up() -> bool:
        if vpn_active is not None:
            return vpn_active()
        from gatepath import vpn_detector  # noqa: PLC0415

        return bool(vpn_detector.detect_vpn_interfaces())

    def _read() -> Optional[CaptiveReading]:
        try:
            reading = lookup.read_captive_state()
        except Exception as exc:  # noqa: BLE001 — NM/dasbus can fail many ways
            _warn_once(f"{type(exc).__name__}: {exc}")
            return None
        if not isinstance(reading, CaptiveReading):
            _warn_once(f"unexpected result type {type(reading).__name__}")
            return None
        return reading

    def _probe() -> "Optional[str | NMTriggered]":
        url = probe_fn()
        if is_session_active():
            gate.note_session_active()
            return url
        if not _vpn_up():
            gate.vpn_down()
            return url
        reading = _read()
        if reading is None:
            return url
        if url is not None:
            if reading.state is CaptiveState.CAPTIVE and reading.interface:
                gate.suppress(reading.interface)
            return url
        offer = gate.observe_offer(reading)
        if offer is None:
            return None
        logger.info("NM flags %s captive while the probe found no portal", offer[0])
        return NMTriggered(fallback_url, offer[1], offer[0])

    return _probe


def _make_probe_fn(probe_url: Optional[str] = None) -> Callable[[], Optional[str]]:
    """Return a probe function that wraps portal_probe.probe()."""
    from gatepath.portal_probe import CONNECTIVITY_CHECK_URL, probe  # noqa: PLC0415

    url = probe_url or CONNECTIVITY_CHECK_URL

    def _probe() -> Optional[str]:
        result = probe(url=url)
        if result.status == "portal":
            return result.portal_url
        return None

    return _probe


@runtime_checkable
class CaptiveInterfaceLookup(Protocol):
    """Returns the name of the WiFi interface currently flagged captive
    by NetworkManager, or ``None`` if there isn't one.

    Real impl is :py:class:`NMCaptiveInterfaceLookup` (lazy dasbus); tests
    inject a fake. Helper reads the same NM `Ip4Connectivity` property
    server-side, so what this returns matches what `helper.SetupCaptive`
    will accept (modulo race windows that the helper re-checks).
    """

    def get_captive_interface(self) -> Optional[str]:
        ...

    def read_captive_state(self) -> "CaptiveReading":
        """Tri-state view for the NM trigger: absent or unreadable devices
        are ``UNKNOWN``, never ``NOT_CAPTIVE``."""
        ...


class NMCaptiveInterfaceLookup:
    """Production captive-interface lookup via NetworkManager over dasbus.

    Lazy import: dasbus is loaded on the first :py:meth:`get_captive_interface`
    call so the module stays importable in environments without it (CI test
    nodes that don't ship dasbus, etc.).
    """

    def __init__(self) -> None:
        self._bus = None
        self._proxy = None
        self._warned: set[str] = set()
        # Shared by the monitor thread and the GTK-side click check.
        self._lock = threading.Lock()

    def _warn_once(self, key: str, message: str, *args: object) -> None:
        # A dead NM is polled every tick: the first failure is a WARNING, the
        # repeats are debug noise.
        if key in self._warned:
            logger.debug(message, *args)
            return
        self._warned.add(key)
        logger.warning(message, *args)

    def get_captive_interface(self) -> Optional[str]:
        reading = self.read_captive_state()
        return reading.interface if reading.state is CaptiveState.CAPTIVE else None

    def read_captive_state(self) -> CaptiveReading:
        with self._lock:
            return self._read_locked()

    def _read_locked(self) -> CaptiveReading:
        try:
            if self._proxy is None:
                from dasbus.connection import SystemMessageBus  # noqa: PLC0415

                self._bus = SystemMessageBus()
                self._proxy = self._bus.get_proxy(
                    service_name="org.freedesktop.NetworkManager",
                    object_path="/org/freedesktop/NetworkManager",
                    interface_name="org.freedesktop.NetworkManager",
                )
        except Exception as exc:  # noqa: BLE001
            self._bus = None
            self._warn_once("unreachable", "NetworkManager unreachable: %s", exc)
            return _UNKNOWN_READING

        try:
            device_paths = self._proxy.GetDevices()
        except Exception as exc:  # noqa: BLE001
            self._warn_once("getdevices", "NM GetDevices failed: %s", exc)
            return _UNKNOWN_READING

        captive: Optional[str] = None
        clear: set[str] = set()
        links: set[Link] = set()
        unknown = False
        for path in device_paths:
            reading = _read_device(path, self._bus)
            if reading is None:  # not a Wi-Fi device
                continue
            links |= reading.links
            if reading.state is CaptiveState.CAPTIVE and captive is None:
                captive = reading.interface
            elif reading.state is CaptiveState.NOT_CAPTIVE:
                clear |= reading.clear
            elif reading.state is CaptiveState.UNKNOWN:
                unknown = True
        if captive is not None:
            return CaptiveReading(
                CaptiveState.CAPTIVE, captive, frozenset(clear), frozenset(links)
            )
        # No visible Wi-Fi device (absent) or any unreadable one proves nothing.
        if unknown or not clear:
            return CaptiveReading(CaptiveState.UNKNOWN, None, frozenset(), frozenset(links))
        return CaptiveReading(
            CaptiveState.NOT_CAPTIVE, None, frozenset(clear), frozenset(links)
        )


def _read_device(device_path: str, bus=None) -> Optional[CaptiveReading]:  # type: ignore[no-untyped-def]
    """Read one NM Device object. ``None`` for a non-Wi-Fi device (ignored);
    ``UNKNOWN`` when the device cannot be read or NM reports anything other
    than PORTAL or FULL (NONE, LIMITED and UNKNOWN are what NM says while it
    re-activates a device after teardown, and prove nothing). *bus* is reused
    when given; otherwise a connection is opened for this one read."""
    try:
        if bus is None:
            from dasbus.connection import SystemMessageBus  # noqa: PLC0415

            bus = SystemMessageBus()
        device = bus.get_proxy(
            service_name="org.freedesktop.NetworkManager",
            object_path=device_path,
            interface_name="org.freedesktop.NetworkManager.Device",
        )
        if device.DeviceType != NM_DEVICE_TYPE_WIFI:
            return None
        # NB: bare `Connectivity` does not exist on this interface (see the
        # module-level constant comment) — reading it raises InvalidArgs on
        # real NetworkManager >=1.16, which is caught below and read as
        # UNKNOWN. Must read `Ip4Connectivity`.
        connectivity = device.Ip4Connectivity
        iface = device.Interface
        if not isinstance(iface, str) or not iface:
            return _UNKNOWN_READING
        links = frozenset({_link(bus, device, iface)})
        if connectivity == NM_CONNECTIVITY_PORTAL:
            return CaptiveReading(CaptiveState.CAPTIVE, iface, frozenset(), links)
        if connectivity == NM_CONNECTIVITY_FULL:
            return CaptiveReading(
                CaptiveState.NOT_CAPTIVE, None, frozenset({iface}), links
            )
        return CaptiveReading(CaptiveState.UNKNOWN, None, frozenset(), links)
    except Exception as exc:  # noqa: BLE001
        logger.debug("NM device %s lookup failed: %s", device_path, exc)
        return _UNKNOWN_READING


def _link(bus, device, iface: str) -> Link:  # type: ignore[no-untyped-def]
    """(interface, hashed connection token, device state) for one Wi-Fi device.

    Best effort: an unreadable connection or state degrades to ``""`` / ``0``,
    which the gate treats as "no information", never as a change. The raw UUID
    is hashed here so it cannot reach logs.
    """
    token = ""
    state = 0
    try:
        state = int(device.State)
    except Exception:  # noqa: BLE001
        pass
    try:
        path = device.ActiveConnection
        if isinstance(path, str) and path not in ("", "/"):
            active = bus.get_proxy(
                service_name="org.freedesktop.NetworkManager",
                object_path=path,
                interface_name="org.freedesktop.NetworkManager.Connection.Active",
            )
            uuid = active.Uuid
            if isinstance(uuid, str) and uuid:
                token = hashlib.sha256(uuid.encode()).hexdigest()[:16]
    except Exception:  # noqa: BLE001
        pass
    return iface, token, state


def start_nm_monitor(
    on_portal_detected: Callable[[str], None],
    probe_url: Optional[str] = None,
    *,
    signals_factory: Optional[Callable[[], NMConnectivitySignals]] = None,
    captive_lookup: Optional[CaptiveInterfaceLookup] = None,
    gate: Optional[NMRetriggerGate] = None,
    is_session_active: Callable[[], bool] = lambda: False,
    vpn_active: Optional[Callable[[], bool]] = None,
    on_nm_triggered: Optional[Callable[[NMTriggered], None]] = None,
) -> "Monitor | NMSignalMonitor":
    """Start a captive-portal monitor, preferring the event-driven NM path.

    Tries to build an :py:class:`NMConnectivitySignals` source (by default the
    lazy-dasbus :py:class:`DbusNMConnectivitySignals`) and, on success, returns a
    started :py:class:`NMSignalMonitor` that re-probes on every NM connectivity
    transition. If building or starting that source fails for ANY reason (no
    dasbus, no system bus, no NetworkManager), falls back to the polling
    :py:class:`Monitor`. Both share the ``start()``/``stop()`` surface and are
    returned already started; callers (``app.py``) only hold the handle.

    ``signals_factory`` is injectable for headless tests: pass a factory
    returning a fake :py:class:`NMConnectivitySignals` to exercise the
    signal path, or one that raises to exercise the polling fallback. The
    public 2-arg form (``on_portal_detected``, ``probe_url``) is unchanged.

    Why not the ``org.freedesktop.portal.NetworkMonitor`` ``captive-portal``
    signal (reachable via the already-held ``portal.Desktop`` grant)?
    Investigated 2026-07-23 and deliberately NOT used: inside a Flatpak sandbox
    that portal value is NetworkManager's own connectivity classification merely
    proxied (GLib ``GNetworkMonitorPortal`` -> xdg-desktop-portal -> host
    ``GNetworkMonitor`` -> NM), so it is the SAME signal this monitor already
    subscribes to, just with extra hops and no better reliability. It is also
    strictly coarser: a global connectivity enum that does NOT name the captive
    WiFi interface, which the netns setup requires (see
    ``NMCaptiveInterfaceLookup``). So it would let us drop no permission
    (``--system-talk-name=org.freedesktop.NetworkManager`` stays required) while
    adding a redundant, coarser code path. Revisit only if Gatepath ever needs
    to run confined without ANY NM system-bus access — which the
    interface-lookup + netns-helper design currently precludes.
    """
    if captive_lookup is not None and on_nm_triggered is None:
        raise ValueError("captive_lookup requires an on_nm_triggered callback")
    factory = signals_factory or DbusNMConnectivitySignals

    def route(item: "str | NMTriggered") -> None:
        # The only place the NM origin is decided: an NM-triggered offer goes to
        # its own callback and can never arrive as a plain detection.
        if isinstance(item, NMTriggered):
            if on_nm_triggered is None:
                raise ValueError("NM-triggered offer without an on_nm_triggered callback")
            on_nm_triggered(item)
        else:
            on_portal_detected(item)

    from gatepath.portal_probe import CONNECTIVITY_CHECK_URL  # noqa: PLC0415

    probe_fn = _make_probe_fn(probe_url)
    if captive_lookup is not None:
        probe_fn = with_nm_portal_fallback(
            probe_fn,
            captive_lookup,
            probe_url or CONNECTIVITY_CHECK_URL,
            gate,
            is_session_active=is_session_active,
            vpn_active=vpn_active,
        )

    try:
        signals = factory()
        monitor = NMSignalMonitor(
            signals=signals,
            probe_fn=probe_fn,
            on_portal_detected=route,
        )
        monitor.start()
        logger.info("Portal monitor: event-driven NM-signal path active")
        return monitor
    except Exception as exc:  # noqa: BLE001 — NM/dasbus can fail many ways
        logger.info(
            "NM-signal path unavailable (%s); falling back to polling", exc
        )

    monitor = Monitor(
        probe_fn=probe_fn,
        on_portal_detected=route,
    )
    monitor.start()
    return monitor
