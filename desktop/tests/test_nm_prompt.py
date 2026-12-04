"""NMPromptController: the consent prompt, with fake banner/timer/threads."""

from __future__ import annotations

import logging


from gatepath.nm_prompt import NMPromptController
from gatepath.nm_retrigger_gate import Outcome
from gatepath.portal_launcher import build_detected_session


class _Banner:
    def __init__(self) -> None:
        self.revealed = False

    def set_revealed(self, value: bool) -> None:
        self.revealed = value


class _Rig:
    """A controller whose async check and timers are driven by the test."""

    def __init__(self, **overrides) -> None:  # type: ignore[no-untyped-def]
        self.banner = _Banner()
        self.reports: list[Outcome] = []
        self.opened: list[tuple] = []
        self.notices: list[str] = []
        self.refusals = 0
        self.timers: list = []
        self.async_jobs: list = []
        self.check_args: list = []
        kw = dict(
            banner=self.banner,
            schedule=self._schedule,
            cancel=lambda h: h.update(cancelled=True),
            is_session_active=lambda: False,
            check_still_valid=self._check,
            run_async=lambda work, done: self.async_jobs.append((work, done)),
            open_now=lambda url, session, report, iface: self.opened.append(
                (url, iface)
            ),
            show_notice=self.notices.append,
            show_refusal=lambda s: setattr(self, "refusals", self.refusals + 1),
        )
        kw.update(overrides)
        self.ctl = NMPromptController(**kw)

    def _schedule(self, seconds, callback):  # type: ignore[no-untyped-def]
        handle = {"seconds": seconds, "cb": callback, "cancelled": False}
        self.timers.append(handle)
        return handle

    def _check(self, interface):  # type: ignore[no-untyped-def]
        self.check_args.append(interface)
        return True

    def session(self):  # type: ignore[no-untyped-def]
        s = build_detected_session("http://check.example/", vpn_labels=["tun0"])
        assert s is not None
        return s

    def offer(self, interface="wlan0") -> None:
        self.ctl.offer("http://check.example/", self.session(), self.reports.append, interface)


def test_revealing_the_offer_logs_one_fixed_info_line(caplog) -> None:
    """The e2e harness reads this line as evidence the banner was revealed; it
    carries no URL, SSID or interface."""
    rig = _Rig()
    with caplog.at_level(logging.INFO, logger="gatepath.nm_prompt"):
        rig.offer()

    assert rig.banner.revealed
    lines = [r.getMessage() for r in caplog.records if r.name == "gatepath.nm_prompt"]
    assert lines == ["NM-triggered sign-in offer shown; waiting for consent"]


def test_a_skipped_offer_logs_no_offer_line(caplog) -> None:
    rig = _Rig(is_session_active=lambda: True)
    with caplog.at_level(logging.INFO, logger="gatepath.nm_prompt"):
        rig.offer()

    assert not rig.banner.revealed
    assert rig.reports == [Outcome.SKIPPED]
    assert not [r for r in caplog.records if "offer shown" in r.getMessage()]


def test_click_check_runs_off_the_calling_thread_and_the_offer_stays_unresolved() -> None:
    rig = _Rig()
    rig.offer()

    rig.ctl.on_clicked()

    assert len(rig.async_jobs) == 1  # the blocking check was handed to a worker
    assert rig.opened == [] and rig.reports == []  # still in flight meanwhile
    work, done = rig.async_jobs[0]
    assert work() is True
    done(True)
    assert rig.opened == [("http://check.example/", "wlan0")]


def test_check_receives_the_offered_interface_and_engage_uses_it() -> None:
    rig = _Rig()
    rig.offer("wlan7")
    rig.ctl.on_clicked()
    work, done = rig.async_jobs[0]
    work()
    done(True)

    assert rig.check_args == ["wlan7"]
    assert rig.opened[0][1] == "wlan7"


def test_check_timeout_is_skipped_with_a_neutral_notice_and_late_result_ignored() -> None:
    rig = _Rig()
    rig.offer()
    rig.ctl.on_clicked()
    _work, done = rig.async_jobs[0]
    timeout = rig.timers[-1]

    timeout["cb"]()  # the check hung
    done(True)  # ...and finishes late

    assert rig.reports == [Outcome.SKIPPED]
    assert rig.opened == []
    assert rig.notices and "VPN" not in rig.notices[0]
    assert "Could not confirm" in rig.notices[0]


def test_failed_check_is_skipped_with_a_neutral_notice() -> None:
    rig = _Rig()
    rig.offer()
    rig.ctl.on_clicked()
    _work, done = rig.async_jobs[0]

    done(False)

    assert rig.reports == [Outcome.SKIPPED]
    assert rig.opened == []
    assert "no longer detected" in rig.notices[0]


def test_worker_exception_is_a_skip_not_a_crash() -> None:
    rig = _Rig()
    rig.offer()
    rig.ctl.on_clicked()
    work, done = rig.async_jobs[0]
    rig._check = None  # noqa: SLF001

    done(None)  # the runner maps a raising check to None

    assert rig.reports == [Outcome.SKIPPED]
    assert "Could not confirm" in rig.notices[0]


def test_timer_setup_failure_declines_and_leaves_no_pending_offer(caplog) -> None:
    def boom(seconds, callback):  # type: ignore[no-untyped-def]
        raise RuntimeError("no main loop")

    rig = _Rig(schedule=boom)

    with caplog.at_level(logging.ERROR):
        rig.offer()

    assert rig.reports == [Outcome.DECLINED]
    assert rig.banner.revealed is False
    rig2 = _Rig()
    rig2.offer()
    assert rig2.banner.revealed is True


def test_is_session_active_raising_on_click_is_a_decline() -> None:
    state = {"raise": False}

    def active() -> bool:
        if state["raise"]:
            raise RuntimeError("controller gone")
        return False

    rig = _Rig(is_session_active=active)
    rig.offer()
    state["raise"] = True

    rig.ctl.on_clicked()

    assert rig.reports == [Outcome.DECLINED]
    assert rig.refusals == 1


def test_expiry_declines_without_the_window() -> None:
    rig = _Rig()
    rig.offer()

    assert rig.ctl.on_expired() is False

    assert rig.reports == [Outcome.DECLINED]
    assert rig.banner.revealed is False


def test_session_started_between_click_and_result_engages_nothing() -> None:
    state = {"active": False}
    rig = _Rig(is_session_active=lambda: state["active"])
    rig.offer()
    rig.ctl.on_clicked()
    _work, done = rig.async_jobs[0]

    state["active"] = True  # a probe-path session started meanwhile
    done(True)

    assert rig.opened == []
    assert rig.reports == [Outcome.SKIPPED]


def test_close_while_the_check_is_in_flight_resolves_once_and_engages_nothing() -> None:
    rig = _Rig()
    rig.offer()
    rig.ctl.on_clicked()
    _work, done = rig.async_jobs[0]

    rig.ctl.cancel_pending(Outcome.DECLINED)  # the window closed
    done(True)  # the result arrives afterwards

    assert rig.opened == []
    assert rig.reports == [Outcome.DECLINED]
    assert rig.notices == []
