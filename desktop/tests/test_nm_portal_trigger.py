"""NM per-device ``Ip4Connectivity == PORTAL`` as the portal trigger.

A host VPN (full tunnel / kill switch) makes the unbound HTTP probe either
error or return 204, so it never reports a portal. NetworkManager's per-device
verdict is read in the host netns and is unaffected, so when the probe finds
nothing but NM flags a Wi-Fi device captive, the monitor must still report a
portal — with the plain check URL, which the netns WebView opens in-netns.
"""

from __future__ import annotations

import threading
from typing import Callable, Optional

import pytest

from gatepath.portal_monitor import (
    CaptiveInterfaceLookup,
    NMSignalMonitor,
    start_nm_monitor,
    with_nm_portal_fallback,
)

CHECK_URL = "http://check.example/"


class _Lookup(CaptiveInterfaceLookup):
    def __init__(self, interface: Optional[str] = None, *, raises: bool = False) -> None:
        self._interface = interface
        self._raises = raises
        self.calls = 0

    def get_captive_interface(self) -> Optional[str]:
        self.calls += 1
        if self._raises:
            raise RuntimeError("NM unreachable")
        return self._interface


def test_probe_url_wins_over_the_nm_fallback() -> None:
    fn = with_nm_portal_fallback(
        lambda: "http://portal.example/login", _Lookup("wlan0"), CHECK_URL
    )

    assert fn() == "http://portal.example/login"


def test_probe_none_and_nm_portal_returns_check_url() -> None:
    fn = with_nm_portal_fallback(lambda: None, _Lookup("wlan0"), CHECK_URL)

    assert fn() == CHECK_URL


def test_probe_none_and_nm_not_captive_returns_none() -> None:
    fn = with_nm_portal_fallback(lambda: None, _Lookup(None), CHECK_URL)

    assert fn() is None


def test_lookup_failure_is_swallowed() -> None:
    fn = with_nm_portal_fallback(lambda: None, _Lookup(raises=True), CHECK_URL)

    assert fn() is None


def test_probe_exception_still_propagates_to_monitor() -> None:
    def boom() -> Optional[str]:
        raise RuntimeError("probe blew up")

    fn = with_nm_portal_fallback(boom, _Lookup("wlan0"), CHECK_URL)

    with pytest.raises(RuntimeError):
        fn()


class _Signals:
    def __init__(self) -> None:
        self.callback: Optional[Callable[[], None]] = None

    def subscribe(self, callback: Callable[[], None]):
        self.callback = callback

        class _Sub:
            def unsubscribe(self) -> None:
                pass

        return _Sub()


def test_start_nm_monitor_detects_when_probe_errors_but_nm_says_portal() -> None:
    signals = _Signals()
    detected: list[str] = []
    done = threading.Event()

    def on_detected(url: str) -> None:
        detected.append(url)
        done.set()

    # Port 1 on loopback: connection refused, so the probe errors (the
    # kill-switch / dead-tunnel shape).
    monitor = start_nm_monitor(
        on_detected,
        probe_url="http://127.0.0.1:1/",
        signals_factory=lambda: signals,
        captive_lookup=_Lookup("wlan0"),
    )
    try:
        assert isinstance(monitor, NMSignalMonitor)
        assert signals.callback is not None
        signals.callback()
        assert done.wait(10)
        assert detected == ["http://127.0.0.1:1/"]
    finally:
        monitor.stop()


def test_start_nm_monitor_without_lookup_has_no_nm_trigger() -> None:
    """No lookup (Flatpak, no helper): the NM trigger would open a WebView the
    VPN still routes, so only the probe may trigger."""
    signals = _Signals()
    detected: list[str] = []
    monitor = start_nm_monitor(
        detected.append,
        probe_url="http://127.0.0.1:1/",
        signals_factory=lambda: signals,
    )
    try:
        assert signals.callback is not None
        signals.callback()
        monitor._worker.join(10)  # noqa: SLF001
        assert detected == []
    finally:
        monitor.stop()
