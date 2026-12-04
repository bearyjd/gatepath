"""Rising-edge gate for the NM-driven portal trigger.

NM keeps reporting PORTAL after the user signs in or dismisses until its own
re-probe, while Gatepath's probe already says 204. Without a gate every
StateChanged signal / poll tick would reopen a window on the check URL.
"""

from __future__ import annotations

from typing import Optional

from gatepath.portal_monitor import (
    CaptiveInterfaceLookup,
    NMRetriggerGate,
    with_nm_portal_fallback,
)

CHECK_URL = "http://check.example/"


class _SeqLookup(CaptiveInterfaceLookup):
    """Returns the queued interfaces in order, then the last one forever."""

    def __init__(self, *seq: Optional[str]) -> None:
        self._seq = list(seq)

    def get_captive_interface(self) -> Optional[str]:
        return self._seq.pop(0) if len(self._seq) > 1 else self._seq[0]


def test_gate_fires_once_while_interface_stays_portal() -> None:
    gate = NMRetriggerGate()

    assert gate.observe("wlan0") is True
    assert gate.observe("wlan0") is False
    assert gate.observe("wlan0") is False


def test_gate_rearms_after_nm_leaves_portal() -> None:
    gate = NMRetriggerGate()

    assert gate.observe("wlan0") is True
    assert gate.observe(None) is False
    assert gate.observe("wlan0") is True


def test_gate_different_interface_triggers() -> None:
    gate = NMRetriggerGate()

    assert gate.observe("wlan0") is True
    assert gate.observe("wlan1") is True


def test_second_signal_while_still_portal_does_not_retrigger() -> None:
    fn = with_nm_portal_fallback(lambda: None, _SeqLookup("wlan0"), CHECK_URL)

    assert fn() == CHECK_URL
    assert fn() is None  # session closed, NM still says PORTAL, probe says 204
    assert fn() is None  # polling tick


def test_leaving_portal_then_reentering_retriggers() -> None:
    fn = with_nm_portal_fallback(
        lambda: None, _SeqLookup("wlan0", "wlan0", None, "wlan0"), CHECK_URL
    )

    assert fn() == CHECK_URL
    assert fn() is None
    assert fn() is None  # NM left PORTAL
    assert fn() == CHECK_URL


def test_probe_found_portal_also_latches_the_nm_fallback() -> None:
    urls = iter(["http://portal.example/login", None])
    fn = with_nm_portal_fallback(lambda: next(urls), _SeqLookup("wlan0"), CHECK_URL)

    assert fn() == "http://portal.example/login"
    assert fn() is None  # stale NM PORTAL after the probe-driven session


def test_lookup_failure_does_not_clear_the_latch() -> None:
    class _Flaky(CaptiveInterfaceLookup):
        def __init__(self) -> None:
            self.n = 0

        def get_captive_interface(self) -> Optional[str]:
            self.n += 1
            if self.n == 2:
                raise RuntimeError("NM hiccup")
            return "wlan0"

    fn = with_nm_portal_fallback(lambda: None, _Flaky(), CHECK_URL)

    assert fn() == CHECK_URL
    assert fn() is None  # lookup raised
    assert fn() is None  # still the same PORTAL episode
