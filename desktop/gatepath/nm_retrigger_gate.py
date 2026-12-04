"""Gate for the NM-driven portal trigger: reading types, constants, and the
:py:class:`NMRetriggerGate` that decides when NM's per-device ``PORTAL``
verdict may offer a window. Stdlib only; re-exported by ``portal_monitor``.
"""

from __future__ import annotations

import enum
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger("gatepath.portal_monitor")


class CaptiveState(enum.Enum):
    """What one NM lookup could establish about the Wi-Fi devices."""

    CAPTIVE = "captive"
    NOT_CAPTIVE = "not_captive"
    # NM unreachable, a property read failed, or no Wi-Fi device is visible
    # (the helper's PHY move takes it away from the host). Proves nothing.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class CaptiveReading:
    """One immutable NM lookup result.

    *interface* names the captive device (``CAPTIVE`` only). *clear* holds the
    Wi-Fi devices that are present and that NM read as not captive; only those
    count toward re-arming the gate.
    """

    state: CaptiveState
    interface: Optional[str] = None
    clear: frozenset[str] = frozenset()


_UNKNOWN_READING = CaptiveReading(CaptiveState.UNKNOWN)

# NM keeps reporting PORTAL for a while after sign-in or dismissal, so a
# device must read FULL (not captive) this many times in a row to re-arm.
_REARM_AFTER = 2
# Seconds after a session was last seen active during which NM cannot trigger.
_COOLDOWN_SECONDS = 60.0
# After an NM-triggered open that produced no window (prompt dismissed, helper
# refusal, build failure) no further NM trigger for this long. Global rather
# than per interface: a refusal is usually systemic (helper or policy), and a
# second interface would hit the same wall.
_DECLINE_COOLDOWN_SECONDS = 300.0
# Consecutive declined NM-triggered attempts in one captive episode after which
# the trigger stops until NM leaves PORTAL.
_MAX_DECLINES = 3
# Hard cap on ALL resolved NM-triggered attempts (opened or declined) within a
# rolling hour. A network that fakes PORTAL to NM cannot exceed this.
_BUDGET_MAX = 4
_BUDGET_WINDOW_SECONDS = 3600.0
# An observe() whose open never reported back stops blocking after this long
# (longer than the window's consent-prompt expiry).
_IN_FLIGHT_EXPIRY_SECONDS = 300.0


class NMRetriggerGate:
    """Decides when NM's per-device ``PORTAL`` verdict may offer a window.

    NM keeps reporting PORTAL after the user signs in or dismisses the window,
    until its own re-probe, while Gatepath's probe already says 204. Firing on
    every observation would reopen a window on every signal or poll tick, and
    each open moves the radio again. Rules, all enforced in :py:meth:`observe`:

    - One offer in flight at a time (marked at observe, cleared by
      :py:meth:`consume`, :py:meth:`decline`, :py:meth:`release` or a
      ``_IN_FLIGHT_EXPIRY_SECONDS`` safety expiry).
    - An interface is spent only when a window actually opened
      (:py:meth:`consume`); it re-arms only after ``rearm_after`` consecutive
      readings in which NM saw that device present and FULL. UNKNOWN readings
      (NM unreachable, device absent, NONE/LIMITED while re-activating) never
      re-arm and reset the streak.
    - No offer within ``cooldown`` seconds of the last time a session was seen
      active or an open was consumed.
    - A resolved offer that produced no window (:py:meth:`decline`) starts a
      global ``decline_cooldown``; ``max_declines`` consecutive declines in one
      episode stop that interface until it re-arms (one WARNING). An open or a
      re-arm resets the count. :py:meth:`release` (a race with a probe-path
      session) is neither a decline nor a spend.
    - At most ``budget_max`` resolved offers (consume or decline) per rolling
      ``budget_window`` seconds, successes included; once exhausted the trigger
      is suppressed (one WARNING) until the oldest ages out.

    Exact bound: at most ``budget_max`` (4) NM-triggered attempts per rolling
    hour, each needing an explicit user click before the helper is engaged;
    at most ``max_declines`` (3) per episode. Closing the window without
    signing in does not reopen it until NM reports FULL twice in a row after
    the cooldown. The probe path is unaffected. Thread-safe.
    """

    def __init__(
        self,
        *,
        rearm_after: int = _REARM_AFTER,
        cooldown: float = _COOLDOWN_SECONDS,
        decline_cooldown: float = _DECLINE_COOLDOWN_SECONDS,
        max_declines: int = _MAX_DECLINES,
        budget_max: int = _BUDGET_MAX,
        budget_window: float = _BUDGET_WINDOW_SECONDS,
        in_flight_expiry: float = _IN_FLIGHT_EXPIRY_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._rearm_after = rearm_after
        self._cooldown = cooldown
        self._decline_cooldown = decline_cooldown
        self._max_declines = max_declines
        self._budget_max = budget_max
        self._budget_window = budget_window
        self._in_flight_expiry = in_flight_expiry
        self._clock = clock
        self._latched: frozenset[str] = frozenset()
        self._clear_streak: dict[str, int] = {}
        self._declines: dict[str, int] = {}
        self._decline_until: Optional[float] = None
        self._attempts: tuple[float, ...] = ()
        self._budget_warned = False
        self._in_flight: Optional[tuple[str, float]] = None
        self._last_active: Optional[float] = None

    def observe(self, reading: CaptiveReading) -> Optional[str]:
        """Record *reading*; return the interface to offer now, if any."""
        with self._lock:
            if reading.state is CaptiveState.UNKNOWN:
                self._clear_streak = {}
                return None
            now = self._clock()
            streaks = {i: self._clear_streak.get(i, 0) + 1 for i in reading.clear}
            self._clear_streak = streaks
            rearmed = {
                i
                for i in self._latched | self._declines.keys()
                if streaks.get(i, 0) >= self._rearm_after
            }
            self._latched = self._latched - rearmed
            self._declines = {
                i: n for i, n in self._declines.items() if i not in rearmed
            }
            iface = reading.interface
            if (
                reading.state is not CaptiveState.CAPTIVE
                or iface is None
                or iface in self._latched
                or self._declines.get(iface, 0) >= self._max_declines
                or self._in_flight_now(now)
                or self._cooling_down(now)
            ):
                return None
            if self._budget_used(now) >= self._budget_max:
                if not self._budget_warned:
                    self._budget_warned = True
                    logger.warning(
                        "NM portal trigger suppressed: %d attempts already used "
                        "in the last hour",
                        self._budget_max,
                    )
                return None
            self._budget_warned = False
            self._in_flight = (iface, now)
            return iface

    def consume(self) -> None:
        """A window opened for the in-flight interface: spend it."""
        with self._lock:
            now = self._clock()
            iface = self._in_flight[0] if self._in_flight else None
            self._in_flight = None
            if iface is not None:
                self._latched = self._latched | {iface}
                self._declines = {i: n for i, n in self._declines.items() if i != iface}
            self._spend(now)
            self._last_active = now

    def decline(self) -> None:
        """The in-flight offer produced no window (dismissed, refused, failed)."""
        with self._lock:
            now = self._clock()
            iface = self._in_flight[0] if self._in_flight else None
            self._in_flight = None
            self._spend(now)
            self._decline_until = now + self._decline_cooldown
            if iface is None:
                return
            count = self._declines.get(iface, 0) + 1
            self._declines = {**self._declines, iface: count}
            if count == self._max_declines:
                logger.warning(
                    "NM portal trigger for %s stopped after %d declined opens; "
                    "it re-arms when NetworkManager reports the device FULL "
                    "twice in a row",
                    iface,
                    count,
                )

    def release(self) -> None:
        """The offer was skipped (a probe-path session won the race): no
        strike, no spend, the episode stays unspent."""
        with self._lock:
            self._in_flight = None

    def suppress(self, interface: str) -> None:
        """Spend *interface* without an offer (the probe found it)."""
        with self._lock:
            self._latched = self._latched | {interface}

    def note_session_active(self) -> None:
        with self._lock:
            self._last_active = self._clock()

    def _spend(self, now: float) -> None:
        horizon = now - self._budget_window
        self._attempts = tuple(t for t in self._attempts if t > horizon) + (now,)

    def _budget_used(self, now: float) -> int:
        horizon = now - self._budget_window
        return sum(1 for t in self._attempts if t > horizon)

    def _in_flight_now(self, now: float) -> bool:
        return (
            self._in_flight is not None
            and now - self._in_flight[1] < self._in_flight_expiry
        )

    def _cooling_down(self, now: float) -> bool:
        return (
            self._last_active is not None and now - self._last_active < self._cooldown
        ) or (self._decline_until is not None and now < self._decline_until)
