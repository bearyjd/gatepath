"""Sequencing contract for an opt-in MAC pin session (pure state machine)."""

from __future__ import annotations

import pytest

from gatepath.mac_pin_session import (
    MAX_REVERT_ATTEMPTS,
    PIN_MAX_SECONDS,
    REVERT_RETRY_SECONDS,
    Action,
    Event,
    Phase,
    PinSession,
    PinState,
    pin_event,
    revert_event,
    start,
    step,
)
from gatepath.nm_profile_pin import (
    Observed,
    PinOutcome,
    PinResult,
    RevertOutcome,
    RevertResult,
)

T0 = 1000.0


def _run(events: list[Event], now: float = T0) -> tuple[PinSession, list[Action]]:
    session, actions = start()
    out = list(actions)
    for event in events:
        session, more = step(session, event, now)
        out.extend(more)
    return session, out


_PINNED = [Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_OK]
_LIVE = _PINNED + [Event.LAUNCH_OK]
_AMBIG = [Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_AMBIGUOUS]


def test_start_runs_setup_first_with_nothing_pinned() -> None:
    session, actions = start()
    assert actions == (Action.SETUP,)
    assert session.phase is Phase.SETTING_UP
    assert session.pin is PinState.NONE


def test_setup_refusal_needs_no_revert_or_teardown() -> None:
    session, actions = _run([Event.SETUP_REFUSED])
    assert actions == [Action.SETUP]
    assert session.finished


def test_happy_path_order_is_journal_then_pin_then_launch() -> None:
    session, actions = _run(_LIVE)
    assert actions == [
        Action.SETUP, Action.WRITE_JOURNAL, Action.PIN, Action.CONFIRM_JOURNAL, Action.LAUNCH,
    ]
    assert session.phase is Phase.LIVE
    assert session.pin is PinState.OWED


def test_deadline_starts_at_pin() -> None:
    session, _ = _run(_PINNED)
    assert session.deadline == T0 + PIN_MAX_SECONDS


def test_journal_failure_skips_the_pin_and_still_launches() -> None:
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_FAILED])
    assert actions == [Action.SETUP, Action.WRITE_JOURNAL, Action.LAUNCH]
    assert session.pin is PinState.NONE


def test_definite_pin_failure_clears_journal_and_continues_unpinned() -> None:
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_FAILED])
    assert actions[-2:] == [Action.CLEAR_JOURNAL, Action.LAUNCH]
    assert session.pin is PinState.RELEASED


# ── ambiguous pin: possibly pinned, never "never pinned" ───────────────────


def test_ambiguous_pin_compare_and_reverts_before_launch() -> None:
    session, actions = _run(_AMBIG)
    assert actions[-1] is Action.REVERT
    assert Action.CLEAR_JOURNAL not in actions and Action.LAUNCH not in actions
    assert session.phase is Phase.RESOLVING


def test_ambiguous_resolved_clears_journal_then_launches() -> None:
    session, actions = _run(_AMBIG + [Event.REVERT_OK])
    assert actions[-2:] == [Action.CLEAR_JOURNAL, Action.LAUNCH]
    assert session.pin is PinState.RELEASED


@pytest.mark.parametrize("result", [Event.REVERT_SAW_ORIGINAL, Event.REVERT_FAILED])
def test_ambiguous_inconclusive_keeps_journal_and_stays_possibly_pinned(result: Event) -> None:
    session, actions = _run(_AMBIG + [result])
    assert actions[-1] is Action.LAUNCH
    assert Action.CLEAR_JOURNAL not in actions
    assert session.pin is PinState.OWED
    assert session.deadline is not None


def test_inconclusive_then_trigger_reverts_again() -> None:
    session, _ = _run(_AMBIG + [Event.REVERT_SAW_ORIGINAL, Event.LAUNCH_OK])
    session, actions = step(session, Event.PINNED_PROFILE_ACTIVATED, T0 + 5)
    assert actions == (Action.REVERT,)
    session, actions = step(session, Event.REVERT_OK, T0 + 6)
    assert actions == (Action.CLEAR_JOURNAL,)


def test_inconclusive_revert_after_a_trigger_retries_later_then_gives_up() -> None:
    session, _ = _run(_LIVE + [Event.PINNED_PROFILE_ACTIVATED])
    now = T0
    for _ in range(MAX_REVERT_ATTEMPTS - 1):
        session, actions = step(session, Event.REVERT_SAW_ORIGINAL, now)
        assert actions == ()
        assert session.pin is PinState.OWED
        assert step(session, Event.TICK, now + REVERT_RETRY_SECONDS - 1)[1] == ()
        now += REVERT_RETRY_SECONDS
        session, actions = step(session, Event.TICK, now)
        assert actions == (Action.REVERT,)
    session, actions = step(session, Event.REVERT_FAILED, now)
    # Journal kept for startup recovery; the user is told the pin may stay.
    assert actions == (Action.WARN_PIN_MAY_PERSIST, Action.RELEASE_PIN_LOCK)
    assert session.pin is PinState.ABANDONED


# ── launch, triggers, timeout ──────────────────────────────────────────────


def test_launch_refusal_reverts_and_disengages() -> None:
    session, actions = _run(_PINNED + [Event.LAUNCH_REFUSED])
    assert actions[-2:] == [Action.REVERT, Action.DISENGAGE]
    session, actions = step(session, Event.REVERT_OK, T0)
    assert actions == (Action.CLEAR_JOURNAL,)
    assert session.finished


def test_launch_refusal_without_pin_only_disengages() -> None:
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_FAILED, Event.LAUNCH_REFUSED])
    assert actions[-1:] == [Action.DISENGAGE]
    assert Action.REVERT not in actions
    assert session.finished


def test_deadline_before_launch_outcome_still_disengages_on_refusal() -> None:
    session, _ = _run(_PINNED)
    session, actions = step(session, Event.TICK, T0 + PIN_MAX_SECONDS)
    assert actions == (Action.REVERT,)
    session, actions = step(session, Event.REVERT_OK, T0 + PIN_MAX_SECONDS)
    assert actions == (Action.CLEAR_JOURNAL,)
    session, actions = step(session, Event.LAUNCH_REFUSED, T0 + PIN_MAX_SECONDS + 1)
    assert actions == (Action.DISENGAGE,)


@pytest.mark.parametrize("event", [Event.PINNED_PROFILE_ACTIVATED, Event.OTHER_PROFILE_ACTIVATED])
def test_live_revert_triggers(event: Event) -> None:
    session, _ = _run(_LIVE)
    session, actions = step(session, event, T0 + 1)
    assert actions == (Action.REVERT,)
    assert step(session, event, T0 + 2)[1] == ()  # one revert in flight at a time


def test_failed_revert_on_a_trigger_keeps_journal() -> None:
    session, _ = _run(_LIVE + [Event.PINNED_PROFILE_ACTIVATED])
    _, actions = step(session, Event.REVERT_FAILED, T0)
    assert Action.CLEAR_JOURNAL not in actions


def test_timeout_reverts_only_at_deadline() -> None:
    session, _ = _run(_LIVE)
    assert step(session, Event.TICK, T0 + PIN_MAX_SECONDS - 0.001)[1] == ()
    assert step(session, Event.TICK, T0 + PIN_MAX_SECONDS)[1] == (Action.REVERT,)


def test_unknown_handoff_result_never_reverts() -> None:
    session, _ = _run(_LIVE)
    session2, actions = step(session, Event.HANDOFF_UNKNOWN, T0 + 20)
    assert actions == ()
    assert session2 == session


# ── shutdown ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([], ()),
        ([Event.SETUP_OK], (Action.DISENGAGE,)),
        ([Event.SETUP_OK, Event.JOURNAL_OK], (Action.REVERT, Action.DISENGAGE)),
        (_PINNED, (Action.REVERT, Action.DISENGAGE)),
        ([Event.SETUP_OK, Event.JOURNAL_FAILED], (Action.DISENGAGE,)),
        (_LIVE, (Action.REVERT, Action.DISENGAGE)),
        # RESOLVING: a revert is already in flight; no second REVERT is sent.
        (_AMBIG, (Action.DISENGAGE,)),
    ],
)
def test_shutdown(events: list[Event], expected: tuple) -> None:
    session, _ = _run(events)
    _, actions = step(session, Event.APP_SHUTDOWN, T0)
    assert actions == expected


def test_shutdown_in_resolving_keeps_journal_until_the_revert_result() -> None:
    session, _ = _run(_AMBIG + [Event.APP_SHUTDOWN])
    assert session.pin is PinState.REVERTING
    _, actions = step(session, Event.REVERT_OK, T0)
    assert actions == (Action.CLEAR_JOURNAL,)


def test_shutdown_after_a_trigger_revert_disengages_once() -> None:
    session, _ = _run(_LIVE + [Event.PINNED_PROFILE_ACTIVATED])
    session, actions = step(session, Event.APP_SHUTDOWN, T0)
    assert actions == (Action.DISENGAGE,)
    assert step(session, Event.APP_SHUTDOWN, T0)[1] == ()


def test_shutdown_after_launch_refusal_does_not_disengage_twice() -> None:
    session, _ = _run([Event.SETUP_OK, Event.JOURNAL_FAILED, Event.LAUNCH_REFUSED])
    assert step(session, Event.APP_SHUTDOWN, T0)[1] == ()


def test_out_of_order_events_are_ignored() -> None:
    session, _ = start()
    for event in (Event.PIN_OK, Event.LAUNCH_OK, Event.PINNED_PROFILE_ACTIVATED, Event.TICK,
                  Event.REVERT_OK, Event.PIN_AMBIGUOUS, Event.LAUNCH_REFUSED):
        new, actions = step(session, event, T0)
        assert actions == ()
        assert new == session


def test_session_is_immutable() -> None:
    session, _ = start()
    with pytest.raises(Exception):
        session.pin = PinState.OWED  # type: ignore[misc]


def test_bounds() -> None:
    assert 0 < PIN_MAX_SECONDS <= 3600
    assert 0 < REVERT_RETRY_SECONDS < PIN_MAX_SECONDS
    assert 1 < MAX_REVERT_ATTEMPTS <= 10


# ── adapter-result → event mapping ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("outcome", "event"),
    [
        (PinOutcome.PINNED, Event.PIN_OK_FLAG_UNSEEN),  # flag not seen by default
        (PinOutcome.AMBIGUOUS, Event.PIN_AMBIGUOUS),
        (PinOutcome.NOT_APPLIED, Event.PIN_FAILED),
        (PinOutcome.PROFILE_CHANGED, Event.PIN_FAILED),
        (PinOutcome.NOT_WIFI, Event.PIN_FAILED),
    ],
)
def test_pin_event(outcome: PinOutcome, event: Event) -> None:
    assert pin_event(PinResult(outcome)) is event


def test_every_pin_outcome_maps() -> None:
    for outcome in PinOutcome:
        assert isinstance(pin_event(PinResult(outcome)), Event)


@pytest.mark.parametrize(
    ("result", "event"),
    [
        (RevertResult(RevertOutcome.REVERTED, Observed.PIN), Event.REVERT_OK),
        (RevertResult(RevertOutcome.VALUE_CHANGED, Observed.OTHER), Event.REVERT_SAW_OTHER),
        (RevertResult(RevertOutcome.VALUE_CHANGED, Observed.ORIGINAL), Event.REVERT_SAW_ORIGINAL),
        (RevertResult(RevertOutcome.NM_ERROR, Observed.PIN), Event.REVERT_FAILED),
        (RevertResult(RevertOutcome.NM_ERROR), Event.REVERT_FAILED),
        (RevertResult(RevertOutcome.NOT_WIFI), Event.REVERT_FAILED),
        (RevertResult(RevertOutcome.VALUE_CHANGED), Event.REVERT_FAILED),
    ],
)
def test_revert_event(result: RevertResult, event: Event) -> None:
    assert revert_event(result) is event


# ── an unconfirmed pin may still land: OTHER is inconclusive too ───────────


def test_ambiguous_then_third_party_value_keeps_journal() -> None:
    session, actions = _run(_AMBIG + [Event.REVERT_SAW_OTHER])
    assert Action.CLEAR_JOURNAL not in actions
    assert actions[-1] is Action.LAUNCH
    assert session.pin is PinState.OWED


def test_confirmed_pin_then_third_party_value_clears_journal() -> None:
    session, _ = _run(_LIVE + [Event.PINNED_PROFILE_ACTIVATED])
    _, actions = step(session, Event.REVERT_SAW_OTHER, T0)
    assert actions == (Action.CLEAR_JOURNAL,)


def test_shutdown_while_pin_in_flight_then_other_is_inconclusive() -> None:
    session, _ = _run([Event.SETUP_OK, Event.JOURNAL_OK, Event.APP_SHUTDOWN])
    _, actions = step(session, Event.REVERT_SAW_OTHER, T0)
    assert Action.CLEAR_JOURNAL not in actions


def test_only_a_confirmed_pin_marks_the_journal_entry_confirmed() -> None:
    _, actions = _run(_AMBIG + [Event.REVERT_SAW_ORIGINAL])
    assert Action.CONFIRM_JOURNAL not in actions


def test_pin_persisted_warns_and_keeps_the_journal() -> None:
    session, _ = _run(_LIVE + [Event.PINNED_PROFILE_ACTIVATED])
    session, actions = step(session, Event.REVERT_PERSISTED, T0)
    assert actions == (Action.WARN_PIN_PERSISTED, Action.RELEASE_PIN_LOCK)
    assert session.pin is PinState.PERSISTED
    assert step(session, Event.TICK, T0 + PIN_MAX_SECONDS * 2)[1] == ()


def test_revert_event_maps_persisted() -> None:
    assert revert_event(RevertResult(RevertOutcome.PIN_PERSISTED, Observed.PIN)) is Event.REVERT_PERSISTED


def test_setup_ok_arriving_after_shutdown_disengages_exactly_once() -> None:
    session, _ = _run([Event.APP_SHUTDOWN])
    session, actions = step(session, Event.SETUP_OK, T0)
    assert actions == (Action.DISENGAGE,)
    assert step(session, Event.SETUP_OK, T0)[1] == ()
    assert step(session, Event.APP_SHUTDOWN, T0)[1] == ()


# ── journal write results on the pin path ──────────────────────────────────


def test_profile_with_an_existing_entry_launches_without_pinning() -> None:
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_HAS_ENTRY])
    assert actions == [Action.SETUP, Action.WRITE_JOURNAL, Action.WARN_PROFILE_HAS_ENTRY, Action.LAUNCH]
    assert session.pin is PinState.NONE


def test_unreadable_or_full_journal_warns_the_user_and_does_not_pin() -> None:
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_BLOCKED])
    assert actions == [Action.SETUP, Action.WRITE_JOURNAL, Action.WARN_JOURNAL, Action.LAUNCH]
    assert session.pin is PinState.NONE


def test_journal_event_maps_every_write_status() -> None:
    from gatepath.mac_pin_journal_write import JournalWrite
    from gatepath.mac_pin_session import journal_event

    assert journal_event(JournalWrite.OK) is Event.JOURNAL_OK
    assert journal_event(JournalWrite.PROFILE_HAS_ENTRY) is Event.JOURNAL_HAS_ENTRY
    assert journal_event(JournalWrite.UNREADABLE) is Event.JOURNAL_BLOCKED
    assert journal_event(JournalWrite.FULL) is Event.JOURNAL_BLOCKED
    assert journal_event(JournalWrite.FAILED) is Event.JOURNAL_FAILED
    assert journal_event(JournalWrite.LOCKED) is Event.JOURNAL_FAILED
    for status in JournalWrite:
        journal_event(status)  # KeyError for a status added without a mapping



def test_step_at_reads_the_shared_clock_boot_time_not_the_wall_clock() -> None:
    from gatepath.mac_pin_session import step_at
    from tests.pin_clock import clock_at

    session, _ = _run(_LIVE[:-1])
    session, _ = step_at(session, Event.LAUNCH_OK, clock_at(T0, wall=0.0))
    # Pinned at T0 on boot time; a wall-clock jump forward does not expire it.
    assert step_at(session, Event.TICK, clock_at(T0 + 1, wall=10**10))[1] == ()
    assert step_at(session, Event.TICK, clock_at(T0 + PIN_MAX_SECONDS, wall=0.0))[1] == (Action.REVERT,)



# ── Unsaved-flag verification travels with the session ─────────────────────


def test_pin_event_distinguishes_a_missing_unsaved_flag() -> None:
    from gatepath.nm_profile_pin import PinOutcome, PinResult

    assert pin_event(PinResult(PinOutcome.PINNED, unsaved_flag_seen=True)) is Event.PIN_OK
    assert pin_event(PinResult(PinOutcome.PINNED, unsaved_flag_seen=False)) is Event.PIN_OK_FLAG_UNSEEN


def test_pin_ok_verifies_the_flag_and_flag_unseen_does_not() -> None:
    verified, _ = _run([Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_OK])
    unseen, actions = _run([Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_OK_FLAG_UNSEEN])
    assert verified.flag_verified is True
    assert unseen.flag_verified is False and unseen.confirmed is True
    assert actions[-2:] == [Action.CONFIRM_JOURNAL, Action.LAUNCH]


def test_unreliable_flag_on_revert_keeps_the_entry_and_stays_owed() -> None:
    from gatepath.nm_profile_pin import Observed, RevertOutcome, RevertResult

    assert revert_event(RevertResult(RevertOutcome.UNSAVED_FLAG_UNRELIABLE, Observed.PIN)) is Event.REVERT_FLAG_UNRELIABLE
    session, _ = _run(_LIVE + [Event.PINNED_PROFILE_ACTIVATED])
    session, actions = step(session, Event.REVERT_FLAG_UNRELIABLE, T0)
    assert Action.CLEAR_JOURNAL not in actions
    assert session.pin is PinState.OWED


def test_a_journal_directory_that_is_not_private_gets_its_own_warning() -> None:
    from gatepath.mac_pin_journal_write import JournalWrite
    from gatepath.mac_pin_session import journal_event

    assert journal_event(JournalWrite.DIRECTORY_NOT_PRIVATE) is Event.JOURNAL_DIR_NOT_PRIVATE
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_DIR_NOT_PRIVATE])
    assert actions[-2:] == [Action.WARN_DIRECTORY_NOT_PRIVATE, Action.LAUNCH]
    assert session.pin is PinState.NONE



# ── a result that cannot change is not retried; giving up is visible ───────


def _reverting_live() -> PinSession:
    session, _ = _run(_LIVE + [Event.PINNED_PROFILE_ACTIVATED])
    assert session.pin is PinState.REVERTING
    return session


def test_two_unreliable_flag_results_in_a_row_stop_and_warn() -> None:
    session = _reverting_live()
    session, actions = step(session, Event.REVERT_FLAG_UNRELIABLE, T0)
    assert session.pin is PinState.OWED and Action.WARN_PIN_MAY_PERSIST not in actions
    session, _ = step(session, Event.TICK, T0 + PIN_MAX_SECONDS)
    session, actions = step(session, Event.REVERT_FLAG_UNRELIABLE, T0 + PIN_MAX_SECONDS)
    assert session.pin is PinState.ABANDONED
    assert actions == (Action.WARN_PIN_MAY_PERSIST, Action.RELEASE_PIN_LOCK)


def test_an_unreliable_result_between_other_failures_does_not_stop_early() -> None:
    session = _reverting_live()
    session, _ = step(session, Event.REVERT_FLAG_UNRELIABLE, T0)
    session, _ = step(session, Event.TICK, T0 + PIN_MAX_SECONDS)
    session, _ = step(session, Event.REVERT_FAILED, T0 + PIN_MAX_SECONDS)
    session, _ = step(session, Event.TICK, T0 + 2 * PIN_MAX_SECONDS)
    session, _ = step(session, Event.REVERT_FLAG_UNRELIABLE, T0 + 2 * PIN_MAX_SECONDS)
    assert session.pin is PinState.OWED


def test_abandoning_after_the_retry_bound_warns() -> None:
    session = _reverting_live()
    now = T0
    actions: tuple = ()
    while session.pin is not PinState.ABANDONED:
        session, actions = step(session, Event.REVERT_FAILED, now)
        now += PIN_MAX_SECONDS
        if session.pin is PinState.OWED:
            session, _ = step(session, Event.TICK, now)
    assert Action.WARN_PIN_MAY_PERSIST in actions
