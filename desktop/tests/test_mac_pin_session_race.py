"""End-to-end (fake NM) proof of the in-flight Update2 race.

NM authorises Update2 asynchronously (polkit). The client can time out while
the request is still pending; the follow-up compare-and-revert then reads the
ORIGINAL value, and NM applies the pin only afterwards. The session must stay
"possibly pinned", keep the journal, and revert on a later trigger.
"""

from __future__ import annotations

import copy
from typing import Optional

import pytest

from gatepath.mac_pin_session import Action, Event, PinSession, pin_event, revert_event, start, step
from gatepath.nm_profile_pin import NMProfilePinner
from tests.test_nm_profile_pin import MAC, FakeTransport, Opaque

T0 = 1000.0


class PendingUpdate2(FakeTransport):
    """The first Update2 times out WITHOUT applying; NM applies it after the
    next GetSettings (i.e. just after the revert has looked)."""

    def __init__(self) -> None:
        super().__init__()
        self.pending: Optional[dict] = None
        self.calls = 0

    def update2(self, path: str, settings: dict, flags: int) -> None:
        self.calls += 1
        if self.calls == 1:
            self.pending = copy.deepcopy(settings)
            raise TimeoutError("Timeout was reached")
        super().update2(path, settings, flags)

    def get_settings(self, path: str) -> dict:
        result = super().get_settings(path)
        if self.pending is not None:
            self.settings, self.pending = self.pending, None  # applied late
            self.unsaved = True  # an in-memory Update2, as NM marks it
        return result


class Driver:
    def __init__(self, transport: FakeTransport) -> None:
        self.pinner = NMProfilePinner(transport, sleep=lambda _s: None)
        self.source = self.pinner.read_source("wlan0").source
        self.journal = True
        self.log: list[Action] = []

    def run(self, session: PinSession, actions: tuple, now: float) -> PinSession:
        queue = list(actions)
        while queue:
            action = queue.pop(0)
            self.log.append(action)
            event = self._perform(action)
            if event is not None:
                session, more = step(session, event, now)
                queue.extend(more)
        return session

    def _perform(self, action: Action) -> Optional[Event]:
        if action is Action.SETUP:
            return Event.SETUP_OK
        if action is Action.WRITE_JOURNAL:
            return Event.JOURNAL_OK
        if action is Action.PIN:
            return pin_event(self.pinner.pin(self.source))
        if action is Action.REVERT:
            return revert_event(self.pinner.revert(self.source.settings_path, lambda v: v == MAC, "random"))
        if action is Action.LAUNCH:
            return Event.LAUNCH_OK
        if action is Action.CONFIRM_JOURNAL:
            return None
        if action is Action.CLEAR_JOURNAL:
            self.journal = False
        return None


@pytest.mark.parametrize("trigger", [Event.PINNED_PROFILE_ACTIVATED, Event.TICK, Event.APP_SHUTDOWN])
def test_late_applied_pin_is_reverted_by_a_later_trigger(trigger: Event) -> None:
    t = PendingUpdate2()
    d = Driver(t)
    session, actions = start()
    session = d.run(session, actions, T0)

    # The revert looked too early; NM then applied the pin. Still journaled.
    assert t.settings["802-11-wireless"]["assigned-mac-address"] == Opaque(MAC)
    assert d.journal is True

    now = T0 + 10_000 if trigger is Event.TICK else T0 + 1
    session, actions = step(session, trigger, now)
    session = d.run(session, actions, now)

    assert t.settings["802-11-wireless"]["assigned-mac-address"] == Opaque("random")
    assert d.journal is False


class QueuedOverUserEdit(FakeTransport):
    """The first Update2 times out; the user then edits the profile; NM later
    applies OUR queued Update2 (old snapshot + our MAC) over that edit."""

    def __init__(self) -> None:
        super().__init__()
        self.pending: Optional[dict] = None
        self.calls = 0
        self.reads = 0

    def update2(self, path: str, settings: dict, flags: int) -> None:
        self.calls += 1
        if self.calls == 1:
            self.pending = copy.deepcopy(settings)
            self.settings["802-11-wireless"]["assigned-mac-address"] = Opaque("permanent")  # user edit
            raise TimeoutError("Timeout was reached")
        super().update2(path, settings, flags)

    def get_settings(self, path: str) -> dict:
        result = super().get_settings(path)
        if self.pending is not None:
            self.settings, self.pending = self.pending, None
            self.unsaved = True  # our queued in-memory Update2 lands
        return result


def test_queued_pin_landing_over_a_user_edit_is_still_reverted() -> None:
    t = QueuedOverUserEdit()
    d = Driver(t)
    session, actions = start()
    session = d.run(session, actions, T0)
    assert d.journal is True  # OTHER after an unconfirmed pin is inconclusive
    assert t.settings["802-11-wireless"]["assigned-mac-address"] == Opaque(MAC)

    session, actions = step(session, Event.PINNED_PROFILE_ACTIVATED, T0 + 1)
    d.run(session, actions, T0 + 1)
    assert t.settings["802-11-wireless"]["assigned-mac-address"] != Opaque(MAC)
    assert d.journal is False
