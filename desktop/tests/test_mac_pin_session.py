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
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_OK, Event.LAUNCH_OK])
    assert actions == [Action.SETUP, Action.WRITE_JOURNAL, Action.PIN, Action.LAUNCH]
    assert session.phase is Phase.LIVE
    assert session.pinned is True
    assert session.deadline == T0 + PIN_MAX_SECONDS


def test_journal_failure_skips_the_pin_and_still_launches() -> None:
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_FAILED])
    assert actions == [Action.SETUP, Action.WRITE_JOURNAL, Action.LAUNCH]
    assert session.pinned is False


def test_pin_failure_continues_without_pin() -> None:
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_FAILED])
    assert actions[-2:] == [Action.CLEAR_JOURNAL, Action.LAUNCH]
    assert Action.PIN in actions
    assert session.pinned is False
    session, more = step(session, Event.LAUNCH_OK, T0)
    session, more = step(session, Event.APP_SHUTDOWN, T0)
    assert more == ()


def test_launch_refusal_reverts_then_disengages() -> None:
    session, actions = _run([Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_OK, Event.LAUNCH_REFUSED])
    assert actions[-2:] == [Action.REVERT, Action.DISENGAGE]
    assert session.phase is Phase.FINISHED
    assert session.pinned is False


def test_launch_refusal_without_pin_only_disengages() -> None:
    _, actions = _run([Event.SETUP_OK, Event.JOURNAL_FAILED, Event.LAUNCH_REFUSED])
    assert actions[-1:] == [Action.DISENGAGE]
    assert Action.REVERT not in actions


_LIVE = [Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_OK, Event.LAUNCH_OK]


@pytest.mark.parametrize(
    "event",
    [Event.PINNED_PROFILE_ACTIVATED, Event.OTHER_PROFILE_ACTIVATED, Event.APP_SHUTDOWN],
)
def test_live_revert_triggers(event: Event) -> None:
    session, _ = _run(_LIVE)
    session, actions = step(session, event, T0 + 1)
    assert actions == (Action.REVERT,)
    assert session.phase is Phase.FINISHED
    # Exactly once.
    assert step(session, event, T0 + 2)[1] == ()


def test_timeout_reverts_only_at_deadline() -> None:
    session, _ = _run(_LIVE)
    session, actions = step(session, Event.TICK, T0 + PIN_MAX_SECONDS - 0.001)
    assert actions == ()
    session, actions = step(session, Event.TICK, T0 + PIN_MAX_SECONDS)
    assert actions == (Action.REVERT,)


def test_unknown_handoff_result_never_reverts() -> None:
    session, _ = _run(_LIVE)
    session2, actions = step(session, Event.HANDOFF_UNKNOWN, T0 + 20)
    assert actions == ()
    assert session2 == session


def test_shutdown_while_pinned_before_launch_reverts() -> None:
    session, _ = _run([Event.SETUP_OK, Event.JOURNAL_OK, Event.PIN_OK])
    session, actions = step(session, Event.APP_SHUTDOWN, T0)
    assert actions == (Action.REVERT,)
    assert session.phase is Phase.FINISHED


def test_shutdown_while_pinning_reverts_defensively() -> None:
    # The pin call may have reached NM before the app died; compare-and-revert is safe.
    session, _ = _run([Event.SETUP_OK, Event.JOURNAL_OK])
    _, actions = step(session, Event.APP_SHUTDOWN, T0)
    assert actions == (Action.REVERT,)


def test_shutdown_before_pin_does_nothing() -> None:
    session, _ = _run([])
    _, actions = step(session, Event.APP_SHUTDOWN, T0)
    assert actions == ()


def test_out_of_order_events_are_ignored() -> None:
    session, _ = start()
    for event in (Event.PIN_OK, Event.LAUNCH_OK, Event.PINNED_PROFILE_ACTIVATED, Event.TICK):
        new, actions = step(session, event, T0)
        assert actions == ()
        assert new == session


def test_session_is_immutable() -> None:
    session, _ = start()
    with pytest.raises(Exception):
        session.pinned = True  # type: ignore[misc]


def test_max_pin_is_bounded() -> None:
    assert 0 < PIN_MAX_SECONDS <= 3600
