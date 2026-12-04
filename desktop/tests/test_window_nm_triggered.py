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
from gatepath.portal_launcher import build_detected_session
from gatepath.portal_monitor import CaptiveInterfaceLookup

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
        self.engaged = 0
        self._never = threading.Event()

    def engage(self, *_a, **_kw):
        self.engaged += 1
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


class _Report:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, outcome: str) -> None:
        self.calls.append(outcome)


def _prompted(win, report: _Report) -> None:
    win.open_portal(URL, _session(), nm_triggered=True, report=report)


def _assert_refused_without_in_process(win, report: _Report) -> None:
    assert report.calls == ["declined"]
    assert win.in_process_calls == []
    assert win.is_session_active() is False
    assert win._vpn_banner.get_revealed() is True


def test_nm_trigger_only_prompts_and_never_engages_by_itself() -> None:
    iso = _Isolation(EngageSuccess(netns_path="/run/netns/x", pid=7))
    win = _window(iso, "wlan0")
    report = _Report()
    before = win._mac_session

    _prompted(win, report)

    assert iso.engaged == 0
    assert report.calls == []
    assert win._mac_session == before
    assert win._nm_prompt.get_revealed() is True
    assert win.is_session_active() is False


def test_prompt_text_is_fixed_and_carries_no_network_strings() -> None:
    win = _window(_Isolation(EngageSuccess(netns_path="/x", pid=1)), "wlan0")
    session = build_detected_session("http://evil.example/<b>login</b>", vpn_labels=["tun<0>"])

    win.open_portal(
        "http://evil.example/<b>login</b>", session, nm_triggered=True, report=_Report()
    )

    title = win._nm_prompt.get_title()
    assert "evil" not in title and "tun" not in title and "<b>" not in title
    assert "Open it in the isolated window?" in title


def test_clicking_open_engages_and_reports_opened() -> None:
    iso = _Isolation(EngageSuccess(netns_path="/run/netns/x", pid=7))
    win = _window(iso, "wlan0")
    report = _Report()
    win._mac_banner.set_revealed(True)
    before = win._mac_session
    _prompted(win, report)

    win._on_nm_prompt_clicked(win._nm_prompt)

    assert iso.engaged == 1
    assert report.calls == ["opened"]
    assert win._mac_session == before + 1
    assert win._mac_banner.get_revealed() is False
    assert win._nm_prompt.get_revealed() is False
    assert win.is_session_active() is True


def test_dismissed_prompt_is_a_decline_and_does_not_engage() -> None:
    iso = _Isolation(EngageSuccess(netns_path="/run/netns/x", pid=7))
    win = _window(iso, "wlan0")
    report = _Report()
    _prompted(win, report)

    win._on_nm_prompt_expired()

    assert report.calls == ["declined"]
    assert iso.engaged == 0
    assert win._nm_prompt.get_revealed() is False


def test_open_portal_with_live_session_is_skipped_and_leaves_banners_alone() -> None:
    win = _window(_Isolation(EngageSuccess(netns_path="/x", pid=1)), "wlan0")
    win._controller.set_active(_session())
    win._mac_banner.set_revealed(True)
    before = win._mac_session
    report = _Report()

    _prompted(win, report)

    assert report.calls == ["skipped"]
    assert win._mac_banner.get_revealed() is True
    assert win._mac_session == before
    assert win._nm_prompt.get_revealed() is False


def test_click_after_a_probe_session_started_is_skipped() -> None:
    iso = _Isolation(EngageSuccess(netns_path="/x", pid=1))
    win = _window(iso, "wlan0")
    report = _Report()
    _prompted(win, report)
    win._controller.set_active(_session())  # the probe path won the race

    win._on_nm_prompt_clicked(win._nm_prompt)

    assert report.calls == ["skipped"]
    assert iso.engaged == 0


def test_click_without_helper_does_not_open_in_process() -> None:
    win = _window(None, None)
    report = _Report()
    _prompted(win, report)

    win._on_nm_prompt_clicked(win._nm_prompt)

    _assert_refused_without_in_process(win, report)


def test_click_with_helper_refusal_does_not_open_in_process() -> None:
    iso = _Isolation(EngageRefused(stage="launch", reason="denied", detail=""))
    win = _window(iso, "wlan0")
    report = _Report()
    _prompted(win, report)

    win._on_nm_prompt_clicked(win._nm_prompt)

    _assert_refused_without_in_process(win, report)
    assert iso.disengaged == 1


def test_click_with_no_captive_interface_does_not_open_in_process() -> None:
    win = _window(_Isolation(EngageRefused(stage="setup", reason="x", detail="")), None)
    report = _Report()
    _prompted(win, report)

    win._on_nm_prompt_clicked(win._nm_prompt)

    _assert_refused_without_in_process(win, report)


def test_probe_triggered_refusal_still_falls_back_in_process() -> None:
    win = _window(_Isolation(EngageRefused(stage="setup", reason="x", detail="")), "wlan0")

    opened = win.open_portal(URL, _session())

    assert opened is True
    assert win.in_process_calls == [URL]


def test_nm_path_resets_mac_session_and_banner_like_the_probe_path() -> None:
    """Both paths end in the same open: the counter bumps and the MAC banner
    clears (for NM, at the click)."""
    results = {}
    for label in ("probe", "nm"):
        iso = _Isolation(EngageSuccess(netns_path="/run/netns/x", pid=7))
        win = _window(iso, "wlan0")
        win._mac_banner.set_revealed(True)
        before = win._mac_session
        if label == "probe":
            win.open_portal(URL, _session())
        else:
            _prompted(win, _Report())
            win._on_nm_prompt_clicked(win._nm_prompt)
        results[label] = (win._mac_session - before, win._mac_banner.get_revealed())
        assert win.is_session_active() is True

    assert results["nm"] == results["probe"] == (1, False)
