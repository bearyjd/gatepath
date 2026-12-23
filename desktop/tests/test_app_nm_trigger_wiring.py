"""The NM trigger is enabled only when the netns helper (and so a lookup) exists."""

from __future__ import annotations

from gatepath.app import _monitor_starter
from gatepath.helper_reachability import HelperReachability


def test_starter_without_lookup_passes_no_lookup(monkeypatch) -> None:
    seen: dict = {}
    monkeypatch.setattr(
        "gatepath.portal_monitor.start_nm_monitor",
        lambda cb, **kw: seen.update(kw) or "monitor",
    )

    assert _monitor_starter(None)(print, probe_url="u") == "monitor"
    assert seen["captive_lookup"] is None
    assert seen["helper_reachable"] is None


def test_starter_with_lookup_forwards_it(monkeypatch) -> None:
    seen: dict = {}
    monkeypatch.setattr(
        "gatepath.portal_monitor.start_nm_monitor",
        lambda cb, **kw: seen.update(kw) or "monitor",
    )
    lookup = object()

    _monitor_starter(lookup)(print, probe_url="u")  # type: ignore[arg-type]

    assert seen["captive_lookup"] is lookup
    assert isinstance(seen["helper_reachable"], HelperReachability)
