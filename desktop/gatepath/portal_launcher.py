"""Turns a monitor's ``on_portal_detected(portal_url)`` into a GTK-main-loop
``window.open_portal(portal_url, active_session)`` call.

The monitor fires its callback on a **daemon thread**; GTK work must happen on
the main loop. This module is the testable seam between the two, mirroring the
``diagnosis_runner`` pattern:

- It builds the ``PortalSession`` and gathers VPN context on the worker thread
  (``detect_vpn_interfaces`` does network I/O for Tailscale — that must stay off
  the main loop).
- It hands the actual GTK call to the main loop via ``dispatch``, which defaults
  to ``GLib.idle_add`` and is imported lazily *inside* the launcher so this
  module imports without PyGObject. Injecting ``dispatch`` (alongside the window
  method, the re-entrancy predicate, and the VPN detector) lets the whole seam
  be unit tested with no GTK and no network.

The re-entrancy guard is the security-relevant invariant: a portal that stays
detected across successive 30s polls must open **exactly once**. A second
``on_detected`` while a session is already live is dropped.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, Optional
from urllib.parse import urlparse

from gatepath.log_redact import url_host
from gatepath.nm_retrigger_gate import NMTriggered, Outcome, OutcomeReport
from gatepath.portal_session import (
    PortalPhase,
    PortalSession,
    to_active,
    to_detected,
)
from gatepath.vpn_detector import detect_vpn_interfaces

logger = logging.getLogger(__name__)

# A callable that schedules a zero-arg ``callback()`` on the GTK main loop.
# ``GLib.idle_add(fn)`` has this shape (it repeats until ``fn`` returns False,
# which the scheduled callback does).
Dispatch = Callable[[Callable[[], object]], object]

# The window's portal opener: (portal_url, active_session) -> None.
# ``open_portal(url, session)`` for probe detections; NM-triggered detections
# add ``nm_triggered=True, report=<outcome callback>``.
OpenPortal = Callable[..., object]


def build_detected_session(
    portal_url: str, *, vpn_labels: list[str]
) -> Optional[PortalSession]:
    """Advance a fresh session IDLE→MONITORING→DETECTED→ACTIVE.

    Pure: no GTK, no I/O. ``portal_domain`` is the ``netloc`` of *portal_url*
    (host, plus port if present), falling back to the parsed hostname when
    ``netloc`` is empty. ``vpn_interfaces_detected`` carries *vpn_labels*, and
    ``vpn_warning_shown`` starts False: this module shows no banner, so the
    window sets it (``with_vpn_warning_shown``) only when it actually does.

    Returns the ACTIVE session, or ``None`` if any transition is rejected (which
    should not happen from a fresh session, but is handled defensively).
    """
    parsed = urlparse(portal_url)
    portal_domain = parsed.netloc or parsed.hostname or ""

    idle = PortalSession()
    monitoring = idle.transition_or_none(PortalPhase.MONITORING)
    if monitoring is None:
        logger.warning("portal_launcher: could not enter MONITORING from IDLE")
        return None

    detected = to_detected(
        monitoring,
        ssid=None,
        gateway_ip=None,
        portal_url=portal_url,
        portal_domain=portal_domain,
        vpn_interfaces_detected=vpn_labels,
        vpn_warning_shown=False,
    )
    if detected is None:
        logger.warning("portal_launcher: could not enter DETECTED from MONITORING")
        return None

    active = to_active(detected)
    if active is None:
        logger.warning("portal_launcher: could not enter ACTIVE from DETECTED")
        return None

    return active


class PortalLauncher:
    """Bridges the monitor's detection callback to the GTK window.

    Collaborators are injected so the launcher can be exercised headless:

    - *open_portal* — the window's ``open_portal(url, active_session)`` method.
    - *is_session_active* — predicate that is True while a portal session is
      already live; the re-entrancy guard consults it first.
    - *detect_vpn* — VPN-label gatherer (defaults to
      ``vpn_detector.detect_vpn_interfaces``); called on the worker thread.
    - *dispatch* — schedules a zero-arg callback on the GTK main loop; defaults
      to a lazily-imported ``GLib.idle_add`` so this module stays gi-free to
      import.
    - *on_opened* / *on_declined* / *on_skipped* — outcome callbacks for
      NM-triggered detections (:py:meth:`on_nm_detected`), each called at most
      once per detection and given the offer id: *opened* when a window actually opened, *declined*
      when none did (prompt dismissed, helper refusal, build failure, error),
      *skipped* when a live session got there first (not a strike).
    """

    def __init__(
        self,
        open_portal: OpenPortal,
        is_session_active: Callable[[], bool],
        *,
        detect_vpn: Callable[[], list[str]] = detect_vpn_interfaces,
        dispatch: Dispatch | None = None,
        on_opened: Callable[[int], None] | None = None,
        on_declined: Callable[[int], None] | None = None,
        on_skipped: Callable[[int], None] | None = None,
    ) -> None:
        self._open_portal = open_portal
        self._is_session_active = is_session_active
        self._detect_vpn = detect_vpn
        self._dispatch = dispatch
        self._on_opened = on_opened
        self._on_declined = on_declined
        self._on_skipped = on_skipped

    def _resolve_dispatch(self) -> Dispatch:
        if self._dispatch is not None:
            return self._dispatch
        from gi.repository import GLib  # Lazy: keeps the module gi-free to import.

        return GLib.idle_add

    def on_detected(self, portal_url: str) -> None:
        """Probe-triggered detection (runs on the monitor's daemon thread)."""
        self._detect(portal_url, None)

    def on_nm_detected(self, trigger: NMTriggered) -> None:
        """NM-triggered detection: the open is offered to the user and must
        stay inside the helper's netns (never an in-process fallback). Every
        outcome is reported bound to ``trigger.offer_id``."""
        self._detect(trigger.url, trigger)

    def _detect(self, portal_url: str, trigger: Optional[NMTriggered]) -> None:
        """Never raises: the monitor loop logs and continues, but this is
        defensive regardless. Applies the re-entrancy guard first, gathers VPN
        context, builds the ACTIVE session, then schedules ``open_portal`` on
        the main loop (re-checking the guard there, since a probe-path session
        can start in between)."""
        report = self._reporter(trigger)
        try:
            if self._is_session_active():
                logger.info(
                    "portal_launcher: portal already active; ignoring re-detection"
                )
                report(Outcome.SKIPPED)
                return
            session = self._build_session(portal_url)
            if session is None:
                report(Outcome.DECLINED)
                return
            self._resolve_dispatch()(self._opener(portal_url, session, trigger, report))
        except Exception:  # noqa: BLE001 — must not escape the monitor thread.
            logger.exception("portal_launcher: detection failed for %s", url_host(portal_url))
            report(Outcome.DECLINED)

    def _reporter(self, trigger: Optional[NMTriggered]) -> OutcomeReport:
        """A report callable that resolves the offer at most once; the guard is
        taken under a lock because the click path, the timeout and an error
        path can race for it."""
        callbacks = {
            Outcome.OPENED: self._on_opened,
            Outcome.DECLINED: self._on_declined,
            Outcome.SKIPPED: self._on_skipped,
        }
        lock = threading.Lock()
        reported: list[Outcome] = []

        def report(outcome: Outcome) -> None:
            if trigger is None:
                return
            with lock:
                if reported:
                    return
                reported.append(outcome)
            callback = callbacks[outcome]
            if callback is not None:
                callback(trigger.offer_id)

        return report

    def _build_session(self, portal_url: str) -> Optional[PortalSession]:
        try:
            vpn_labels = self._detect_vpn()
        except Exception:  # noqa: BLE001 — VPN detection is best-effort.
            logger.warning(
                "portal_launcher: VPN detection failed; proceeding with none",
                exc_info=True,
            )
            vpn_labels = []
        session = build_detected_session(portal_url, vpn_labels=vpn_labels)
        if session is None:
            logger.warning(
                "portal_launcher: could not build session for %s", url_host(portal_url)
            )
            logger.debug("portal_launcher: session URL was %s", portal_url)
        return session

    def _opener(
        self,
        portal_url: str,
        session: PortalSession,
        trigger: Optional[NMTriggered],
        report: OutcomeReport,
    ) -> Callable[[], bool]:
        """The main-loop callback (returns False so GLib.idle_add runs it once)."""

        def open_on_main_loop() -> bool:
            if trigger is None:
                self._open_portal(portal_url, session)
            elif self._is_session_active():
                report(Outcome.SKIPPED)
            else:
                self._open_nm(portal_url, session, trigger, report)
            return False

        return open_on_main_loop

    def _open_nm(
        self,
        portal_url: str,
        session: PortalSession,
        trigger: NMTriggered,
        report: OutcomeReport,
    ) -> None:
        try:
            self._open_portal(
                portal_url,
                session,
                nm_triggered=True,
                report=report,
                nm_interface=trigger.interface,
            )
        except Exception:  # noqa: BLE001 — never re-raise into GLib.
            logger.exception(
                "portal_launcher: NM-triggered open failed for %s", url_host(portal_url)
            )
            report(Outcome.DECLINED)
