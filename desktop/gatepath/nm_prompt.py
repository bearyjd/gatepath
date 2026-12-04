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
# An unanswered prompt counts as a decline after this long.
NM_PROMPT_EXPIRY_SECONDS = 120


@dataclass(frozen=True)
class _Offer:
    url: str
    session: PortalSession
    report: Optional[OutcomeReport]


class NMPromptController:
    """Holds at most one pending offer and resolves it exactly once."""

    def __init__(
        self,
        *,
        banner,  # type: ignore[no-untyped-def]  # set_revealed(bool)
        schedule: Callable[[int, Callable[[], bool]], object],
        cancel: Callable[[object], None],
        is_session_active: Callable[[], bool],
        vpn_active: Callable[[], bool],
        still_captive: Callable[[], bool],
        open_now: Callable[[str, PortalSession, Optional[OutcomeReport]], object],
        show_notice: Callable[[str], None],
        show_refusal: Callable[[PortalSession], None],
        expiry_seconds: int = NM_PROMPT_EXPIRY_SECONDS,
    ) -> None:
        self._banner = banner
        self._schedule = schedule
        self._cancel = cancel
        self._is_session_active = is_session_active
        self._vpn_active = vpn_active
        self._still_captive = still_captive
        self._open_now = open_now
        self._show_notice = show_notice
        self._show_refusal = show_refusal
        self._expiry = expiry_seconds
        self._pending: Optional[_Offer] = None
        self._timer: object = None

    def offer(
        self, url: str, session: PortalSession, report: Optional[OutcomeReport]
    ) -> None:
        # Never stack: a second offer is skipped and leaves the pending one,
        # and its in-flight mark, untouched.
        if self._is_session_active() or self._pending is not None:
            _report(report, Outcome.SKIPPED)
            return
        self._pending = _Offer(url, session, report)
        self._banner.set_revealed(True)
        self._timer = self._schedule(self._expiry, self.on_expired)

    def on_clicked(self, _banner: object = None) -> None:
        offer = self._take()
        if offer is None:
            return
        if self._is_session_active():
            _report(offer.report, Outcome.SKIPPED)
            return
        try:
            if not self._vpn_active() or not self._still_captive():
                # The reason for the offer is gone: not a decline, no budget.
                _report(offer.report, Outcome.SKIPPED)
                self._show_notice(NO_LONGER_DETECTED_TEXT)
                return
            self._open_now(offer.url, offer.session, offer.report)
        except Exception:  # noqa: BLE001 — never let it escape into GTK.
            logger.exception("NM-triggered open failed after the user accepted")
            _report(offer.report, Outcome.DECLINED)
            self._show_refusal(offer.session)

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
