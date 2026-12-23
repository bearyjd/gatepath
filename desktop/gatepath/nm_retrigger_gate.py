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
from typing import Callable, Optional, Protocol

logger = logging.getLogger("gatepath.portal_monitor")


class CaptiveState(enum.Enum):
    """What one NM lookup could establish about the Wi-Fi devices."""

    CAPTIVE = "captive"
    NOT_CAPTIVE = "not_captive"
    # NM unreachable, a property read failed, or no Wi-Fi device is visible
    # (the helper's PHY move takes it away from the host). Proves nothing.
    UNKNOWN = "unknown"


class Outcome(enum.Enum):
    """How an NM-triggered offer ended."""

    OPENED = "opened"  # a window opened (the user accepted and the helper engaged)
    DECLINED = "declined"  # dismissed, expired, refused or failed
    SKIPPED = "skipped"  # superseded or no longer valid: neither spend nor strike


class OutcomeReport(Protocol):
    def __call__(self, outcome: Outcome) -> None: ...


@dataclass(frozen=True)
class NMTriggered:
    """A portal URL offered because of NM's verdict, not the HTTP probe.

    Produced only by ``with_nm_portal_fallback`` and routed by
    ``start_nm_monitor`` to its own callback. *offer_id* binds every later
    outcome report to this offer.
    """

    url: str
    offer_id: int
    interface: str


# A link is (interface, connection token, NMDeviceState) for one Wi-Fi device.
# The token is a hash of the active connection's UUID ("" if unreadable); raw
# UUIDs and SSIDs never leave the lookup.
Link = tuple[str, str, int]

NM_DEVICE_STATE_DISCONNECTED = 30
NM_DEVICE_STATE_ACTIVATED = 100


@dataclass(frozen=True)
class CaptiveReading:
    """One immutable NM lookup result.

    *interface* names the captive device (``CAPTIVE`` only). *clear* holds the
    Wi-Fi devices that are present and that NM read as FULL; only those count
    toward re-arming the gate. *links* describes every Wi-Fi device that could
    be read, whatever its connectivity, so connection changes are noticed even
    in an UNKNOWN reading.
    """

    state: CaptiveState
    interface: Optional[str] = None
    clear: frozenset[str] = frozenset()
    links: frozenset[Link] = frozenset()


_UNKNOWN_READING = CaptiveReading(CaptiveState.UNKNOWN)

# NM keeps reporting PORTAL for a while after sign-in or dismissal, so a
# device must read FULL (not captive) this many times in a row to re-arm.
_REARM_AFTER = 2
# A spent interface is also released after this long, or when its connection
# changes, so event-driven mode (no polling) cannot leave it latched forever.
_LATCH_EXPIRY_SECONDS = 1800.0
# Seconds after a session was last seen active during which NM cannot trigger.
_COOLDOWN_SECONDS = 60.0
# After an NM-triggered open that produced no window (prompt dismissed, helper
# refusal, build failure) no further NM trigger for this long. Global rather
# than per interface: a refusal is usually systemic (helper or policy), and a
# second interface would hit the same wall.
_DECLINE_COOLDOWN_SECONDS = 300.0
# Declined offers for one interface within the rolling window after which that
# interface stops being offered. Re-arming does NOT reset this: the network
# must not be able to clear it by faking FULL.
_MAX_DECLINES = 3
# Hard cap on ALL resolved NM-triggered attempts (opened or declined) within a
# rolling hour. A network that fakes PORTAL to NM cannot exceed this.
_BUDGET_MAX = 4
_BUDGET_WINDOW_SECONDS = 3600.0
# An observe() whose open never reported back stops blocking after this long
# (longer than the window's consent-prompt expiry).
_IN_FLIGHT_EXPIRY_SECONDS = 300.0
# Two FULL readings closer together than this count as one (an NM signal
# burst must not re-arm instantly).
_REARM_GAP_SECONDS = 5.0
# After a skipped offer (NM flapped, the click-time check failed or timed out)
# nothing is offered again for this long. Skips spend no budget and are no
# strikes, but each one needed a click, so this keeps them from repeating.
_SKIP_COOLDOWN_SECONDS = 30.0
_OFFER_MEMORY = 8


class NMRetriggerGate:
    """Decides when NM's per-device ``PORTAL`` verdict may offer a window.

    NM keeps reporting PORTAL after the user signs in or dismisses the window,
    until its own re-probe, while Gatepath's probe already says 204. Firing on
    every observation would reopen a window on every signal or poll tick, and
    each open moves the radio again. Rules, all enforced in :py:meth:`observe`:

    - One offer in flight at a time, marked at observe with an offer id and
      cleared by that offer's :py:meth:`consume`, :py:meth:`decline` or
      :py:meth:`release` (a late report for an older offer id cannot clear a
      newer offer's mark), or by a ``_IN_FLIGHT_EXPIRY_SECONDS`` safety expiry.
    - An interface is spent only when a window actually opened
      (:py:meth:`consume`). A spent interface is released when: NM reads that
      device FULL ``rearm_after`` times in a row (UNKNOWN readings, including
      NONE/LIMITED while re-activating, never count and reset the streak); its
      active connection changes (hashed UUID) or the device goes DISCONNECTED
      then ACTIVATED; the VPN goes away (:py:meth:`vpn_down`); or
      ``latch_expiry`` seconds pass. Event-driven mode, which only checks when
      NM signals a change, therefore cannot wedge an interface forever. None
      of these bypass the budget or the cooldowns below.
    - No offer within ``cooldown`` seconds of the last time a session was seen
      active or an open was consumed.
    - A resolved offer that produced no window (:py:meth:`decline`) starts a
      global ``decline_cooldown``; ``max_declines`` declines for one interface
      within the budget window stop that interface (one WARNING) until they age
      out of the rolling window. Re-arming does not reset them; an open does.
      :py:meth:`release` (a skipped offer) is neither a decline nor a spend.
    - At most ``budget_max`` resolved offers (consume or decline) per rolling
      ``budget_window`` seconds, successes included; once exhausted the trigger
      is suppressed (one WARNING) until the oldest ages out.

    Exact bound: at most ``budget_max`` (4) NM-triggered attempts per rolling
    hour, each needing an explicit user click before the helper is engaged,
    and at most ``max_declines`` (3) declines per interface per hour. Thread-safe.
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
        latch_expiry: float = _LATCH_EXPIRY_SECONDS,
        rearm_gap: float = _REARM_GAP_SECONDS,
        skip_cooldown: float = _SKIP_COOLDOWN_SECONDS,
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
        self._latch_expiry = latch_expiry
        self._rearm_gap = rearm_gap
        self._skip_cooldown = skip_cooldown
        self._skip_until: Optional[float] = None
        self._clear_last: dict[str, float] = {}
        self._clock = clock
        self._latched: dict[str, float] = {}
        self._tokens: dict[str, str] = {}
        self._saw_disconnect: frozenset[str] = frozenset()
        self._clear_streak: dict[str, int] = {}
        self._strikes: tuple[tuple[tuple[str, str], float], ...] = ()
        self._decline_until: Optional[float] = None
        self._attempts: tuple[float, ...] = ()
        self._budget_warned = False
        self._next_id = 1
        self._offers: dict[int, tuple[str, str]] = {}
        self._in_flight: Optional[tuple[int, float]] = None
        self._last_active: Optional[float] = None

    def observe(self, reading: CaptiveReading) -> Optional[str]:
        """Record *reading*; return the interface to offer now, if any."""
        offer = self.observe_offer(reading)
        return offer[0] if offer else None

    def observe_offer(
        self, reading: CaptiveReading, *, may_offer: bool = True
    ) -> Optional[tuple[str, int]]:
        """Like :py:meth:`observe`, returning ``(interface, offer_id)``.

        With *may_offer* False (the helper is not reachable) the reading is
        still recorded, but no offer is made: nothing is marked in flight, spent
        or cooled down, so the next check can offer at once."""
        with self._lock:
            now = self._clock()
            self._apply_links(reading.links)
            if reading.state is CaptiveState.UNKNOWN:
                self._clear_streak = {}
                self._clear_last = {}
                return None
            streaks = self._count_clear(reading.clear, now)
            self._latched = {
                i: t
                for i, t in self._latched.items()
                if streaks.get(i, 0) < self._rearm_after
                and now - t < self._latch_expiry
            }
            iface = reading.interface
            key = (iface or "", _token_for(reading.links, iface))
            if (
                not may_offer
                or reading.state is not CaptiveState.CAPTIVE
                or iface is None
                or iface in self._latched
                or self._strike_count(key, now) >= self._max_declines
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
            offer_id = self._next_id
            self._next_id += 1
            self._offers = {**self._offers, offer_id: key}
            if len(self._offers) > _OFFER_MEMORY:
                self._offers = dict(list(self._offers.items())[-_OFFER_MEMORY:])
            self._in_flight = (offer_id, now)
            return iface, offer_id

    def consume(self, offer_id: Optional[int] = None) -> None:
        """A window opened for the offer: spend its interface and a budget slot."""
        with self._lock:
            now = self._clock()
            key = self._resolve(offer_id)
            self._clear_in_flight(offer_id)
            if key is not None:
                self._latched = {**self._latched, key[0]: now}
                self._strikes = tuple(s for s in self._strikes if s[0] != key)
            self._spend(now)
            self._last_active = now

    def decline(self, offer_id: Optional[int] = None) -> None:
        """The offer produced no window (dismissed, refused, failed)."""
        with self._lock:
            now = self._clock()
            key = self._resolve(offer_id)
            self._clear_in_flight(offer_id)
            self._spend(now)
            self._decline_until = now + self._decline_cooldown
            logger.info(
                "NM portal offer declined: %d of %d attempts used this hour",
                self._budget_used(now),
                self._budget_max,
            )
            if key is None:
                return
            horizon = now - self._budget_window
            self._strikes = tuple(s for s in self._strikes if s[1] > horizon) + (
                (key, now),
            )
            if self._strike_count(key, now) == self._max_declines:
                logger.warning(
                    "NM portal trigger for %s stopped after %d declined offers "
                    "within the hour",
                    key[0],
                    self._max_declines,
                )

    def release(self, offer_id: Optional[int] = None) -> None:
        """The offer was skipped (superseded, or a probe-path session won the
        race): no strike, no spend, the episode stays unspent."""
        with self._lock:
            self._clear_in_flight(offer_id)
            self._skip_until = self._clock() + self._skip_cooldown

    def vpn_down(self) -> None:
        """No VPN is detected any more: a later captive network on the same
        interface must be offered, so spent interfaces are released."""
        with self._lock:
            self._latched = {}
            self._clear_streak = {}
            self._clear_last = {}

    def suppress(self, interface: str) -> None:
        """Spend *interface* without an offer (the probe found it)."""
        with self._lock:
            self._latched = {**self._latched, interface: self._clock()}

    def note_session_active(self) -> None:
        with self._lock:
            self._last_active = self._clock()

    def note_session_ended(self) -> None:
        """A portal session just ended (teardown done). In event-driven mode
        nothing observes the gate during a session, so without this the
        post-teardown cooldown would start at the open, not at the end."""
        self.note_session_active()

    def _apply_links(self, links: frozenset[Link]) -> None:
        released: set[str] = set()
        tokens = dict(self._tokens)
        saw_disconnect = set(self._saw_disconnect)
        for iface, token, state in links:
            previous = tokens.get(iface)
            if token:
                if previous and previous != token:
                    released.add(iface)
                tokens[iface] = token
            if state == NM_DEVICE_STATE_DISCONNECTED:
                saw_disconnect.add(iface)
            elif state == NM_DEVICE_STATE_ACTIVATED and iface in saw_disconnect:
                saw_disconnect.discard(iface)
                released.add(iface)
        self._tokens = tokens
        self._saw_disconnect = frozenset(saw_disconnect)
        if released:
            self._latched = {i: t for i, t in self._latched.items() if i not in released}

    def _count_clear(self, clear: frozenset[str], now: float) -> dict[str, int]:
        """Streaks of FULL readings; a reading within ``rearm_gap`` of the last
        counted one for that interface is part of the same burst and adds
        nothing."""
        streaks: dict[str, int] = {}
        last: dict[str, float] = {}
        for iface in clear:
            previous = self._clear_last.get(iface)
            if previous is not None and now - previous < self._rearm_gap:
                streaks[iface] = self._clear_streak.get(iface, 0)
                last[iface] = previous
            else:
                streaks[iface] = self._clear_streak.get(iface, 0) + 1
                last[iface] = now
        self._clear_streak = streaks
        self._clear_last = last
        return streaks

    def _resolve(self, offer_id: Optional[int]) -> Optional[tuple[str, str]]:
        if offer_id is None:
            offer_id = self._in_flight[0] if self._in_flight else None
        return self._offers.get(offer_id) if offer_id is not None else None

    def _clear_in_flight(self, offer_id: Optional[int]) -> None:
        if self._in_flight is not None and (
            offer_id is None or self._in_flight[0] == offer_id
        ):
            self._in_flight = None

    def _spend(self, now: float) -> None:
        horizon = now - self._budget_window
        self._attempts = tuple(t for t in self._attempts if t > horizon) + (now,)

    def _budget_used(self, now: float) -> int:
        horizon = now - self._budget_window
        return sum(1 for t in self._attempts if t > horizon)

    def _strike_count(self, key: tuple[str, str], now: float) -> int:
        """Declines for this interface and connection within the rolling window.

        An unreadable connection token ("") matches every token of the
        interface in both directions, so flipping the token's readability
        cannot evade the strikes."""
        horizon = now - self._budget_window
        iface, token = key
        return sum(
            1
            for (i, tok), t in self._strikes
            if i == iface and t > horizon and (not tok or not token or tok == token)
        )

    def _in_flight_now(self, now: float) -> bool:
        return (
            self._in_flight is not None
            and now - self._in_flight[1] < self._in_flight_expiry
        )

    def _cooling_down(self, now: float) -> bool:
        return (
            self._last_active is not None and now - self._last_active < self._cooldown
        ) or any(
            until is not None and now < until
            for until in (self._decline_until, self._skip_until)
        )


def _token_for(links: frozenset[Link], iface: Optional[str]) -> str:
    return next((token for i, token, _ in links if i == iface), "")
