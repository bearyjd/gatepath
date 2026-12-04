"""Sequencing contract for an opt-in MAC pin session (pure state machine)."""

from __future__ import annotations

import pytest

from gatepath.mac_pin_session import (
    PIN_MAX_SECONDS,
    Action,
    Event,
    Phase,
    PinSession,
    start,
    step,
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


def test_start_runs_setup_first_with_nothing_pinned() -> None:
    session, actions = start()
    assert actions == (Action.SETUP,)
    assert session.phase is Phase.SETTING_UP
    assert session.pinned is False


def test_setup_refusal_needs_no_revert() -> None:
    session, actions = _run([Event.SETUP_REFUSED])
    assert actions == [Action.SETUP]
    assert session.phase is Phase.FINISHED


def test_happy_path_order_is_journal_then_pin_then_launch() -> None:
    session, actions = _run(_LIVE)
    assert actions == [Action.SETUP, Action.WRITE_JOURNAL, Action.PIN, Action.LAUNCH]
    assert session.phase is Phase.LIVE
    assert session.pinned is True


def test_deadline_starts_at_pin_not_launch() -> None:
    session, _ = _run(_PINNED, now=T0)
    assert session.deadline == T0 + PIN_MAX_SECONDS
    session, actions = step(session, Event.TICK, T0 + PIN_MAX_SECONDS)
    assert actions == (Action.REVERT,)


def test_journal_failure_skips_the_pin_and_still_launches() -> None:
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_FAILED])
    assert actions == [Action.SETUP, Action.WRITE_JOURNAL, Action.LAUNCH]
    assert session.pinned is False


def test_definite_pin_failure_clears_journal_and_continues_unpinned() -> None:
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_FAILED])
    assert actions[-2:] == [Action.CLEAR_JOURNAL, Action.LAUNCH]
    assert session.pinned is False
    session, _ = step(session, Event.LAUNCH_OK, T0)
    _, more = step(session, Event.PINNED_PROFILE_ACTIVATED, T0)
    assert Action.REVERT not in more


def test_ambiguous_pin_compare_and_reverts_before_launch() -> None:
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_AMBIGUOUS])
    assert actions[-1] is Action.REVERT
    assert Action.CLEAR_JOURNAL not in actions and Action.LAUNCH not in actions
    assert session.phase is Phase.RESOLVING


@pytest.mark.parametrize("result", [Event.REVERT_OK, Event.REVERT_VALUE_CHANGED])
def test_ambiguous_pin_resolved_clears_journal_then_launches_unpinned(result: Event) -> None:
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_AMBIGUOUS, result])
    assert actions[-2:] == [Action.CLEAR_JOURNAL, Action.LAUNCH]
    assert session.pinned is False


def test_ambiguous_pin_unresolved_keeps_journal_and_treats_as_pinned() -> None:
    session, actions = _run(
        [Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_AMBIGUOUS, Event.REVERT_FAILED]
    )
    assert actions[-1] is Action.LAUNCH
    assert Action.CLEAR_JOURNAL not in actions
    assert session.pinned is True
    assert session.deadline is not None


def test_launch_refusal_reverts_then_disengages() -> None:
    session, actions = _run(_PINNED + [Event.LAUNCH_REFUSED])
    assert actions[-2:] == [Action.REVERT, Action.DISENGAGE]
    assert session.phase is Phase.REVERTING


def test_launch_refusal_without_pin_only_disengages() -> None:
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_FAILED, Event.LAUNCH_REFUSED])
    assert actions[-1:] == [Action.DISENGAGE]
    assert Action.REVERT not in actions
    assert session.phase is Phase.FINISHED


@pytest.mark.parametrize(
    "event", [Event.PINNED_PROFILE_ACTIVATED, Event.OTHER_PROFILE_ACTIVATED]
)
def test_live_revert_triggers(event: Event) -> None:
    session, _ = _run(_LIVE)
    session, actions = step(session, event, T0 + 1)
    assert actions == (Action.REVERT,)
    assert session.phase is Phase.REVERTING
    assert step(session, event, T0 + 2)[1] == ()


@pytest.mark.parametrize("result", [Event.REVERT_OK, Event.REVERT_VALUE_CHANGED])
def test_journal_cleared_only_after_revert_outcome_known(result: Event) -> None:
    session, _ = _run(_LIVE + [Event.PINNED_PROFILE_ACTIVATED])
    session, actions = step(session, result, T0)
    assert actions == (Action.CLEAR_JOURNAL,)
    assert session.phase is Phase.FINISHED


def test_failed_revert_keeps_journal_for_startup_recovery() -> None:
    session, _ = _run(_LIVE + [Event.PINNED_PROFILE_ACTIVATED])
    session, actions = step(session, Event.REVERT_FAILED, T0)
    assert actions == ()
    assert session.phase is Phase.FINISHED


def test_timeout_reverts_only_at_deadline() -> None:
    session, _ = _run(_LIVE)
    session, actions = step(session, Event.TICK, T0 + PIN_MAX_SECONDS - 0.001)
    assert actions == ()
    session, actions = step(session, Event.TICK, T0 + PIN_MAX_SECONDS)
    assert actions == (Action.REVERT,)


def test_timeout_also_covers_a_launch_that_never_reports() -> None:
    session, _ = _run(_PINNED)
    _, actions = step(session, Event.TICK, T0 + PIN_MAX_SECONDS)
    assert actions == (Action.REVERT,)


def test_unknown_handoff_result_never_reverts() -> None:
    session, _ = _run(_LIVE)
    session2, actions = step(session, Event.HANDOFF_UNKNOWN, T0 + 20)
    assert actions == ()
    assert session2 == session


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([], ()),
        ([Event.SETUP_OK], (Action.DISENGAGE,)),
        ([Event.SETUP_OK, Event.JOURNAL_OK], (Action.REVERT, Action.DISENGAGE)),
        (_PINNED, (Action.REVERT, Action.DISENGAGE)),
        ([Event.SETUP_OK, Event.JOURNAL_FAILED], (Action.DISENGAGE,)),
        (_LIVE, (Action.REVERT, Action.DISENGAGE)),
    ],
)
def test_shutdown_reverts_if_owed_and_disengages_once_setup_succeeded(
    events: list[Event], expected: tuple
) -> None:
    session, _ = _run(events)
    _, actions = step(session, Event.APP_SHUTDOWN, T0)
    assert actions == expected


def test_out_of_order_events_are_ignored() -> None:
    session, _ = start()
    for event in (Event.PIN_OK, Event.LAUNCH_OK, Event.PINNED_PROFILE_ACTIVATED, Event.TICK,
                  Event.REVERT_OK, Event.PIN_AMBIGUOUS):
        new, actions = step(session, event, T0)
        assert actions == ()
        assert new == session


def test_session_is_immutable() -> None:
    session, _ = start()
    with pytest.raises(Exception):
        session.pinned = True  # type: ignore[misc]


def test_max_pin_is_bounded() -> None:
    assert 0 < PIN_MAX_SECONDS <= 3600
