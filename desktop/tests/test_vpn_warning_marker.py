"""``vpn_warning_shown`` is true only once a banner was actually shown."""

from __future__ import annotations

from gatepath.portal_launcher import build_detected_session
from gatepath.portal_session import PortalSession, with_vpn_warning_shown


def _session() -> PortalSession:
    session = build_detected_session(
        "http://portal.example/", vpn_labels=["wg0 (unknown)"]
    )
    assert session is not None
    return session


def test_marker_returns_new_session_with_flag_set() -> None:
    original = _session()

    marked = with_vpn_warning_shown(original)

    assert marked.vpn_warning_shown is True
    assert marked.vpn_interfaces_detected == ["wg0 (unknown)"]
    assert marked.phase is original.phase


def test_marker_does_not_mutate_its_input() -> None:
    original = _session()

    with_vpn_warning_shown(original)

    assert original.vpn_warning_shown is False
