"""Sequencing contract for one opt-in MAC pin session (pure). NOT WIRED.

The caller has already read the device while ACTIVATED (before setup) and
:py:func:`gatepath.mac_pin_policy.decide_pin` allowed the pin. Then:

1. ``SETUP`` (helper SetupCaptive). A refusal here needs NO revert: nothing
   is pinned yet.
2. ``WRITE_JOURNAL`` then ``PIN`` then ``LAUNCH``. The journal comes first so
   a crash after the pin is always recoverable. A journal failure skips the
   pin; a pin failure clears the journal entry. Either way the portal still
   launches without the pin (the Stage 1 handoff warning still applies).
3. A launch refusal: ``REVERT`` (if pinned) then ``DISENGAGE``.
4. Once live, revert on whichever comes first: the device ACTIVATED again on
   the pinned profile (NM reconnected with the pinned MAC; with NO_REAPPLY
   the revert does not touch the live link), a different profile activates,
   the bounded :py:data:`PIN_MAX_SECONDS` timeout (injectable clock via
   ``now``), or app shutdown.

NEVER revert on the 20 s "unknown" handoff result (``HANDOFF_UNKNOWN``): NM
may still reconnect afterwards and needs the pin then. Events that do not fit
the current phase are ignored. The executor clears the journal entry only
after a successful revert, so a failed one is left for startup recovery.
"""

from __future__ import annotations

import dataclasses
import enum
from dataclasses import dataclass
from typing import Optional

#: Upper bound on how long a pin may stay in place once the portal is live:
#: the portal window's 10 min auto-close plus a margin for the handoff.
PIN_MAX_SECONDS = 15 * 60.0


class Phase(enum.Enum):
    SETTING_UP = "setting_up"
    JOURNALING = "journaling"
    PINNING = "pinning"
    LAUNCHING = "launching"
    LIVE = "live"
    FINISHED = "finished"


class Event(enum.Enum):
    SETUP_OK = "setup_ok"
    SETUP_REFUSED = "setup_refused"
    JOURNAL_OK = "journal_ok"
    JOURNAL_FAILED = "journal_failed"
    PIN_OK = "pin_ok"
    PIN_FAILED = "pin_failed"
    LAUNCH_OK = "launch_ok"
    LAUNCH_REFUSED = "launch_refused"
    PINNED_PROFILE_ACTIVATED = "pinned_profile_activated"
    OTHER_PROFILE_ACTIVATED = "other_profile_activated"
    TICK = "tick"
    APP_SHUTDOWN = "app_shutdown"
    HANDOFF_UNKNOWN = "handoff_unknown"


class Action(enum.Enum):
    SETUP = "setup"
    WRITE_JOURNAL = "write_journal"
    PIN = "pin"
    CLEAR_JOURNAL = "clear_journal"
    LAUNCH = "launch"
    REVERT = "revert"
    DISENGAGE = "disengage"


@dataclass(frozen=True)
class PinSession:
    phase: Phase
    pinned: bool = False
    deadline: Optional[float] = None

    @property
    def revert_owed(self) -> bool:
        # PINNING: the Update2 call may already have reached NM.
        return self.pinned or self.phase is Phase.PINNING


Transition = tuple[PinSession, tuple[Action, ...]]

_SEQUENCE = {
    (Phase.SETTING_UP, Event.SETUP_REFUSED): (Phase.FINISHED, ()),
    (Phase.SETTING_UP, Event.SETUP_OK): (Phase.JOURNALING, (Action.WRITE_JOURNAL,)),
    (Phase.JOURNALING, Event.JOURNAL_OK): (Phase.PINNING, (Action.PIN,)),
    (Phase.JOURNALING, Event.JOURNAL_FAILED): (Phase.LAUNCHING, (Action.LAUNCH,)),
    (Phase.PINNING, Event.PIN_FAILED): (Phase.LAUNCHING, (Action.CLEAR_JOURNAL, Action.LAUNCH)),
}

_LIVE_REVERT_EVENTS = frozenset({Event.PINNED_PROFILE_ACTIVATED, Event.OTHER_PROFILE_ACTIVATED})


def start() -> Transition:
    return PinSession(phase=Phase.SETTING_UP), (Action.SETUP,)


def _finish(session: PinSession, *after: Action) -> Transition:
    revert = (Action.REVERT,) if session.revert_owed else ()
    return PinSession(phase=Phase.FINISHED), revert + after


def _launching(session: PinSession, event: Event, now: float) -> Optional[Transition]:
    if event is Event.LAUNCH_REFUSED:
        return _finish(session, Action.DISENGAGE)
    if event is Event.LAUNCH_OK:
        return dataclasses.replace(session, phase=Phase.LIVE, deadline=now + PIN_MAX_SECONDS), ()
    return None


def _live(session: PinSession, event: Event, now: float) -> Optional[Transition]:
    if event in _LIVE_REVERT_EVENTS:
        return _finish(session)
    if event is Event.TICK and session.deadline is not None and now >= session.deadline:
        return _finish(session)
    return None


def step(session: PinSession, event: Event, now: float) -> Transition:
    """Apply one event. Returns the new session and the actions to run, in order."""
    if session.phase is Phase.FINISHED or event is Event.HANDOFF_UNKNOWN:
        return session, ()
    if event is Event.APP_SHUTDOWN:
        return _finish(session)
    if session.phase is Phase.PINNING and event is Event.PIN_OK:
        return PinSession(phase=Phase.LAUNCHING, pinned=True), (Action.LAUNCH,)
    planned = _SEQUENCE.get((session.phase, event))
    if planned is not None:
        phase, actions = planned
        return dataclasses.replace(session, phase=phase), actions
    handler = {Phase.LAUNCHING: _launching, Phase.LIVE: _live}.get(session.phase)
    result = handler(session, event, now) if handler else None
    return result if result is not None else (session, ())
