"""No NM offer without a reachable helper; the decision is taken per offer.

Headless and bus-free: the real wrapper and gate with a switchable predicate,
and ``HelperReachability`` over a failing connection. The bus daemon's real
answers are covered by ``test_helper_reachability_bus.py``.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Optional

import pytest

from gatepath.__main__ import _build_parser
from gatepath.helper_reachability import HelperReachability
from gatepath.nm_retrigger_gate import (
    NM_DEVICE_STATE_ACTIVATED,
    CaptiveReading,
    CaptiveState,
    NMRetriggerGate,
)
from gatepath.portal_monitor import (
    NMTriggered,
    start_nm_monitor,
    with_nm_portal_fallback,
)

CHECK_URL = "http://check.example/"
PORTAL_URL = "http://portal.example/login"
TROUBLESHOOTING = Path(__file__).resolve().parents[2] / "docs" / "TROUBLESHOOTING.md"


class _Lookup:
    def __init__(self, state: CaptiveState = CaptiveState.CAPTIVE) -> None:
        self.state = state
        self.token = "network-a"

    def get_captive_interface(self) -> Optional[str]:
        return "wlan0" if self.state is CaptiveState.CAPTIVE else None

    def read_captive_state(self) -> CaptiveReading:
        links = frozenset({("wlan0", self.token, NM_DEVICE_STATE_ACTIVATED)})
        return CaptiveReading(self.state, self.get_captive_interface(), links=links)


class _Rig:
    """The wrapped probe with a helper that can appear and go away."""

    def __init__(self, *, reachable: bool, probe_url: Optional[str] = None) -> None:
        self.now = 1000.0
        self.reachable = reachable
        self.checks = 0
        self.lookup = _Lookup()
        self.gate = NMRetriggerGate(clock=lambda: self.now)
        self.check = with_nm_portal_fallback(
            lambda: probe_url, self.lookup, CHECK_URL, self.gate,  # type: ignore[arg-type]
            vpn_active=lambda: True, helper_reachable=self._reachable,
        )

    def _reachable(self) -> bool:
        self.checks += 1
        return self.reachable


def test_unreachable_helper_means_no_offer() -> None:
    assert _Rig(reachable=False).check() is None


def test_reachable_helper_offers() -> None:
    assert isinstance(_Rig(reachable=True).check(), NMTriggered)


def test_helper_appearing_after_startup_is_offered_on_the_next_check() -> None:
    """The refused checks cost nothing: no budget, strike, latch or cooldown."""
    rig = _Rig(reachable=False)
    for _ in range(20):
        assert rig.check() is None

    rig.reachable = True

    assert isinstance(rig.check(), NMTriggered)


def test_helper_going_away_after_startup_stops_further_offers() -> None:
    rig = _Rig(reachable=True)
    offer = rig.check()
    assert isinstance(offer, NMTriggered)
    rig.gate.release(offer.offer_id)
    rig.now += 60  # past the skip cooldown: only the helper can stop it now

    rig.reachable = False
    assert rig.check() is None

    rig.reachable = True
    assert isinstance(rig.check(), NMTriggered)


def test_a_reconnect_seen_while_unreachable_still_releases_the_interface() -> None:
    """Readings are recorded without a helper; only the offer is withheld."""
    rig = _Rig(reachable=True)
    offer = rig.check()
    assert isinstance(offer, NMTriggered)
    rig.gate.consume(offer.offer_id)
    rig.now += 120  # past the cooldown, well before the latch expiry
    assert rig.check() is None  # same network: spent

    rig.reachable = False
    rig.lookup.token = "network-b"
    assert rig.check() is None
    # Back on the first network: only the unreachable check saw the change.
    rig.lookup.token = "network-a"

    rig.reachable = True
    assert isinstance(rig.check(), NMTriggered)


def test_the_wrapper_cannot_be_built_without_a_reachability_check() -> None:
    with pytest.raises(TypeError, match="helper_reachable"):
        with_nm_portal_fallback(  # type: ignore[call-arg]
            lambda: None, _Lookup(), CHECK_URL  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("reachable", [True, False])
def test_a_probe_url_is_reported_unchanged_without_a_helper_check(reachable: bool) -> None:
    rig = _Rig(reachable=reachable, probe_url=PORTAL_URL)

    assert rig.check() == PORTAL_URL
    assert rig.checks == 0


def test_helper_is_not_checked_unless_nm_reports_a_captive_device() -> None:
    rig = _Rig(reachable=True)
    rig.lookup.state = CaptiveState.UNKNOWN

    assert rig.check() is None
    assert rig.checks == 0


class _Signals:
    def subscribe(self, callback, recheck=None):  # type: ignore[no-untyped-def]
        self.callback = callback
        return type("Sub", (), {"unsubscribe": lambda self: None})()


def test_the_check_runs_off_the_signal_thread() -> None:
    """NM signals fire on the GTK main loop, which must never block on it."""
    signals = _Signals()
    seen: list[threading.Thread] = []
    done = threading.Event()

    def reachable() -> bool:
        seen.append(threading.current_thread())
        done.set()
        return False

    monitor = start_nm_monitor(
        lambda url: pytest.fail("unreachable helper led to a plain detection"),
        probe_url="http://127.0.0.1:1/",  # connection refused
        signals_factory=lambda: signals,  # type: ignore[arg-type,return-value]
        captive_lookup=_Lookup(),  # type: ignore[arg-type]
        vpn_active=lambda: True,
        on_nm_triggered=lambda item: pytest.fail("offer without a helper"),
        helper_reachable=reachable,
    )
    try:
        signals.callback()
        assert done.wait(10)
        monitor._worker.join(10)  # type: ignore[union-attr]  # noqa: SLF001
        assert seen and seen[0] is not threading.current_thread()
    finally:
        monitor.stop()


def test_a_failing_connection_is_unreachable_and_logged_once(caplog) -> None:
    def connect():  # type: ignore[no-untyped-def]
        raise RuntimeError("no bus")

    check = HelperReachability(connect)
    with caplog.at_level(logging.INFO, logger="gatepath.helper_reachability"):
        assert [check() for _ in range(3)] == [False] * 3

    assert [r.getMessage() for r in caplog.records] == [
        "netns helper not reachable (no bus); no NM-triggered offers"
    ]


def test_troubleshooting_names_a_log_level_that_shows_the_refusal(caplog) -> None:
    """The log line is the only clue to a missing offer, and the default hides it."""
    def connect():  # type: ignore[no-untyped-def]
        raise RuntimeError("no bus")

    with caplog.at_level(logging.DEBUG, logger="gatepath.helper_reachability"):
        HelperReachability(connect)()
    (record,) = caplog.records
    scenario = TROUBLESHOOTING.read_text(encoding="utf-8").split(
        "- **The portal never opens.**", 1
    )[1].split("\n- **", 1)[0]

    assert "netns helper not reachable" in record.getMessage()
    assert "`netns helper not reachable`" in scenario
    flag = ["--log-level", record.levelname]
    assert _build_parser().parse_args(flag).log_level == record.levelname
    assert f"`gatepath {' '.join(flag)}`" in scenario
