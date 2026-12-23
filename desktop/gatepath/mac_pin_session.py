"""Sequencing contract for one opt-in MAC pin session (pure). NOT WIRED.

Two lifecycles are tracked separately: the netns (``phase``, ``setup_done``,
``disengaged``) and the pin (``pin``). A revert never ends the netns
lifecycle, and the netns ending never forgets an owed revert.

The caller has already read the device while ACTIVATED (before setup) and
:py:func:`gatepath.mac_pin_policy.decide_pin` allowed the pin. Then:

1. ``SETUP`` (helper SetupCaptive). A refusal needs no revert and no teardown.
2. ``WRITE_JOURNAL`` then ``PIN`` then ``LAUNCH``. The journal comes first so
   a crash after the pin is always recoverable.
   - Journal failure: skip the pin.
   - Pin definitely not applied (``PIN_FAILED``): clear the journal entry.
   - Pin AMBIGUOUS (Update2 raised): the pin is POSSIBLY applied, now or
     later: NM authorises Update2 asynchronously, so a request the client
     gave up on can still land after the compare-and-revert has looked.
     The entry is kept and a compare-and-revert runs before launch. Only
     ``REVERT_OK`` (our value found and reverted) clears the entry. Every
     other result is inconclusive while the pin is unconfirmed, including
     ``REVERT_SAW_OTHER``: our queued Update2 (the old snapshot plus our MAC)
     can still land over a third party's edit. The pin stays owed (possibly
     pinned, never "never pinned") and the triggers below revert it later.
     Only after a confirmed pin (``PIN_OK``) does ``REVERT_SAW_OTHER`` clear
     the entry. A late landing can still overwrite that third party's edit;
     the later revert then restores the original value, not their edit.
3. A launch refusal: ``REVERT`` (if owed) and ``DISENGAGE``.
4. An owed pin is reverted on whichever comes first: the device ACTIVATED
   again on the pinned profile, a different profile activates, the deadline
   (:py:data:`PIN_MAX_SECONDS` from the pin; :py:data:`REVERT_RETRY_SECONDS`
   after an inconclusive revert), or app shutdown. After
   :py:data:`MAX_REVERT_ATTEMPTS` inconclusive reverts the session gives up
   and leaves the journal entry to startup recovery.
5. Shutdown emits ``DISENGAGE`` exactly once if setup succeeded and nothing
   disengaged yet; a ``SETUP_OK`` that arrives after shutdown emits it then (disengaging an already torn-down netns returns a typed
   refusal and is harmless). It never sends a second ``REVERT`` while one is
   in flight.

A revert that finds our pin already SAVED TO DISK by another tool
(``REVERT_PERSISTED``) does not edit disk: it emits ``WARN_PIN_PERSISTED``
and keeps the journal entry, so the next startup warns again.

The pin's lifetime lock, taken by ``record_pin``, stops another instance's
recovery from reverting a live pin. It is held until the session is done with
the pin: ``CLEAR_JOURNAL`` releases it with the entry, and a session that
stops while KEEPING the entry emits ``RELEASE_PIN_LOCK`` so that recovery can
take the entry over. A crash releases it too.

Executor contract: every ``PIN`` and ``REVERT`` action must produce exactly
one result event (:py:func:`pin_event` / :py:func:`revert_event`); the
journal entry is cleared only on ``CLEAR_JOURNAL``. NEVER revert on the 20 s
"unknown" handoff result (``HANDOFF_UNKNOWN``). Events that do not fit the
current state are ignored.
"""

from __future__ import annotations

import dataclasses
import enum
from dataclasses import dataclass
from typing import Optional

from gatepath.mac_pin_clock import PinClock
from gatepath.mac_pin_journal_write import JournalWrite
from gatepath.nm_profile_pin import (
    Observed,
    PinOutcome,
    PinResult,
    RevertOutcome,
    RevertResult,
)

#: Upper bound on how long a pin may stay in place, counted from the pin: the
#: portal window's 10 min auto-close plus a margin for the handoff.
PIN_MAX_SECONDS = 15 * 60.0
#: Delay before retrying an inconclusive revert (an Update2 may be pending).
REVERT_RETRY_SECONDS = 30.0
#: Reverts attempted before leaving the entry to startup recovery.
MAX_REVERT_ATTEMPTS = 5


class Phase(enum.Enum):
    SETTING_UP = "setting_up"
    JOURNALING = "journaling"
    PINNING = "pinning"
    RESOLVING = "resolving"
    LAUNCHING = "launching"
    LIVE = "live"
    ENDED = "ended"


class PinState(enum.Enum):
    NONE = "none"  # nothing pinned, no journal entry outstanding
    IN_FLIGHT = "in_flight"  # PIN issued
    OWED = "owed"  # pinned or possibly pinned; a revert is owed
    REVERTING = "reverting"  # REVERT issued
    RELEASED = "released"  # journal entry cleared
    PERSISTED = "persisted"  # pin saved to disk by another tool; warned, entry kept
    ABANDONED = "abandoned"  # gave up; entry left to startup recovery


class Event(enum.Enum):
    SETUP_OK = "setup_ok"
    SETUP_REFUSED = "setup_refused"
    JOURNAL_OK = "journal_ok"
    JOURNAL_FAILED = "journal_failed"
    JOURNAL_HAS_ENTRY = "journal_has_entry"  # profile already journaled: never pin again
    JOURNAL_BLOCKED = "journal_blocked"  # unreadable or full: warn, never pin
    JOURNAL_DIR_NOT_PRIVATE = "journal_dir_not_private"  # warn (directory + mode), never pin
    PIN_OK = "pin_ok"
    PIN_OK_FLAG_UNSEEN = "pin_ok_flag_unseen"  # applied, but NM did not mark it Unsaved
    PIN_FAILED = "pin_failed"
    PIN_AMBIGUOUS = "pin_ambiguous"
    REVERT_OK = "revert_ok"
    REVERT_SAW_ORIGINAL = "revert_saw_original"
    REVERT_SAW_OTHER = "revert_saw_other"
    REVERT_FAILED = "revert_failed"
    REVERT_PERSISTED = "revert_persisted"
    REVERT_FLAG_UNRELIABLE = "revert_flag_unreliable"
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
    CONFIRM_JOURNAL = "confirm_journal"  # mark the entry confirmed; no result event
    CLEAR_JOURNAL = "clear_journal"  # clear_pin: drop the entry, release the pin's lock
    RELEASE_PIN_LOCK = "release_pin_lock"  # release_pin: the entry stays, for recovery
    LAUNCH = "launch"
    REVERT = "revert"
    WARN_PIN_PERSISTED = "warn_pin_persisted"  # surface to the user; no MAC
    WARN_JOURNAL = "warn_journal"  # unreadable/full: show the path and the reset
    WARN_DIRECTORY_NOT_PRIVATE = "warn_directory_not_private"  # show directory + mode; no reset
    WARN_PROFILE_HAS_ENTRY = "warn_profile_has_entry"  # not pinned: an earlier pin is unresolved
    #: Gave up reverting: "pin possibly still active until reboot".
    WARN_PIN_MAY_PERSIST = "warn_pin_may_persist"
    DISENGAGE = "disengage"


_REVERT_RESULTS = frozenset({
    Event.REVERT_OK, Event.REVERT_SAW_OTHER, Event.REVERT_SAW_ORIGINAL,
    Event.REVERT_FAILED, Event.REVERT_PERSISTED, Event.REVERT_FLAG_UNRELIABLE,
})
_TERMINAL_PIN = frozenset(
    {PinState.NONE, PinState.RELEASED, PinState.ABANDONED, PinState.PERSISTED}
)


@dataclass(frozen=True)
class PinSession:
    phase: Phase
    pin: PinState = PinState.NONE
    deadline: Optional[float] = None
    setup_done: bool = False
    disengaged: bool = False
    attempts: int = 0
    #: PIN_OK was received: NM acknowledged our Update2, so nothing of ours
    #: is still queued and a third party's value means the pin is gone.
    confirmed: bool = False
    #: PIN_OK (not PIN_OK_FLAG_UNSEEN): NM marked our pin Unsaved. The executor
    #: records it on CONFIRM_JOURNAL and passes it to every REVERT.
    flag_verified: bool = False
    #: The previous revert result, to stop retrying one that cannot change.
    last_revert: Optional[Event] = None

    @property
    def finished(self) -> bool:
        return self.phase is Phase.ENDED and self.pin in _TERMINAL_PIN


Transition = tuple[PinSession, tuple[Action, ...]]


def start() -> Transition:
    return PinSession(phase=Phase.SETTING_UP), (Action.SETUP,)


def pin_event(result: PinResult) -> Event:
    if result.outcome is PinOutcome.PINNED:
        return Event.PIN_OK if result.unsaved_flag_seen else Event.PIN_OK_FLAG_UNSEEN
    if result.outcome is PinOutcome.AMBIGUOUS:
        return Event.PIN_AMBIGUOUS
    return Event.PIN_FAILED  # NOT_APPLIED, PROFILE_CHANGED, NOT_WIFI: never sent


_JOURNAL_EVENTS = {
    JournalWrite.OK: Event.JOURNAL_OK,
    JournalWrite.PROFILE_HAS_ENTRY: Event.JOURNAL_HAS_ENTRY,
    JournalWrite.UNREADABLE: Event.JOURNAL_BLOCKED,
    JournalWrite.FULL: Event.JOURNAL_BLOCKED,
    JournalWrite.FAILED: Event.JOURNAL_FAILED,
    JournalWrite.LOCKED: Event.JOURNAL_FAILED,
    JournalWrite.DIRECTORY_NOT_PRIVATE: Event.JOURNAL_DIR_NOT_PRIVATE,
}


def journal_event(status: JournalWrite) -> Event:
    """Map :py:func:`gatepath.mac_pin_journal_write.record_pin` to the next event."""
    return _JOURNAL_EVENTS[status]


def revert_event(result: RevertResult) -> Event:
    if result.outcome is RevertOutcome.REVERTED:
        return Event.REVERT_OK
    if result.outcome is RevertOutcome.PIN_PERSISTED:
        return Event.REVERT_PERSISTED
    if result.outcome is RevertOutcome.UNSAVED_FLAG_UNRELIABLE:
        return Event.REVERT_FLAG_UNRELIABLE
    if result.outcome is RevertOutcome.VALUE_CHANGED and result.observed is Observed.OTHER:
        return Event.REVERT_SAW_OTHER
    if result.outcome is RevertOutcome.VALUE_CHANGED and result.observed is Observed.ORIGINAL:
        return Event.REVERT_SAW_ORIGINAL
    return Event.REVERT_FAILED  # inconclusive: keep the entry, stay owed


def _with(session: PinSession, *actions: Action, **changes: object) -> Transition:
    return dataclasses.replace(session, **changes), actions


def _start_revert(session: PinSession) -> Transition:
    return _with(session, Action.REVERT, pin=PinState.REVERTING, attempts=session.attempts + 1)


def _launch_if_resolving(transition: Transition) -> Transition:
    session, actions = transition
    if session.phase is Phase.RESOLVING:
        return _with(session, *actions, Action.LAUNCH, phase=Phase.LAUNCHING)
    return transition


def _on_pin_result(session: PinSession, event: Event, now: float) -> Optional[Transition]:
    if session.pin is not PinState.IN_FLIGHT:
        return None
    if event in (Event.PIN_OK, Event.PIN_OK_FLAG_UNSEEN):
        result = _with(
            session, Action.CONFIRM_JOURNAL,
            pin=PinState.OWED, deadline=now + PIN_MAX_SECONDS, confirmed=True,
            flag_verified=event is Event.PIN_OK,
        )
    elif event is Event.PIN_FAILED:
        result = _with(session, Action.CLEAR_JOURNAL, pin=PinState.RELEASED)
    else:
        result = _start_revert(dataclasses.replace(session, deadline=now + PIN_MAX_SECONDS))
        if session.phase is Phase.PINNING:
            return _with(result[0], *result[1], phase=Phase.RESOLVING)
        return result
    if session.phase is Phase.PINNING:
        return _with(result[0], *result[1], Action.LAUNCH, phase=Phase.LAUNCHING)
    return result


def _on_revert_result(session: PinSession, event: Event, now: float) -> Optional[Transition]:
    if session.pin is not PinState.REVERTING:
        return None
    if event is Event.REVERT_PERSISTED:
        # Keep the entry: the next startup recovery warns again, then drops it.
        return _launch_if_resolving(_with(
            session, Action.WARN_PIN_PERSISTED, Action.RELEASE_PIN_LOCK, pin=PinState.PERSISTED,
        ))
    if event is Event.REVERT_OK or (event is Event.REVERT_SAW_OTHER and session.confirmed):
        return _launch_if_resolving(_with(session, Action.CLEAR_JOURNAL, pin=PinState.RELEASED))
    repeated = event is Event.REVERT_FLAG_UNRELIABLE and session.last_revert is event
    if repeated or session.attempts >= MAX_REVERT_ATTEMPTS:
        # Startup recovery keeps the entry; the user is told the pin may stay.
        return _launch_if_resolving(_with(
            session, Action.WARN_PIN_MAY_PERSIST, Action.RELEASE_PIN_LOCK,
            pin=PinState.ABANDONED, deadline=None, last_revert=event,
        ))
    delay = PIN_MAX_SECONDS if session.phase is Phase.RESOLVING else REVERT_RETRY_SECONDS
    return _launch_if_resolving(_with(session, pin=PinState.OWED, deadline=now + delay, last_revert=event))


def _on_launch_result(session: PinSession, event: Event) -> Optional[Transition]:
    if session.phase is not Phase.LAUNCHING:
        return None
    if event is Event.LAUNCH_OK:
        return _with(session, phase=Phase.LIVE)
    revert, actions = _start_revert(session) if session.pin is PinState.OWED else (session, ())
    return _with(revert, *actions, Action.DISENGAGE, phase=Phase.ENDED, disengaged=True)


def _on_trigger(session: PinSession, event: Event, now: float) -> Optional[Transition]:
    if session.pin is not PinState.OWED:
        return None
    if event is Event.TICK and (session.deadline is None or now < session.deadline):
        return None
    return _start_revert(session)


def _on_shutdown(session: PinSession) -> Transition:
    owed = session.pin in (PinState.OWED, PinState.IN_FLIGHT)
    revert, actions = _start_revert(session) if owed else (session, ())
    teardown = session.setup_done and not session.disengaged
    extra = (Action.DISENGAGE,) if teardown else ()
    return _with(revert, *actions, *extra, phase=Phase.ENDED, disengaged=session.disengaged or teardown)


def _on_sequence(session: PinSession, event: Event) -> Optional[Transition]:
    key = (session.phase, event)
    if key == (Phase.SETTING_UP, Event.SETUP_OK):
        return _with(session, Action.WRITE_JOURNAL, phase=Phase.JOURNALING, setup_done=True)
    if key == (Phase.SETTING_UP, Event.SETUP_REFUSED):
        return _with(session, phase=Phase.ENDED)
    if key == (Phase.JOURNALING, Event.JOURNAL_OK):
        return _with(session, Action.PIN, phase=Phase.PINNING, pin=PinState.IN_FLIGHT)
    if key == (Phase.JOURNALING, Event.JOURNAL_FAILED):
        return _with(session, Action.LAUNCH, phase=Phase.LAUNCHING)
    if key == (Phase.JOURNALING, Event.JOURNAL_HAS_ENTRY):
        return _with(session, Action.WARN_PROFILE_HAS_ENTRY, Action.LAUNCH, phase=Phase.LAUNCHING)
    if key == (Phase.JOURNALING, Event.JOURNAL_BLOCKED):
        return _with(session, Action.WARN_JOURNAL, Action.LAUNCH, phase=Phase.LAUNCHING)
    if key == (Phase.JOURNALING, Event.JOURNAL_DIR_NOT_PRIVATE):
        return _with(session, Action.WARN_DIRECTORY_NOT_PRIVATE, Action.LAUNCH, phase=Phase.LAUNCHING)
    return None


def step_at(session: PinSession, event: Event, clock: PinClock) -> Transition:
    """:py:func:`step` at ``clock.boottime()``: what the wiring calls, with the
    same clock it gives recovery, so wall-clock steps move no deadline."""
    return step(session, event, clock.boottime())


def step(session: PinSession, event: Event, now: float) -> Transition:
    """Apply one event. Returns the new session and the actions to run, in order."""
    if event is Event.SETUP_OK and session.phase is Phase.ENDED and not session.setup_done:
        # Setup completed after shutdown: the netns is up and must come down once.
        return _with(session, Action.DISENGAGE, setup_done=True, disengaged=True)
    if session.finished or event is Event.HANDOFF_UNKNOWN:
        return session, ()
    if event is Event.APP_SHUTDOWN:
        result: Optional[Transition] = _on_shutdown(session)
    elif event in (Event.PIN_OK, Event.PIN_OK_FLAG_UNSEEN, Event.PIN_FAILED, Event.PIN_AMBIGUOUS):
        result = _on_pin_result(session, event, now)
    elif event in _REVERT_RESULTS:
        result = _on_revert_result(session, event, now)
    elif event in (Event.LAUNCH_OK, Event.LAUNCH_REFUSED):
        result = _on_launch_result(session, event)
    elif event in (Event.PINNED_PROFILE_ACTIVATED, Event.OTHER_PROFILE_ACTIVATED, Event.TICK):
        result = _on_trigger(session, event, now)
    else:
        result = _on_sequence(session, event)
    return result if result is not None else (session, ())
