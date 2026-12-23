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
    CaptiveReading,
    CaptiveState,
    NMSignalMonitor,
    NMTriggered,
    start_nm_monitor,
    with_nm_portal_fallback,
)

CHECK_URL = "http://check.example/"


def _url(value):  # type: ignore[no-untyped-def]
    return value.url if isinstance(value, NMTriggered) else value


def _VPN() -> bool:
    return True


class _Lookup(CaptiveInterfaceLookup):
    def __init__(self, interface: Optional[str] = None, *, raises: bool = False) -> None:
        self._interface = interface
        self._raises = raises
        self.calls = 0

    def read_captive_state(self) -> CaptiveReading:
        self.calls += 1
        if self._raises:
            raise RuntimeError("NM unreachable")
        if self._interface is None:
            return CaptiveReading(CaptiveState.NOT_CAPTIVE, None, frozenset({"wlan0"}))
        return CaptiveReading(CaptiveState.CAPTIVE, self._interface, frozenset())


def test_probe_url_wins_over_the_nm_fallback() -> None:
    fn = with_nm_portal_fallback(
        lambda: "http://portal.example/login", _Lookup("wlan0"), CHECK_URL, vpn_active=_VPN,
        helper_reachable=lambda: True,
    )

    assert fn() == "http://portal.example/login"


def test_probe_none_and_nm_portal_returns_check_url() -> None:
    fn = with_nm_portal_fallback(
        lambda: None, _Lookup("wlan0"), CHECK_URL, vpn_active=_VPN,
        helper_reachable=lambda: True,
    )

    assert _url(fn()) == CHECK_URL


def test_probe_none_and_nm_not_captive_returns_none() -> None:
    fn = with_nm_portal_fallback(
        lambda: None, _Lookup(None), CHECK_URL, vpn_active=_VPN,
        helper_reachable=lambda: True,
    )

    assert fn() is None


def test_lookup_failure_is_swallowed() -> None:
    fn = with_nm_portal_fallback(
        lambda: None, _Lookup(raises=True), CHECK_URL, vpn_active=_VPN,
        helper_reachable=lambda: True,
    )

    assert fn() is None


def test_probe_exception_still_propagates_to_monitor() -> None:
    def boom() -> Optional[str]:
        raise RuntimeError("probe blew up")

    fn = with_nm_portal_fallback(
        boom, _Lookup("wlan0"), CHECK_URL, vpn_active=_VPN,
        helper_reachable=lambda: True,
    )

    with pytest.raises(RuntimeError):
        fn()


class _Signals:
    def __init__(self) -> None:
        self.callback: Optional[Callable[[], None]] = None

    def subscribe(self, callback: Callable[[], None], recheck=None):  # type: ignore[no-untyped-def]
        self.callback = callback

        class _Sub:
            def unsubscribe(self) -> None:
                pass

        return _Sub()


def test_start_nm_monitor_detects_when_probe_errors_but_nm_says_portal() -> None:
    signals = _Signals()
    detected: list[str] = []
    done = threading.Event()

    def on_nm(url: str) -> None:
        detected.append(url.url)
        done.set()

    # Port 1 on loopback: connection refused, so the probe errors (the
    # kill-switch / dead-tunnel shape).
    monitor = start_nm_monitor(
        lambda url: pytest.fail("a probe-path callback for an NM trigger"),
        probe_url="http://127.0.0.1:1/",
        signals_factory=lambda: signals,
        captive_lookup=_Lookup("wlan0"),
        vpn_active=_VPN,
        on_nm_triggered=on_nm,
        helper_reachable=lambda: True,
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


def test_no_vpn_means_no_nm_lookup_at_all(monkeypatch) -> None:
    monkeypatch.setattr("gatepath.vpn_detector.detect_vpn_interfaces", lambda: [])
    lookup = _Lookup("wlan0")
    fn = with_nm_portal_fallback(
        lambda: None, lookup, CHECK_URL,
        helper_reachable=lambda: True,
    )

    assert fn() is None
    assert lookup.calls == 0


def test_nm_trigger_requires_an_active_vpn_by_default(monkeypatch) -> None:
    """Without a VPN the probe is trustworthy; the NM trigger must not widen
    detection to non-VPN users."""
    monkeypatch.setattr("gatepath.vpn_detector.detect_vpn_interfaces", lambda: [])
    fn = with_nm_portal_fallback(
        lambda: None, _Lookup("wlan0"), CHECK_URL,
        helper_reachable=lambda: True,
    )

    assert fn() is None


def test_nm_trigger_fires_when_a_vpn_is_detected(monkeypatch) -> None:
    monkeypatch.setattr("gatepath.vpn_detector.detect_vpn_interfaces", lambda: ["tun0"])
    fn = with_nm_portal_fallback(
        lambda: None, _Lookup("wlan0"), CHECK_URL,
        helper_reachable=lambda: True,
    )

    assert _url(fn()) == CHECK_URL


def test_no_vpn_does_not_spend_the_episode(monkeypatch) -> None:
    """The VPN comes up after NM already said PORTAL: still unspent."""
    vpn = {"up": False}
    monkeypatch.setattr(
        "gatepath.vpn_detector.detect_vpn_interfaces",
        lambda: ["tun0"] if vpn["up"] else [],
    )
    fn = with_nm_portal_fallback(
        lambda: None, _Lookup("wlan0"), CHECK_URL,
        helper_reachable=lambda: True,
    )

    assert fn() is None
    vpn["up"] = True
    assert _url(fn()) == CHECK_URL


def test_start_nm_monitor_routes_probe_urls_to_the_plain_callback(monkeypatch) -> None:
    monkeypatch.setattr(
        "gatepath.portal_monitor._make_probe_fn",
        lambda url=None: (lambda: "http://portal.example/login"),
    )
    signals = _Signals()
    plain: list[str] = []
    nm: list[str] = []
    done = threading.Event()
    monitor = start_nm_monitor(
        lambda u: (plain.append(u), done.set()),
        probe_url="http://127.0.0.1:1/",
        signals_factory=lambda: signals,
        captive_lookup=_Lookup(None),
        vpn_active=_VPN,
        on_nm_triggered=nm.append,
        helper_reachable=lambda: True,
    )
    try:
        signals.callback()
        assert done.wait(10)
        assert plain == ["http://portal.example/login"]
        assert nm == []
    finally:
        monitor.stop()


def test_lookup_without_an_nm_callback_is_refused() -> None:
    with pytest.raises(ValueError):
        start_nm_monitor(
            print, signals_factory=lambda: _Signals(), captive_lookup=_Lookup("wlan0")
        )


def test_lookup_without_a_reachability_check_is_refused() -> None:
    """A caller that forgets the check must fail loudly, not offer blindly."""
    with pytest.raises(ValueError, match="helper_reachable"):
        start_nm_monitor(
            print,
            signals_factory=lambda: _Signals(),
            captive_lookup=_Lookup("wlan0"),
            on_nm_triggered=print,
        )
