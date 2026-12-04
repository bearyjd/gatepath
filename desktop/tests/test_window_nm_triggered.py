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
from gatepath.nm_retrigger_gate import Outcome
from gatepath.portal_launcher import build_detected_session
from gatepath.portal_monitor import (
    CaptiveInterfaceLookup,
    CaptiveReading,
    CaptiveState,
)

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

    def read_captive_state(self) -> CaptiveReading:
        if self._interface is None:
            return CaptiveReading(CaptiveState.UNKNOWN)
        return CaptiveReading(CaptiveState.CAPTIVE, self._interface)


class _Isolation:
    def __init__(self, result) -> None:
        self._result = result
        self.disengaged = 0
        self.engaged = 0
        self.engaged_interfaces: list = []
        self._never = threading.Event()

    def engage(self, url, interface, **_kw):
        self.engaged += 1
        self.engaged_interfaces.append(interface)
        return self._result

    def disengage(self):
        self.disengaged += 1

    def wait_for_subprocess(self):
        self._never.wait(5)


def _window(isolation, interface: Optional[str], *, vpn: bool = True, run_async=None):
    cls, app = _window_cls()
    win = cls(
        application=app,
        isolation=isolation,
        captive_interface_lookup=_Lookup(interface) if isolation is not None else None,
        nm_vpn_active=lambda: vpn,
        nm_run_async=run_async or (lambda work, done: done(work())),  # sync by default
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
        self.calls: list[Outcome] = []

    def __call__(self, outcome: Outcome) -> None:
        self.calls.append(outcome)


def _prompted(win, report: _Report) -> None:
    win.open_portal(
        URL, _session(), nm_triggered=True, report=report, nm_interface="wlan0"
    )


def _assert_refused_without_in_process(win, report: _Report) -> None:
    assert report.calls == [Outcome.DECLINED]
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
    assert report.calls == [Outcome.OPENED]
    assert win._mac_session == before + 1
    assert win._mac_banner.get_revealed() is False
    assert win._nm_prompt.get_revealed() is False
    assert win.is_session_active() is True


def test_dismissed_prompt_is_a_decline_and_does_not_engage() -> None:
    iso = _Isolation(EngageSuccess(netns_path="/run/netns/x", pid=7))
    win = _window(iso, "wlan0")
    report = _Report()
    _prompted(win, report)

    win._nm_prompt_ctl.on_expired()

    assert report.calls == [Outcome.DECLINED]
    assert iso.engaged == 0
    assert win._nm_prompt.get_revealed() is False


def test_open_portal_with_live_session_is_skipped_and_leaves_banners_alone() -> None:
    win = _window(_Isolation(EngageSuccess(netns_path="/x", pid=1)), "wlan0")
    win._controller.set_active(_session())
    win._mac_banner.set_revealed(True)
    before = win._mac_session
    report = _Report()

    _prompted(win, report)

    assert report.calls == [Outcome.SKIPPED]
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

    assert report.calls == [Outcome.SKIPPED]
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


def test_click_when_nm_no_longer_reports_portal_is_skipped_with_neutral_notice() -> None:
    iso = _Isolation(EngageSuccess(netns_path="/x", pid=1))
    win = _window(iso, None)
    report = _Report()
    _prompted(win, report)

    win._on_nm_prompt_clicked(win._nm_prompt)

    assert report.calls == [Outcome.SKIPPED]
    assert iso.engaged == 0
    assert win._vpn_banner.get_revealed() is True
    title = win._vpn_banner.get_title()
    assert "no longer detected" in title and "VPN" not in title


def test_click_time_vpn_recheck_skips_when_the_vpn_is_gone() -> None:
    iso = _Isolation(EngageSuccess(netns_path="/x", pid=1))
    win = _window(iso, "wlan0", vpn=False)
    report = _Report()
    _prompted(win, report)

    win._on_nm_prompt_clicked(win._nm_prompt)

    assert report.calls == [Outcome.SKIPPED]
    assert iso.engaged == 0
    assert "VPN" not in win._vpn_banner.get_title()


def test_exception_on_the_click_path_is_logged_declined_and_shown(caplog) -> None:
    import logging

    class _Exploding(_Isolation):
        def engage(self, *_a, **_kw):
            raise RuntimeError("dbus exploded")

    win = _window(_Exploding(None), "wlan0")
    report = _Report()
    _prompted(win, report)

    with caplog.at_level(logging.ERROR):
        win._on_nm_prompt_clicked(win._nm_prompt)  # must not raise into GTK

    assert report.calls == [Outcome.DECLINED]
    assert any(r.exc_info for r in caplog.records)
    assert win._vpn_banner.get_revealed() is True
    assert win.in_process_calls == []


def test_second_offer_is_skipped_and_never_stacks_over_a_pending_one() -> None:
    iso = _Isolation(EngageSuccess(netns_path="/x", pid=1))
    win = _window(iso, "wlan0")
    first, second = _Report(), _Report()
    _prompted(win, first)

    _prompted(win, second)

    assert second.calls == [Outcome.SKIPPED]
    assert first.calls == []
    assert win._nm_prompt.get_revealed() is True
    win._on_nm_prompt_clicked(win._nm_prompt)  # the first offer is still live
    assert first.calls == [Outcome.OPENED]


def test_closing_the_window_declines_a_pending_offer() -> None:
    win = _window(_Isolation(EngageSuccess(netns_path="/x", pid=1)), "wlan0")
    report = _Report()
    _prompted(win, report)

    win._on_close_request(win)

    assert report.calls == [Outcome.DECLINED]
    assert win._nm_prompt.get_revealed() is False


def test_a_probe_path_open_clears_a_pending_nm_prompt() -> None:
    iso = _Isolation(EngageSuccess(netns_path="/x", pid=1))
    win = _window(iso, "wlan0")
    report = _Report()
    _prompted(win, report)

    win.open_portal(URL, _session())  # probe path wins

    assert report.calls == [Outcome.SKIPPED]
    assert win._nm_prompt.get_revealed() is False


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


def test_click_time_requires_nm_to_still_name_the_offered_interface() -> None:
    iso = _Isolation(EngageSuccess(netns_path="/x", pid=1))
    win = _window(iso, "wlan1")  # NM now says wlan1; the offer was for wlan0
    report = _Report()
    _prompted(win, report)

    win._on_nm_prompt_clicked(win._nm_prompt)

    assert report.calls == [Outcome.SKIPPED]
    assert iso.engaged == 0


def test_the_offered_interface_is_the_one_engaged() -> None:
    iso = _Isolation(EngageSuccess(netns_path="/x", pid=1))
    win = _window(iso, "wlan0")
    _prompted(win, _Report())

    win._on_nm_prompt_clicked(win._nm_prompt)

    assert iso.engaged_interfaces == ["wlan0"]


def test_session_end_hook_fires_when_a_session_closes() -> None:
    from gatepath.portal_session import CloseReason

    win = _window(_Isolation(EngageSuccess(netns_path="/x", pid=1)), "wlan0")
    ended: list[int] = []
    win.set_session_ended_callback(lambda: ended.append(1))
    win._controller.set_active(_session())

    win._controller.close(CloseReason.USER_DISMISSED)

    assert ended == [1]


def test_result_arriving_after_the_window_closed_engages_nothing() -> None:
    jobs: list = []
    iso = _Isolation(EngageSuccess(netns_path="/x", pid=1))
    win = _window(iso, "wlan0", run_async=lambda work, done: jobs.append((work, done)))
    report = _Report()
    _prompted(win, report)
    win._on_nm_prompt_clicked(win._nm_prompt)  # the check is now in flight
    win._on_close_request(win)  # click then close

    _work, done = jobs[0]
    done(True)  # late result

    assert iso.engaged == 0
    assert report.calls == [Outcome.DECLINED]
    assert win._vpn_banner.get_revealed() is False


def test_session_end_hook_fires_after_the_helper_is_disengaged() -> None:
    from gatepath.portal_session import CloseReason

    events: list[str] = []

    class _Recording(_Isolation):
        def disengage(self):
            events.append("disengage")
            return super().disengage()

    iso = _Recording(EngageSuccess(netns_path="/x", pid=1))
    win = _window(iso, "wlan0")
    win.set_session_ended_callback(lambda: events.append("ended"))
    win._controller.set_active(_session())

    win._on_subprocess_done(CloseReason.PORTAL_COMPLETED)

    assert events == ["disengage", "ended"]
