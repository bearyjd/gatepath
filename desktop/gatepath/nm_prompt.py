"""Consent prompt for an NM-triggered portal open.

An NM-triggered detection never engages the netns helper by itself: it shows a
fixed-text banner with an "Open" button, and only a click proceeds. This
controller owns the pending offer and is GTK-free: the banner and timer are
injected, so the window supplies Adw/GLib and tests supply fakes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, Optional

from gatepath.nm_retrigger_gate import Outcome, OutcomeReport
from gatepath.portal_session import PortalSession

logger = logging.getLogger(__name__)

# Fixed text only: nothing network-supplied (URL, SSID, interface) is shown.
NM_PROMPT_TEXT = (
    "Sign-in page detected behind your VPN. Open it in the isolated window?"
)
NO_LONGER_DETECTED_TEXT = "The sign-in page is no longer detected."
COULD_NOT_CONFIRM_TEXT = "Could not confirm the sign-in page; try again."
# An unanswered prompt counts as a decline after this long.
NM_PROMPT_EXPIRY_SECONDS = 120


# The blocking click-time check (D-Bus, VPN probe) must finish within this.
NM_CHECK_TIMEOUT_SECONDS = 5


@dataclass(frozen=True)
class _Offer:
    url: str
    session: PortalSession
    report: Optional[OutcomeReport]
    interface: Optional[str]


class NMPromptController:
    """Holds at most one pending offer and resolves it exactly once.

    *check_still_valid(interface)* does blocking work (NM D-Bus, VPN probe), so
    it runs through *run_async(work, done)*: ``work`` off the main thread,
    ``done(result)`` back on it (``None`` = the work raised). The offer stays
    unresolved, so the gate's in-flight mark holds, until ``done`` or the
    check timeout, whichever comes first.
    """

    def __init__(
        self,
        *,
        banner,  # type: ignore[no-untyped-def]  # set_revealed(bool)
        schedule: Callable[[int, Callable[[], bool]], object],
        cancel: Callable[[object], None],
        is_session_active: Callable[[], bool],
        check_still_valid: Callable[[Optional[str]], bool],
        run_async: Callable[[Callable[[], bool], Callable[[Optional[bool]], None]], None],
        open_now: Callable[
            [str, PortalSession, Optional[OutcomeReport], Optional[str]], object
        ],
        show_notice: Callable[[str], None],
        show_refusal: Callable[[PortalSession], None],
        expiry_seconds: int = NM_PROMPT_EXPIRY_SECONDS,
        check_timeout_seconds: int = NM_CHECK_TIMEOUT_SECONDS,
    ) -> None:
        self._banner = banner
        self._schedule = schedule
        self._cancel = cancel
        self._is_session_active = is_session_active
        self._check = check_still_valid
        self._run_async = run_async
        self._open_now = open_now
        self._show_notice = show_notice
        self._show_refusal = show_refusal
        self._expiry = expiry_seconds
        self._check_timeout = check_timeout_seconds
        self._pending: Optional[_Offer] = None
        self._timer: object = None
        # Resolves the accepted offer whose click-time check is running, so
        # closing the window cannot leave it dangling.
        self._abort_check: Optional[Callable[[Outcome], None]] = None

    def offer(
        self,
        url: str,
        session: PortalSession,
        report: Optional[OutcomeReport],
        interface: Optional[str] = None,
    ) -> None:
        try:
            # Never stack: a second offer is skipped and leaves the pending
            # one, and its in-flight mark, untouched.
            if self._is_session_active() or self._pending is not None:
                _report(report, Outcome.SKIPPED)
                return
            self._pending = _Offer(url, session, report, interface)
            self._banner.set_revealed(True)
            logger.info("NM-triggered sign-in offer shown; waiting for consent")
            self._timer = self._schedule(self._expiry, self.on_expired)
        except Exception:  # noqa: BLE001 — a half-built offer must not linger.
            logger.exception("NM prompt could not be shown")
            self._take()
            _report(report, Outcome.DECLINED)

    def on_clicked(self, _banner: object = None) -> None:
        offer = self._take()
        if offer is None:
            return
        try:
            if self._is_session_active():
                _report(offer.report, Outcome.SKIPPED)
                return
            self._start_check(offer)
        except Exception:  # noqa: BLE001 — never let it escape into GTK.
            self._fail(offer)

    def on_expired(self) -> bool:
        """The prompt was not accepted in time: a decline, nothing engaged."""
        self._timer = None  # the source ends by returning False
        offer = self._take()
        if offer is not None:
            _report(offer.report, Outcome.DECLINED)
        return False

    def cancel_pending(self, outcome: Outcome) -> None:
        """Resolve a pending offer as *outcome* (window closed, probe-path open)."""
        offer = self._take()
        if offer is not None:
            _report(offer.report, outcome)
        abort, self._abort_check = self._abort_check, None
        if abort is not None:
            abort(outcome)

    def _start_check(self, offer: _Offer) -> None:
        resolved: list[bool] = []
        timer: list[object] = []

        def settle() -> bool:
            """Claim the resolution; False if something already resolved it."""
            if resolved:  # timeout, result and abort race: the first one wins
                return False
            resolved.append(True)
            self._abort_check = None
            if timer:
                self._cancel(timer[0])
            return True

        def abort(outcome: Outcome) -> None:
            if settle():
                _report(offer.report, outcome)

        def finish(result: Optional[bool]) -> None:
            if not settle():
                return
            try:
                self._finish(offer, result)
            except Exception:  # noqa: BLE001 — never let it escape into GTK.
                self._fail(offer)

        def on_timeout() -> bool:
            timer.clear()  # the source ends by returning False
            finish(None)
            return False

        timer.append(self._schedule(self._check_timeout, on_timeout))
        self._abort_check = abort
        self._run_async(lambda: self._check(offer.interface), finish)

    def _finish(self, offer: _Offer, result: Optional[bool]) -> None:
        if result is not True:
            # The reason for the offer is gone (False) or could not be
            # confirmed in time (None): not a decline, no budget.
            _report(offer.report, Outcome.SKIPPED)
            self._show_notice(
                NO_LONGER_DETECTED_TEXT if result is False else COULD_NOT_CONFIRM_TEXT
            )
        elif self._is_session_active():
            _report(offer.report, Outcome.SKIPPED)
        else:
            self._open_now(offer.url, offer.session, offer.report, offer.interface)

    def _fail(self, offer: _Offer) -> None:
        logger.exception("NM-triggered open failed after the user accepted")
        _report(offer.report, Outcome.DECLINED)
        self._show_refusal(offer.session)

    def _take(self) -> Optional[_Offer]:
        offer, self._pending = self._pending, None
        self._banner.set_revealed(False)
        if self._timer is not None:
            self._cancel(self._timer)
            self._timer = None
        return offer


def _report(report: Optional[OutcomeReport], outcome: Outcome) -> None:
    if report is not None:
        report(outcome)
