"""Gate for the NM-driven portal trigger.

NM keeps reporting PORTAL after the user signs in or dismisses until its own
re-probe, while Gatepath's probe already says 204. The helper's own PHY move
also takes the Wi-Fi device away from the host, so a lookup made mid-session
sees "no device", which must never be read as "NM left PORTAL". Without these
rules a window could reopen, and the radio be moved again, without limit.
"""

from __future__ import annotations

from typing import Optional

from gatepath.portal_monitor import (
    CaptiveInterfaceLookup,
    CaptiveReading,
    CaptiveState,
    NMRetriggerGate,
    NMTriggered,
    with_nm_portal_fallback,
)

CHECK_URL = "http://check.example/"


def _url(value):  # type: ignore[no-untyped-def]
    return value.url if isinstance(value, NMTriggered) else value

CAPTIVE = CaptiveReading(CaptiveState.CAPTIVE, "wlan0", frozenset())
CLEAR = CaptiveReading(CaptiveState.NOT_CAPTIVE, None, frozenset({"wlan0"}))
UNKNOWN = CaptiveReading(CaptiveState.UNKNOWN)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _SeqLookup(CaptiveInterfaceLookup):
    """Returns the queued readings in order, then the last one forever."""

    def __init__(self, *seq: CaptiveReading) -> None:
        self._seq = list(seq)
        self.calls = 0

    def read_captive_state(self) -> CaptiveReading:
        self.calls += 1
        return self._seq.pop(0) if len(self._seq) > 1 else self._seq[0]


def _gate(**kwargs) -> NMRetriggerGate:  # type: ignore[no-untyped-def]
    """Gate with the re-arm spacing off: legacy tests tick the clock rarely."""
    kwargs.setdefault("rearm_gap", 0.0)
    return NMRetriggerGate(**kwargs)


def _consumed_gate(clock: Optional[_Clock] = None) -> NMRetriggerGate:
    clock = clock or _Clock()
    gate = _gate(clock=clock)
    assert gate.observe(CAPTIVE) == "wlan0"
    gate.consume()
    clock.now += 600  # well past the cooldown: isolate the latch rules
    return gate


def test_gate_fires_until_consumed_then_not() -> None:
    clock = _Clock()
    gate = _gate(clock=clock)

    assert gate.observe(CAPTIVE) == "wlan0"
    assert gate.observe(CAPTIVE) is None  # in flight: no second trigger
    gate.release()  # the launcher skipped it
    clock.now += 31  # past the skip cooldown
    assert gate.observe(CAPTIVE) == "wlan0"  # unspent
    gate.consume()
    assert gate.observe(CAPTIVE) is None


def test_two_consecutive_clear_readings_rearm() -> None:
    gate = _consumed_gate()

    assert gate.observe(CLEAR) is None
    assert gate.observe(CLEAR) is None
    assert gate.observe(CAPTIVE) == "wlan0"


def test_single_clear_reading_does_not_rearm() -> None:
    gate = _consumed_gate()

    assert gate.observe(CLEAR) is None
    assert gate.observe(CAPTIVE) is None


def test_unknown_never_rearms_and_breaks_the_streak() -> None:
    gate = _consumed_gate()

    assert gate.observe(CLEAR) is None
    assert gate.observe(UNKNOWN) is None
    assert gate.observe(CLEAR) is None  # streak restarted: only 1 now
    assert gate.observe(CAPTIVE) is None
    assert gate.observe(UNKNOWN) is None
    assert gate.observe(UNKNOWN) is None
    assert gate.observe(CAPTIVE) is None


def test_unknown_never_triggers_a_fresh_gate() -> None:
    assert _gate(clock=_Clock()).observe(UNKNOWN) is None


def test_latch_is_per_interface() -> None:
    clock = _Clock()
    gate = _consumed_gate(clock)

    other = CaptiveReading(CaptiveState.CAPTIVE, "wlan1", frozenset({"wlan0"}))
    assert gate.observe(other) == "wlan1"  # wlan0's latch does not hide wlan1
    gate.consume()
    clock.now += 600
    # wlan0 clear twice re-arms wlan0 only.
    clear0 = CaptiveReading(CaptiveState.CAPTIVE, "wlan1", frozenset({"wlan0"}))
    gate.observe(clear0)
    gate.observe(clear0)
    assert gate.observe(CAPTIVE) == "wlan0"


def test_cooldown_after_session_blocks_trigger_until_it_elapses() -> None:
    clock = _Clock()
    gate = _gate(clock=clock, cooldown=60.0)

    gate.note_session_active()
    clock.now += 59
    assert gate.observe(CAPTIVE) is None
    clock.now += 2
    assert gate.observe(CAPTIVE) == "wlan0"


def test_suppress_latches_without_a_pending_trigger() -> None:
    gate = _gate(clock=_Clock())

    gate.suppress("wlan0")

    assert gate.observe(CAPTIVE) is None


def test_second_signal_while_still_portal_does_not_retrigger() -> None:
    gate = _gate(clock=_Clock())
    fn = with_nm_portal_fallback(
        lambda: None, _SeqLookup(CAPTIVE), CHECK_URL, gate, vpn_active=lambda: True,
        helper_reachable=lambda: True,
    )

    assert _url(fn()) == CHECK_URL
    gate.consume()  # the launcher opened a window
    assert fn() is None
    assert fn() is None


def test_launcher_refusal_leaves_the_episode_unspent() -> None:
    clock = _Clock()
    gate = _gate(clock=clock)
    fn = with_nm_portal_fallback(
        lambda: None, _SeqLookup(CAPTIVE), CHECK_URL, gate, vpn_active=lambda: True,
        helper_reachable=lambda: True,
    )

    assert _url(fn()) == CHECK_URL
    assert fn() is None  # in flight: the open has not resolved yet
    gate.release()  # the launcher declined to open: the episode is unspent
    clock.now += 31
    assert _url(fn()) == CHECK_URL


def test_production_style_lookup_unknown_mid_session_does_not_reopen() -> None:
    """After the helper moves wlan0 the host lookup finds no Wi-Fi device
    (UNKNOWN). With NM still saying PORTAL after teardown nothing reopens."""
    clock = _Clock()
    gate = _gate(clock=clock)
    active = {"v": False}
    lookup = _SeqLookup(CAPTIVE, UNKNOWN, UNKNOWN, CAPTIVE)
    fn = with_nm_portal_fallback(
        lambda: None,
        lookup,
        CHECK_URL,
        gate,
        is_session_active=lambda: active["v"],
        vpn_active=lambda: True,
        helper_reachable=lambda: True,
    )

    assert _url(fn()) == CHECK_URL
    gate.consume()
    active["v"] = True
    assert fn() is None
    assert lookup.calls == 1  # session check runs before the lookup
    active["v"] = False
    clock.now += 600
    assert fn() is None  # UNKNOWN
    assert fn() is None  # UNKNOWN
    assert fn() is None  # CAPTIVE again, still the same latched episode


def test_probe_found_portal_also_latches_the_nm_fallback() -> None:
    urls = iter(["http://portal.example/login", None])
    fn = with_nm_portal_fallback(
        lambda: next(urls),
        _SeqLookup(CAPTIVE),
        CHECK_URL,
        _gate(clock=_Clock()),
        vpn_active=lambda: True,
        helper_reachable=lambda: True,
    )

    assert fn() == "http://portal.example/login"
    assert fn() is None  # stale NM PORTAL after the probe-driven session


def test_lookup_exception_is_treated_as_unknown() -> None:
    class _Boom(CaptiveInterfaceLookup):
        def read_captive_state(self) -> CaptiveReading:
            raise RuntimeError("NM hiccup")

    fn = with_nm_portal_fallback(
        lambda: None, _Boom(), CHECK_URL, vpn_active=lambda: True,
        helper_reachable=lambda: True,
    )

    assert fn() is None


# ── declined / refused NM-triggered opens ──────────────────────────────


def _declined_once(clock: _Clock) -> NMRetriggerGate:
    gate = _gate(clock=clock)
    assert gate.observe(CAPTIVE) == "wlan0"
    gate.decline()
    return gate


def test_decline_cooldown_is_honoured_then_episode_is_unspent() -> None:
    clock = _Clock()
    gate = _declined_once(clock)

    clock.now += 299
    assert gate.observe(CAPTIVE) is None
    clock.now += 2
    assert gate.observe(CAPTIVE) == "wlan0"  # unspent only after the cooldown


def test_three_consecutive_declines_stop_triggering_and_log_once(caplog) -> None:
    import logging

    clock = _Clock()
    gate = _gate(clock=clock)
    with caplog.at_level(logging.WARNING, logger="gatepath.portal_monitor"):
        for _ in range(3):
            assert gate.observe(CAPTIVE) == "wlan0"
            gate.decline()
            clock.now += 301
        for _ in range(3):
            assert gate.observe(CAPTIVE) is None
            clock.now += 301

    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_each_decline_is_logged_with_the_budget_count_only(caplog) -> None:
    """The e2e harness reads this line as the decline-accounting evidence; it
    carries counts only, never the interface, URL or connection token."""
    import logging

    clock = _Clock()
    with caplog.at_level(logging.INFO, logger="gatepath.portal_monitor"):
        _declined_once(clock)

    declined = [r.getMessage() for r in caplog.records if "offer declined" in r.getMessage()]
    assert declined == ["NM portal offer declined: 1 of 4 attempts used this hour"]


def test_consume_and_release_do_not_log_a_decline(caplog) -> None:
    import logging

    gate = _gate(clock=_Clock())
    with caplog.at_level(logging.INFO, logger="gatepath.portal_monitor"):
        gate.observe(CAPTIVE)
        gate.release()
        gate.consume()

    assert not [r for r in caplog.records if "offer declined" in r.getMessage()]


def test_rearm_does_not_reset_the_strike_count_within_the_hour() -> None:
    """The network must not be able to reset the 3-strike stop by faking FULL."""
    clock = _Clock()
    gate = _gate(clock=clock)
    for _ in range(3):
        gate.observe(CAPTIVE)
        gate.decline()
        clock.now += 301
    assert gate.observe(CAPTIVE) is None

    gate.observe(CLEAR)
    gate.observe(CLEAR)  # NM "left PORTAL" twice: re-armed, strikes stay
    assert gate.observe(CAPTIVE) is None
    clock.now += 3600  # only the rolling hour ages the strikes out
    assert gate.observe(CAPTIVE) == "wlan0"


def test_successful_open_resets_the_decline_counter() -> None:
    clock = _Clock()
    gate = _gate(clock=clock)
    for _ in range(2):
        gate.observe(CAPTIVE)
        gate.decline()
        clock.now += 301
    assert gate.observe(CAPTIVE) == "wlan0"
    gate.consume()  # a window opened
    clock.now += 600
    gate.observe(CLEAR)
    gate.observe(CLEAR)
    clock.now += 3600  # keep the hourly budget out of this test
    for _ in range(2):  # two more declines would be strikes 3 and 4 if not reset
        assert gate.observe(CAPTIVE) == "wlan0"
        gate.decline()
        clock.now += 301
    assert gate.observe(CAPTIVE) == "wlan0"


# ── round 3: in-flight, budget, consume cooldown, release ──────────────


def test_in_flight_interface_has_a_safety_expiry() -> None:
    clock = _Clock()
    gate = _gate(clock=clock)

    assert gate.observe(CAPTIVE) == "wlan0"
    clock.now += 100
    assert gate.observe(CAPTIVE) is None
    clock.now += 250  # the open never reported back: do not wedge forever
    assert gate.observe(CAPTIVE) == "wlan0"


def test_release_is_not_a_strike() -> None:
    clock = _Clock()
    gate = _gate(clock=clock)

    for _ in range(5):
        assert gate.observe(CAPTIVE) == "wlan0"
        gate.release()
        clock.now += 31


def _cycle(gate: NMRetriggerGate, clock: _Clock, *, decline: bool = False) -> None:
    assert gate.observe(CAPTIVE) == "wlan0"
    gate.decline() if decline else gate.consume()
    clock.now += 301
    gate.observe(CLEAR)
    gate.observe(CLEAR)  # NM left PORTAL: re-armed


def test_hourly_budget_caps_successful_opens_and_warns_once(caplog) -> None:
    import logging

    clock = _Clock()
    gate = _gate(clock=clock)
    for _ in range(4):
        _cycle(gate, clock)

    with caplog.at_level(logging.WARNING, logger="gatepath.portal_monitor"):
        for _ in range(5):
            assert gate.observe(CAPTIVE) is None
            clock.now += 10

    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1
    clock.now += 3600  # the oldest attempts leave the rolling hour
    assert gate.observe(CAPTIVE) == "wlan0"


def test_declines_spend_the_same_hourly_budget() -> None:
    clock = _Clock()
    gate = _gate(clock=clock)
    _cycle(gate, clock, decline=True)
    _cycle(gate, clock)
    _cycle(gate, clock, decline=True)
    _cycle(gate, clock)

    assert gate.observe(CAPTIVE) is None


def test_consume_starts_the_post_teardown_cooldown() -> None:
    clock = _Clock()
    gate = _gate(clock=clock)
    assert gate.observe(CAPTIVE) == "wlan0"
    gate.consume()
    clock.now += 30
    gate.observe(CLEAR)
    gate.observe(CLEAR)  # re-armed, but still inside the 60 s cooldown

    clock.now += 29
    assert gate.observe(CAPTIVE) is None
    clock.now += 2
    assert gate.observe(CAPTIVE) == "wlan0"


def test_reconnect_burst_of_unknown_and_none_does_not_rearm() -> None:
    """After teardown NM reports UNKNOWN/NONE/LIMITED while re-activating the
    device; only FULL counts, twice in a row."""
    from gatepath.portal_monitor import CaptiveState as S  # noqa: PLC0415

    clock = _Clock()
    gate = _consumed_gate(clock)
    for reading in (CLEAR, UNKNOWN, UNKNOWN, CLEAR, UNKNOWN, CAPTIVE):
        assert gate.observe(reading) is None
    assert S.UNKNOWN is UNKNOWN.state


def test_lookup_wrong_shape_and_exception_warn_once_each(caplog) -> None:
    import logging

    class _Wrong(CaptiveInterfaceLookup):
        def read_captive_state(self):  # type: ignore[override]
            return None

    class _Boom(CaptiveInterfaceLookup):
        def read_captive_state(self) -> CaptiveReading:
            raise RuntimeError("same failure")

    with caplog.at_level(logging.WARNING, logger="gatepath.portal_monitor"):
        for lookup in (_Wrong(), _Boom()):
            fn = with_nm_portal_fallback(
                lambda: None, lookup, CHECK_URL, vpn_active=lambda: True,
                helper_reachable=lambda: True,
            )
            for _ in range(3):
                assert fn() is None

    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


def test_vpn_is_checked_before_any_nm_lookup() -> None:
    lookup = _SeqLookup(CAPTIVE)
    fn = with_nm_portal_fallback(
        lambda: None, lookup, CHECK_URL, vpn_active=lambda: False,
        helper_reachable=lambda: True,
    )

    assert fn() is None
    assert lookup.calls == 0


# ── round 4: connection-aware latch, offer ids, VPN-down release ────────


def _links(token: str, state: int = 100, iface: str = "wlan0"):
    return frozenset({(iface, token, state)})


def _captive(links=frozenset()):  # type: ignore[no-untyped-def]
    return CaptiveReading(CaptiveState.CAPTIVE, "wlan0", frozenset(), links)


def _spent_on(clock: _Clock, token: str) -> NMRetriggerGate:
    gate = _gate(clock=clock)
    assert gate.observe(_captive(_links(token))) == "wlan0"
    gate.consume()
    clock.now += 100
    return gate


def test_latch_is_released_when_the_active_connection_changes() -> None:
    clock = _Clock()
    gate = _spent_on(clock, "conn-A")

    assert gate.observe(_captive(_links("conn-A"))) is None
    assert gate.observe(_captive(_links("conn-B"))) == "wlan0"


def test_latch_is_released_by_disconnect_then_activate() -> None:
    clock = _Clock()
    gate = _spent_on(clock, "conn-A")

    assert gate.observe(_captive(_links("conn-A", state=30))) is None
    assert gate.observe(_captive(_links("conn-A", state=100))) == "wlan0"


def test_unknown_reading_still_carries_the_connection_change() -> None:
    clock = _Clock()
    gate = _spent_on(clock, "conn-A")

    unknown = CaptiveReading(CaptiveState.UNKNOWN, None, frozenset(), _links("conn-B", 40))
    assert gate.observe(unknown) is None
    assert gate.observe(_captive(_links("conn-B"))) == "wlan0"


def test_latch_expires_after_the_safety_window_but_budget_still_caps() -> None:
    clock = _Clock()
    gate = _spent_on(clock, "conn-A")
    clock.now += 1690
    assert gate.observe(_captive(_links("conn-A"))) is None
    clock.now += 20  # 30 min after the latch
    assert gate.observe(_captive(_links("conn-A"))) == "wlan0"

    gate2 = _gate(clock=clock, budget_max=1)
    assert gate2.observe(_captive(_links("conn-A"))) == "wlan0"
    gate2.consume()
    clock.now += 1900
    assert gate2.observe(_captive(_links("conn-A"))) is None  # budget, not latch


def test_vpn_going_away_releases_the_latch() -> None:
    clock = _Clock()
    gate = _spent_on(clock, "conn-A")

    assert gate.observe(_captive()) is None
    gate.vpn_down()
    assert gate.observe(_captive()) == "wlan0"


def test_fallback_releases_the_latch_when_the_vpn_goes_away() -> None:
    clock = _Clock()
    gate = _gate(clock=clock)
    vpn = {"up": True}
    fn = with_nm_portal_fallback(
        lambda: None,
        _SeqLookup(CAPTIVE),
        CHECK_URL,
        gate,
        vpn_active=lambda: vpn["up"],
        helper_reachable=lambda: True,
    )

    assert _url(fn()) == CHECK_URL
    gate.consume()
    clock.now += 100
    assert fn() is None
    vpn["up"] = False
    assert fn() is None  # VPN gone: no offer, latch released
    vpn["up"] = True
    assert _url(fn()) == CHECK_URL  # network B on the same wlan0


def test_late_release_and_decline_are_bound_to_their_own_offer() -> None:
    clock = _Clock()
    gate = _gate(clock=clock)
    first = gate.observe_offer(CAPTIVE)
    clock.now += 301  # the first offer's in-flight mark expired
    second = gate.observe_offer(CAPTIVE)
    assert first is not None and second is not None
    assert first[1] != second[1]

    gate.release(first[1])  # late report from the first offer
    assert gate.observe(CAPTIVE) is None  # the second is still in flight
    gate.decline(first[1])
    assert gate.observe(CAPTIVE) is None
    gate.release(second[1])
    clock.now += 301
    assert gate.observe(CAPTIVE) == "wlan0"


def test_late_consume_still_spends_the_budget_and_the_interface() -> None:
    clock = _Clock()
    gate = _gate(clock=clock, budget_max=1)
    first = gate.observe_offer(CAPTIVE)
    clock.now += 301
    gate.release(first[1])
    gate.consume(first[1])  # the window really opened, late
    clock.now += 3000

    assert gate.observe(CAPTIVE) is None


# ── round 5 ─────────────────────────────────────────────────────────────


def test_session_end_starts_the_post_teardown_cooldown() -> None:
    """Event-driven mode never polls during a session, so the window must
    record the moment a session ENDS: open t=0, DISCONNECTED t=600,
    ACTIVATED + PORTAL t=605 must not offer immediately."""
    clock = _Clock()
    gate = _gate(clock=clock)
    assert gate.observe(_captive(_links("conn-A"))) == "wlan0"
    gate.consume()
    clock.now += 600
    gate.note_session_ended()  # teardown finished
    gate.observe(_captive(_links("conn-A", state=30)))
    clock.now += 5
    assert gate.observe(_captive(_links("conn-A", state=100))) is None
    clock.now += 56  # 61 s after the session ended
    assert gate.observe(_captive(_links("conn-A", state=100))) == "wlan0"


def test_strikes_are_per_connection_not_per_interface() -> None:
    clock = _Clock()
    gate = _gate(clock=clock, budget_max=4)
    for _ in range(3):
        assert gate.observe(_captive(_links("conn-A"))) == "wlan0"
        gate.decline()
        clock.now += 301
    assert gate.observe(_captive(_links("conn-A"))) is None  # A is struck out
    assert gate.observe(_captive(_links("conn-B"))) == "wlan0"  # B's first offer
    gate.decline()
    clock.now += 301
    assert gate.observe(_captive(_links("conn-B"))) is None  # the budget (4) caps


def _spent_default_gate(clock: _Clock) -> NMRetriggerGate:
    gate = NMRetriggerGate(clock=clock, cooldown=0.0)
    assert gate.observe(CAPTIVE) == "wlan0"
    gate.consume()
    clock.now += 10
    return gate


def test_a_statechanged_burst_of_full_readings_does_not_rearm() -> None:
    clock = _Clock()
    gate = _spent_default_gate(clock)

    gate.observe(CLEAR)
    clock.now += 1
    gate.observe(CLEAR)  # the same burst: too close to count
    assert gate.observe(CAPTIVE) is None


def test_two_full_readings_five_seconds_apart_rearm() -> None:
    clock = _Clock()
    gate = _spent_default_gate(clock)

    gate.observe(CLEAR)
    clock.now += 1
    gate.observe(CLEAR)  # ignored (within the burst)
    clock.now += 5
    gate.observe(CLEAR)  # the second counted reading

    assert gate.observe(CAPTIVE) == "wlan0"


def test_a_skip_starts_a_short_cooldown_so_the_offer_is_not_repeated_instantly() -> None:
    clock = _Clock()
    gate = _gate(clock=clock)
    assert gate.observe(CAPTIVE) == "wlan0"
    gate.release()

    assert gate.observe(CAPTIVE) is None
    clock.now += 29
    assert gate.observe(CAPTIVE) is None
    clock.now += 2  # 31 s after the skip
    assert gate.observe(CAPTIVE) == "wlan0"


def test_a_skip_spends_no_budget() -> None:
    clock = _Clock()
    gate = _gate(clock=clock, budget_max=1)
    for _ in range(3):
        assert gate.observe(CAPTIVE) == "wlan0"
        gate.release()
        clock.now += 31


def test_strikes_under_an_unreadable_token_cannot_be_evaded_by_flipping() -> None:
    clock = _Clock()
    gate = _gate(clock=clock, budget_max=10)
    for _ in range(3):
        assert gate.observe(_captive(_links("conn-A"))) == "wlan0"
        gate.decline()
        clock.now += 301
    assert gate.observe(_captive()) is None  # token unreadable: still struck out

    gate2 = _gate(clock=clock, budget_max=10)
    for _ in range(3):
        assert gate2.observe(_captive()) == "wlan0"  # unreadable from the start
        gate2.decline()
        clock.now += 301
    assert gate2.observe(_captive(_links("conn-B"))) is None  # readable later: same
