"""Adw.Application shell — GTK/PyGObject imports are guarded inside run_app().

This module is safe to *import* without PyGObject installed; only calling
run_app() will trigger gi imports.  This allows `python -m gatepath --help`
to work in environments without GTK.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Callable, Optional

if TYPE_CHECKING:
    from gatepath.portal_monitor import Monitor

logger = logging.getLogger(__name__)


def _try_build_isolation():
    """Build the (lazy) helper client at startup. Returns
    ``(DesktopIsolation | None, CaptiveInterfaceLookup | None)``.

    Returns ``(None, None)`` if the client cannot be built (dasbus missing);
    the window then uses the in-process WebView path. Success does NOT mean the
    helper or the bus is reachable: nothing is contacted here. The client is
    kept even when the helper is absent, so that a probe-detected portal still
    tries a helper that appeared later; NM-triggered offers are gated on
    ``HelperReachability`` (see ``_monitor_starter``).
    """
    from gatepath.netns_client import HelperUnavailable, NetnsClient  # noqa: PLC0415

    try:
        client = NetnsClient.connect()
    except HelperUnavailable as exc:
        logger.info("netns helper unavailable (%s); using in-process WebView", exc)
        return None, None

    try:
        from gatepath.desktop_isolation import (  # noqa: PLC0415
            DbusIsolationSignals,
            DesktopIsolation,
        )
        from gatepath.portal_monitor import NMCaptiveInterfaceLookup  # noqa: PLC0415

        signals = DbusIsolationSignals()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "could not construct isolation signals (%s); degrading to in-process WebView",
            exc,
        )
        return None, None

    isolation = DesktopIsolation(client, signals)
    lookup = NMCaptiveInterfaceLookup()
    logger.info("netns helper client configured (reachability not checked yet)")
    return isolation, lookup


def _monitor_starter(captive_lookup):
    """``start_nm_monitor`` bound to the helper's captive-interface lookup.

    The NM-``PORTAL`` trigger needs the helper client (``captive_lookup`` is not
    None) and, checked on the monitor's worker thread before each offer, a
    helper the bus can reach; without it the portal would open in-process on a
    URL a host VPN still routes.
    """
    from gatepath import portal_monitor  # noqa: PLC0415
    from gatepath.helper_reachability import HelperReachability  # noqa: PLC0415

    reachable = HelperReachability() if captive_lookup is not None else None

    def start(on_detected, **kwargs):
        return portal_monitor.start_nm_monitor(
            on_detected,
            captive_lookup=captive_lookup,
            helper_reachable=reachable,
            **kwargs,
        )

    return start


def _start_portal_monitoring(
    win,
    probe_url: Optional[str],
    *,
    start: Optional[Callable[..., "Monitor"]] = None,
    launcher_factory: Optional[Callable[..., object]] = None,
) -> "Monitor":
    """Wire *win* to a polling portal monitor and start it.

    Builds a :class:`PortalLauncher` bridging the monitor's detection callback
    to ``win.open_portal`` (guarded by ``win.is_session_active``), then starts a
    polling :class:`Monitor` via ``start_nm_monitor``. Returns the started
    monitor; the caller must keep the returned handle alive so the daemon-thread
    poller (and, transitively, the launcher bound into its callback) is not
    garbage-collected.

    ``start`` and ``launcher_factory`` are injectable for headless unit tests;
    they default to the real ``start_nm_monitor`` / ``PortalLauncher``. This
    function is gi-free to import — GTK is only touched when the launcher
    dispatches to the main loop at detection time.
    """
    from gatepath.portal_launcher import PortalLauncher  # noqa: PLC0415
    from gatepath.portal_monitor import (  # noqa: PLC0415
        NMRetriggerGate,
        start_nm_monitor,
    )

    start = start or start_nm_monitor
    launcher_factory = launcher_factory or PortalLauncher

    # One gate shared by both sides: the monitor consults it, and the launcher
    # spends it only once a window has really opened.
    gate = NMRetriggerGate()
    win.set_session_ended_callback(gate.note_session_ended)
    launcher = launcher_factory(
        open_portal=win.open_portal,
        is_session_active=win.is_session_active,
        on_opened=gate.consume,
        on_declined=gate.decline,
        on_skipped=gate.release,
    )
    return start(
        launcher.on_detected,
        probe_url=probe_url,
        gate=gate,
        is_session_active=win.is_session_active,
        on_nm_triggered=launcher.on_nm_detected,
    )


def run_app(*, probe_url: Optional[str] = None) -> None:
    """Import gi, construct Adw.Application, and run the GTK main loop.

    Raises ImportError with a friendly message if PyGObject is not installed.
    """
    try:
        import gi  # noqa: PLC0415

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gio  # noqa: PLC0415
    except (ImportError, ValueError) as exc:
        raise ImportError(
            "PyGObject with GTK 4 and libadwaita is required to run the Gatepath GUI.\n"
            "Install via: flatpak install com.ventouxlabs.Gatepath\n"
            f"Original error: {exc}"
        ) from exc

    from gatepath.window import GatepathWindow  # noqa: PLC0415

    isolation, captive_lookup = _try_build_isolation()
    # Read-only NM view for the MAC-handoff check; only meaningful when the
    # helper (and so the netns handoff) is in play.
    mac_source = None
    if isolation is not None:
        from gatepath.mac_handoff import NMDeviceMacSource  # noqa: PLC0415

        mac_source = NMDeviceMacSource()

    class GatepathApp(Adw.Application):
        def __init__(self) -> None:
            super().__init__(
                application_id="com.ventouxlabs.Gatepath",
                flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
            )
            self._probe_url = probe_url
            self._monitor: Optional[Monitor] = None

        def do_activate(self) -> None:  # type: ignore[override]
            win = self.get_active_window()
            if win is None:
                win = GatepathWindow(
                    application=self,
                    probe_url=self._probe_url,
                    isolation=isolation,
                    captive_interface_lookup=captive_lookup,
                    mac_source=mac_source,
                )
                # Start the portal monitor exactly once, when the window is
                # first created — do_activate can fire repeatedly. The handle is
                # retained on the app so the daemon-thread poller isn't GC'd.
                if self._monitor is None:
                    self._monitor = _start_portal_monitoring(
                        win, self._probe_url, start=_monitor_starter(captive_lookup)
                    )
            win.present()

    app = GatepathApp()
    exit_code = app.run(None)
    logger.info("Application exited with code %d", exit_code)
