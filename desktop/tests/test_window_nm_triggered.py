"""An NM-triggered open must stay inside the helper's netns.

The NM trigger exists because a host VPN hides the portal from the HTTP probe.
An in-process WebView would load through that same VPN route, so when the
helper is unavailable or refuses, the window must say so instead of falling
back. The probe-triggered path keeps its documented in-process fallback.
"""

from __future__ import annotations

import threading
from typing import Optional

import pytest

from gatepath.desktop_isolation import EngageRefused, EngageSuccess
from gatepath.portal_launcher import PortalLauncher, build_detected_session
from gatepath.portal_monitor import CaptiveInterfaceLookup, NMTriggeredUrl

URL = "http://check.example/"


def _window_cls():
    gi = pytest.importorskip("gi")
    try:
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw  # type: ignore[import-untyped]  # noqa: PLC0415
    except (ValueError, ImportError):
        pytest.skip("GTK 4 / libadwaita namespace unavailable")
    from gatepath.window import GatepathWindow  # noqa: PLC0415

    Adw.init()
    return GatepathWindow, Adw.Application(application_id="com.ventouxlabs.GatepathTest")


class _Lookup(CaptiveInterfaceLookup):
    def __init__(self, interface: Optional[str]) -> None:
        self._interface = interface

    def get_captive_interface(self) -> Optional[str]:
        return self._interface


class _Isolation:
    def __init__(self, result) -> None:
        self._result = result
        self.disengaged = 0
        self._never = threading.Event()

    def engage(self, *_a, **_kw):
        return self._result

    def disengage(self):
        self.disengaged += 1

    def wait_for_subprocess(self):
        self._never.wait(5)


def _window(isolation, interface: Optional[str]):
    cls, app = _window_cls()
    win = cls(
        application=app,
        isolation=isolation,
        captive_interface_lookup=_Lookup(interface) if isolation is not None else None,
    )
    win.in_process_calls = []
    win._open_portal_in_process = win.in_process_calls.append  # type: ignore[method-assign]
    return win


def _session():
    session = build_detected_session(URL, vpn_labels=["tun0"])
    assert session is not None
    return session


def _assert_refused_without_in_process(win, opened: bool) -> None:
    assert opened is False
    assert win.in_process_calls == []
    assert win.is_session_active() is False
    assert win._vpn_banner.get_revealed() is True


def test_nm_triggered_without_helper_does_not_open_in_process() -> None:
    win = _window(None, None)

    opened = win.open_portal(NMTriggeredUrl(URL), _session(), nm_triggered=True)

    _assert_refused_without_in_process(win, opened)


def test_nm_triggered_with_helper_refusal_does_not_open_in_process() -> None:
    iso = _Isolation(EngageRefused(stage="launch", reason="denied", detail=""))
    win = _window(iso, "wlan0")

    opened = win.open_portal(NMTriggeredUrl(URL), _session(), nm_triggered=True)

    _assert_refused_without_in_process(win, opened)
    assert iso.disengaged == 1


def test_nm_triggered_with_no_captive_interface_does_not_open_in_process() -> None:
    win = _window(_Isolation(EngageRefused(stage="setup", reason="x", detail="")), None)

    opened = win.open_portal(NMTriggeredUrl(URL), _session(), nm_triggered=True)

    _assert_refused_without_in_process(win, opened)


def test_probe_triggered_refusal_still_falls_back_in_process() -> None:
    win = _window(_Isolation(EngageRefused(stage="setup", reason="x", detail="")), "wlan0")

    opened = win.open_portal(URL, _session())

    assert opened is True
    assert win.in_process_calls == [URL]


def test_nm_triggered_open_bumps_mac_session_and_clears_mac_banner_like_probe() -> None:
    """The NM path goes launcher -> open_portal like the probe path, so it
    resets the MAC handoff state identically."""
    results = {}
    for label, url in (("probe", URL), ("nm", NMTriggeredUrl(URL))):
        iso = _Isolation(EngageSuccess(netns_path="/run/netns/x", pid=7))
        win = _window(iso, "wlan0")
        win._mac_banner.set_revealed(True)
        before = win._mac_session
        spent: list[int] = []
        launcher = PortalLauncher(
            win.open_portal,
            win.is_session_active,
            detect_vpn=lambda: ["tun0"],
            dispatch=lambda cb: cb(),
            on_opened=lambda: spent.append(1),
        )

        launcher.on_detected(url)

        results[label] = (win._mac_session - before, win._mac_banner.get_revealed())
        assert win.is_session_active() is True
        assert spent == ([1] if label == "nm" else [])

    assert results["nm"] == results["probe"] == (1, False)
