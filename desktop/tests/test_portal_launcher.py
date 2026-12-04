"""Unit tests for the portal-launcher seam.

Every collaborator (``open_portal``, ``is_session_active``, ``detect_vpn``,
``dispatch``) is injectable, so these tests exercise the full detection→open
wiring with no GTK and no network. The dispatch stand-in records the scheduled
callbacks and lets a test drive them explicitly, mirroring the way the real
``GLib.idle_add`` would run them on the GTK main loop.
"""

from __future__ import annotations

from typing import Callable, List, Tuple

from gatepath import portal_launcher
from gatepath.portal_session import PortalPhase, PortalSession


class _RecordingDispatch:
    """A stand-in for ``GLib.idle_add`` that records each scheduled callback.

    The launcher schedules a zero-arg callback; this records it so a test can
    drive it deterministically (simulating the main loop) and assert on the
    side effects.
    """

    def __init__(self) -> None:
        self.callbacks: List[Callable[[], object]] = []

    def __call__(self, callback: Callable[[], object]) -> bool:
        self.callbacks.append(callback)
        return False

    def drive_all(self) -> None:
        for callback in list(self.callbacks):
            callback()


class _RecordingWindow:
    """Records ``open_portal`` calls."""

    def __init__(self) -> None:
        self.calls: List[Tuple[str, PortalSession]] = []

    def open_portal(self, portal_url: str, active_session: PortalSession) -> None:
        self.calls.append((portal_url, active_session))


# ---------------------------------------------------------------------------
# build_detected_session — pure, no gi, no I/O.
# ---------------------------------------------------------------------------


def test_build_detected_session_reaches_active_with_parsed_domain() -> None:
    session = portal_launcher.build_detected_session(
        "http://portal.example.net/login?x=1",
        vpn_labels=[],
    )

    assert session is not None
    assert session.phase is PortalPhase.ACTIVE
    assert session.portal_url == "http://portal.example.net/login?x=1"
    assert session.portal_domain == "portal.example.net"
    assert session.session_opened_utc is not None


def test_build_detected_session_carries_vpn_labels_but_does_not_claim_a_banner() -> None:
    labels = ["tun0 (unknown)", "tailscale0 (full_tunnel)"]
    session = portal_launcher.build_detected_session(
        "http://10.0.0.1/",
        vpn_labels=labels,
    )

    assert session is not None
    assert session.vpn_interfaces_detected == labels
    # The launcher never shows a banner; the window flips this when it does.
    assert session.vpn_warning_shown is False


def test_build_detected_session_empty_vpn_labels_no_warning() -> None:
    session = portal_launcher.build_detected_session(
        "http://10.0.0.1/",
        vpn_labels=[],
    )

    assert session is not None
    assert session.vpn_interfaces_detected == []
    assert session.vpn_warning_shown is False


def test_build_detected_session_domain_falls_back_to_hostname_with_port() -> None:
    session = portal_launcher.build_detected_session(
        "http://portal.example.net:8080/login",
        vpn_labels=[],
    )

    assert session is not None
    # netloc includes the port; that is the portal_domain we carry.
    assert session.portal_domain == "portal.example.net:8080"


# ---------------------------------------------------------------------------
# PortalLauncher.on_detected — the daemon-thread callback.
# ---------------------------------------------------------------------------


def test_on_detected_happy_path_schedules_open_once() -> None:
    window = _RecordingWindow()
    dispatch = _RecordingDispatch()
    launcher = portal_launcher.PortalLauncher(
        window.open_portal,
        lambda: False,
        detect_vpn=lambda: [],
        dispatch=dispatch,
    )

    launcher.on_detected("http://portal.example.net/login")

    # One scheduled callback, nothing opened until the main loop runs it.
    assert len(dispatch.callbacks) == 1
    assert window.calls == []

    dispatch.drive_all()

    assert len(window.calls) == 1
    url, session = window.calls[0]
    assert url == "http://portal.example.net/login"
    assert session.phase is PortalPhase.ACTIVE
    assert session.portal_domain == "portal.example.net"


def test_on_detected_reentrancy_guard_blocks_second_open() -> None:
    window = _RecordingWindow()
    dispatch = _RecordingDispatch()
    launcher = portal_launcher.PortalLauncher(
        window.open_portal,
        lambda: True,  # A session is already live.
        detect_vpn=lambda: [],
        dispatch=dispatch,
    )

    launcher.on_detected("http://portal.example.net/login")

    # Neither dispatch nor open_portal fires while a session is active.
    assert dispatch.callbacks == []
    assert window.calls == []


def test_on_detected_relaunches_after_session_closes() -> None:
    window = _RecordingWindow()
    dispatch = _RecordingDispatch()
    active_flags = iter([True, False])
    launcher = portal_launcher.PortalLauncher(
        window.open_portal,
        lambda: next(active_flags),
        detect_vpn=lambda: [],
        dispatch=dispatch,
    )

    # First poll: session active -> no launch.
    launcher.on_detected("http://portal.example.net/login")
    assert dispatch.callbacks == []

    # Second poll after the session closed -> launches.
    launcher.on_detected("http://portal.example.net/login")
    dispatch.drive_all()

    assert len(window.calls) == 1
    assert window.calls[0][0] == "http://portal.example.net/login"


def test_on_detected_vpn_detect_failure_degrades_to_empty_labels() -> None:
    window = _RecordingWindow()
    dispatch = _RecordingDispatch()

    def boom() -> list[str]:
        raise OSError("if_nameindex failed")

    launcher = portal_launcher.PortalLauncher(
        window.open_portal,
        lambda: False,
        detect_vpn=boom,
        dispatch=dispatch,
    )

    launcher.on_detected("http://portal.example.net/login")
    dispatch.drive_all()

    assert len(window.calls) == 1
    _url, session = window.calls[0]
    assert session.vpn_interfaces_detected == []
    assert session.vpn_warning_shown is False


def test_on_detected_carries_vpn_labels_into_session() -> None:
    window = _RecordingWindow()
    dispatch = _RecordingDispatch()
    labels = ["wg0 (unknown)"]
    launcher = portal_launcher.PortalLauncher(
        window.open_portal,
        lambda: False,
        detect_vpn=lambda: labels,
        dispatch=dispatch,
    )

    launcher.on_detected("http://portal.example.net/login")
    dispatch.drive_all()

    _url, session = window.calls[0]
    assert session.vpn_interfaces_detected == labels
    # The launcher never shows a banner; the window flips this when it does.
    assert session.vpn_warning_shown is False


def test_driven_callback_returns_false_so_idle_add_would_not_repeat() -> None:
    window = _RecordingWindow()
    dispatch = _RecordingDispatch()
    launcher = portal_launcher.PortalLauncher(
        window.open_portal,
        lambda: False,
        detect_vpn=lambda: [],
        dispatch=dispatch,
    )

    launcher.on_detected("http://portal.example.net/login")
    (callback,) = dispatch.callbacks
    assert callback() is False


def test_on_detected_never_raises_when_guard_predicate_raises() -> None:
    """The outer guard runs on the monitor's daemon thread, whose loop logs and
    continues — so ``on_detected`` must swallow even an exception from
    ``is_session_active`` rather than let it escape and kill the poller.
    """
    window = _RecordingWindow()
    dispatch = _RecordingDispatch()

    def _boom() -> bool:
        raise RuntimeError("guard exploded")

    launcher = portal_launcher.PortalLauncher(
        window.open_portal,
        _boom,
        detect_vpn=lambda: [],
        dispatch=dispatch,
    )

    # Must not raise; and nothing was scheduled because the guard blew up first.
    launcher.on_detected("http://portal.example.net/login")
    assert dispatch.callbacks == []
    assert window.calls == []


def test_on_detected_never_raises_when_open_portal_raises() -> None:
    """A failure inside the scheduled main-loop callback surfaces when the
    dispatch drives it — but ``on_detected`` itself (worker thread) returns
    cleanly, having only *scheduled* the call.
    """
    window = _RecordingWindow()

    def _raising_dispatch(callback: Callable[[], object]) -> bool:
        # Simulate the callback being run on the main loop and blowing up there.
        callback()
        return False

    def _open_that_raises(url: str, session: PortalSession) -> None:
        raise RuntimeError("open_portal exploded on the main loop")

    launcher = portal_launcher.PortalLauncher(
        _open_that_raises,
        lambda: False,
        detect_vpn=lambda: [],
        dispatch=_raising_dispatch,
    )

    # The worker-thread entry point must not propagate the main-loop failure.
    launcher.on_detected("http://portal.example.net/login")
    assert window.calls == []  # _open_that_raises never records a success


# ---------------------------------------------------------------------------
# NM-triggered detections: outcome reporting (explicit entry point, no URL tag).
# ---------------------------------------------------------------------------


class _Outcomes:
    def __init__(self) -> None:
        self.calls: List[tuple] = []

    def opened(self, offer_id: int) -> None:
        self.calls.append(("opened", offer_id))

    def declined(self, offer_id: int) -> None:
        self.calls.append(("declined", offer_id))

    def skipped(self, offer_id: int) -> None:
        self.calls.append(("skipped", offer_id))


def _trigger(offer_id: int = 7):
    from gatepath.portal_monitor import NMTriggered  # noqa: PLC0415

    return NMTriggered("http://check.example/", offer_id, "wlan0")


def _nm_launcher(open_portal, *, active=lambda: False, outcomes=None, detect_vpn=None):
    outcomes = outcomes or _Outcomes()
    launcher = portal_launcher.PortalLauncher(
        open_portal,
        active,
        detect_vpn=detect_vpn or (lambda: ["tun0"]),
        dispatch=lambda cb: cb(),
        on_opened=outcomes.opened,
        on_declined=outcomes.declined,
        on_skipped=outcomes.skipped,
    )
    return launcher, outcomes


def test_nm_detection_passes_explicit_flag_and_report_to_open_portal() -> None:
    from gatepath.nm_retrigger_gate import Outcome  # noqa: PLC0415

    seen: dict = {}

    def open_portal(url, session, *, nm_triggered=False, report=None, nm_interface=None):
        seen.update(url=url, nm=nm_triggered, report=report, iface=nm_interface)

    launcher, outcomes = _nm_launcher(open_portal)

    launcher.on_nm_detected(_trigger())
    assert seen["iface"] == "wlan0"
    seen["report"](Outcome.OPENED)

    assert seen["nm"] is True
    assert seen["url"] == "http://check.example/"
    assert outcomes.calls == [("opened", 7)]


def test_plain_detection_is_never_nm_triggered() -> None:
    seen: dict = {}

    def open_portal(url, session, **kw):
        seen.update(kw)

    launcher, outcomes = _nm_launcher(open_portal)

    launcher.on_detected("http://portal.example/login")

    assert seen == {}
    assert outcomes.calls == []


def test_report_maps_each_outcome_once_bound_to_its_offer_id() -> None:
    from gatepath.nm_retrigger_gate import Outcome  # noqa: PLC0415

    reports: list = []

    def open_portal(url, session, *, nm_triggered=False, report=None, nm_interface=None):
        reports.append(report)

    launcher, outcomes = _nm_launcher(open_portal)
    launcher.on_nm_detected(_trigger(41))
    report = reports[0]
    report(Outcome.DECLINED)
    report(Outcome.OPENED)  # a second report is ignored

    assert outcomes.calls == [("declined", 41)]


def test_nm_detection_with_active_session_is_skipped_not_a_strike() -> None:
    launcher, outcomes = _nm_launcher(lambda *a, **k: None, active=lambda: True)

    launcher.on_nm_detected(_trigger())

    assert outcomes.calls == [("skipped", 7)]


def test_nm_session_becoming_active_before_the_main_loop_is_skipped() -> None:
    state = {"active": False}
    scheduled: List[Callable[[], object]] = []
    opened: list = []
    outcomes = _Outcomes()
    launcher = portal_launcher.PortalLauncher(
        lambda *a, **k: opened.append(1),
        lambda: state["active"],
        detect_vpn=lambda: [],
        dispatch=lambda cb: scheduled.append(cb) or False,
        on_skipped=outcomes.skipped,
        on_declined=outcomes.declined,
    )

    launcher.on_nm_detected(_trigger())
    state["active"] = True  # a probe-path session won the race
    scheduled[0]()

    assert opened == []
    assert outcomes.calls == [("skipped", 7)]


def test_nm_build_failure_is_declined(monkeypatch) -> None:
    launcher, outcomes = _nm_launcher(lambda *a, **k: None)
    monkeypatch.setattr(portal_launcher, "build_detected_session", lambda *a, **k: None)

    launcher.on_nm_detected(_trigger())

    assert outcomes.calls == [("declined", 7)]


def test_nm_open_portal_exception_is_logged_declined_once_and_not_reraised(caplog) -> None:
    import logging  # noqa: PLC0415

    def boom(*a, **k):
        raise RuntimeError("helper blew up")

    launcher, outcomes = _nm_launcher(boom)

    with caplog.at_level(logging.ERROR):
        launcher.on_nm_detected(_trigger())  # inline dispatch: must not raise

    assert outcomes.calls == [("declined", 7)]
    assert any(r.exc_info for r in caplog.records)


def test_nm_failure_before_dispatch_is_declined() -> None:
    def boom() -> list:
        raise RuntimeError("x")

    launcher, outcomes = _nm_launcher(lambda *a, **k: None, active=boom)

    launcher.on_nm_detected(_trigger())

    assert outcomes.calls == [("declined", 7)]
