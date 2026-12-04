"""Sequencing contract for one opt-in MAC pin session (pure). NOT WIRED.

The caller has already read the device while ACTIVATED (before setup) and
:py:func:`gatepath.mac_pin_policy.decide_pin` allowed the pin. Then:

1. ``SETUP`` (helper SetupCaptive). A refusal here needs NO revert: nothing
   is pinned yet.
2. ``WRITE_JOURNAL`` then ``PIN`` then ``LAUNCH``. The journal comes first so
   a crash after the pin is always recoverable.
   - Journal failure: skip the pin.
   - Pin definitely not applied (``PIN_FAILED``): clear the journal entry.
   - Pin ambiguous (Update2 raised; NM may have applied it): keep the entry
     and compare-and-revert BEFORE launching. A revert that reports the value
     restored or never pinned clears the entry; a failed revert keeps it and
     the session continues as if pinned.
   In every case the portal still launches; unpinned, the Stage 1 handoff
   warning still applies.
3. A launch refusal: ``REVERT`` (if owed) and ``DISENGAGE``.
4. Revert on whichever comes first: the device ACTIVATED again on the pinned
   profile, a different profile activates, the bounded
   :py:data:`PIN_MAX_SECONDS` timeout (counted from the pin, so it also covers
   a launch that never reports; injectable clock via ``now``), or app shutdown.
   Shutdown also emits ``DISENGAGE`` once setup has succeeded; disengaging an
   already torn-down netns returns a typed refusal and is harmless.
5. Every ``REVERT`` is answered by a revert-result event. The journal entry is
   cleared (``CLEAR_JOURNAL``) only after ``REVERT_OK`` or
   ``REVERT_VALUE_CHANGED``; after ``REVERT_FAILED`` it stays for startup
   recovery.

NEVER revert on the 20 s "unknown" handoff result (``HANDOFF_UNKNOWN``): NM
may still reconnect afterwards and needs the pin then. Events that do not fit
the current phase are ignored.
"""

from __future__ import annotations

import dataclasses
import enum
from dataclasses import dataclass
from typing import Optional

#: Upper bound on how long a pin may stay in place, counted from the pin: the
#: portal window's 10 min auto-close plus a margin for the handoff.
PIN_MAX_SECONDS = 15 * 60.0


class Phase(enum.Enum):
    SETTING_UP = "setting_up"
    JOURNALING = "journaling"
    PINNING = "pinning"
    RESOLVING = "resolving"
    LAUNCHING = "launching"
    LIVE = "live"
    REVERTING = "reverting"
    FINISHED = "finished"


class Event(enum.Enum):
    SETUP_OK = "setup_ok"
    SETUP_REFUSED = "setup_refused"
    JOURNAL_OK = "journal_ok"
    JOURNAL_FAILED = "journal_failed"
    PIN_OK = "pin_ok"
    PIN_FAILED = "pin_failed"
    PIN_AMBIGUOUS = "pin_ambiguous"
    REVERT_OK = "revert_ok"
    REVERT_VALUE_CHANGED = "revert_value_changed"
    REVERT_FAILED = "revert_failed"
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
    setup_done: bool = False

    @property
    def revert_owed(self) -> bool:
        # PINNING / RESOLVING: an Update2 may already have reached NM.
        return self.pinned or self.phase in (Phase.PINNING, Phase.RESOLVING)


Transition = tuple[PinSession, tuple[Action, ...]]

_REVERT_DONE = frozenset({Event.REVERT_OK, Event.REVERT_VALUE_CHANGED})
_LIVE_REVERT_EVENTS = frozenset({Event.PINNED_PROFILE_ACTIVATED, Event.OTHER_PROFILE_ACTIVATED})


def start() -> Transition:
    return PinSession(phase=Phase.SETTING_UP), (Action.SETUP,)


def _to(session: PinSession, phase: Phase, *actions: Action, **changes: object) -> Transition:
    return dataclasses.replace(session, phase=phase, **changes), actions


def _finish(session: PinSession, *after: Action) -> Transition:
    if session.revert_owed:
        return _to(session, Phase.REVERTING, Action.REVERT, *after, pinned=False)
    return _to(session, Phase.FINISHED, *after, pinned=False)


def _early(session: PinSession, event: Event, now: float) -> Optional[Transition]:
    """SETTING_UP, JOURNALING and PINNING."""
    table = {
        (Phase.SETTING_UP, Event.SETUP_REFUSED): (Phase.FINISHED, ()),
        (Phase.JOURNALING, Event.JOURNAL_OK): (Phase.PINNING, (Action.PIN,)),
        (Phase.JOURNALING, Event.JOURNAL_FAILED): (Phase.LAUNCHING, (Action.LAUNCH,)),
        (Phase.PINNING, Event.PIN_FAILED): (Phase.LAUNCHING, (Action.CLEAR_JOURNAL, Action.LAUNCH)),
        (Phase.PINNING, Event.PIN_AMBIGUOUS): (Phase.RESOLVING, (Action.REVERT,)),
    }
    if (session.phase, event) == (Phase.SETTING_UP, Event.SETUP_OK):
        return _to(session, Phase.JOURNALING, Action.WRITE_JOURNAL, setup_done=True)
    if (session.phase, event) == (Phase.PINNING, Event.PIN_OK):
        return _to(session, Phase.LAUNCHING, Action.LAUNCH, pinned=True, deadline=now + PIN_MAX_SECONDS)
    planned = table.get((session.phase, event))
    return None if planned is None else _to(session, planned[0], *planned[1])


def _resolving(session: PinSession, event: Event, now: float) -> Optional[Transition]:
    if event in _REVERT_DONE:
        return _to(session, Phase.LAUNCHING, Action.CLEAR_JOURNAL, Action.LAUNCH)
    if event is Event.REVERT_FAILED:
        return _to(session, Phase.LAUNCHING, Action.LAUNCH, pinned=True, deadline=now + PIN_MAX_SECONDS)
    return None


def _expired(session: PinSession, event: Event, now: float) -> bool:
    return event is Event.TICK and session.deadline is not None and now >= session.deadline


def _launching(session: PinSession, event: Event, now: float) -> Optional[Transition]:
    if event is Event.LAUNCH_REFUSED:
        return _finish(session, Action.DISENGAGE)
    if event is Event.LAUNCH_OK:
        return _to(session, Phase.LIVE)
    return _finish(session) if _expired(session, event, now) else None


def _live(session: PinSession, event: Event, now: float) -> Optional[Transition]:
    if event in _LIVE_REVERT_EVENTS or _expired(session, event, now):
        return _finish(session)
    return None


def _reverting(session: PinSession, event: Event, now: float) -> Optional[Transition]:
    if event in _REVERT_DONE:
        return _to(session, Phase.FINISHED, Action.CLEAR_JOURNAL)
    if event is Event.REVERT_FAILED:
        return _to(session, Phase.FINISHED)
    return None


_HANDLERS = {
    Phase.SETTING_UP: _early,
    Phase.JOURNALING: _early,
    Phase.PINNING: _early,
    Phase.RESOLVING: _resolving,
    Phase.LAUNCHING: _launching,
    Phase.LIVE: _live,
    Phase.REVERTING: _reverting,
}


def step(session: PinSession, event: Event, now: float) -> Transition:
    """Apply one event. Returns the new session and the actions to run, in order."""
    if session.phase is Phase.FINISHED or event is Event.HANDOFF_UNKNOWN:
        return session, ()
    if event is Event.APP_SHUTDOWN and session.phase is not Phase.REVERTING:
        return _finish(session, *((Action.DISENGAGE,) if session.setup_done else ()))
    result = _HANDLERS[session.phase](session, event, now)
    return result if result is not None else (session, ())
