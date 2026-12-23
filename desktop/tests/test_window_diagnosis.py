"""Tests for the diagnostics wiring in window.py.

GTK 4 + libadwaita are not importable in the unit sandbox (no ``Gtk`` 4.0
namespace), so the real ``GatepathWindow`` and its banner/panel widgets can
only be exercised where PyGObject is fully present. The decision logic the
window depends on is therefore factored into two pure, gi-free helpers —
``resolve_interface_name`` and ``vpn_labels_from_result`` — which are unit
tested here without a live display. A thin ``importorskip`` guard covers the
live-window path so it runs on a GTK-capable host without failing elsewhere.
"""

from __future__ import annotations

from typing import Optional

from gatepath.diag.engine import DiagnosisResult, ProbeCheck
from gatepath.diag.report import (
    NO_ACTION,
    DnsHijack,
    Healthy,
    Inconclusive,
    RecommendedAction,
    VpnBlocking,
)
from gatepath.portal_monitor import (
    CaptiveInterfaceLookup,
    CaptiveReading,
    CaptiveState,
)
from gatepath.window import (
    _begin_diagnostics_run,
    resolve_interface_name,
    vpn_labels_from_result,
)


class _StubLookup(CaptiveInterfaceLookup):
    def __init__(self, interface: Optional[str]) -> None:
        self._interface = interface

    def get_captive_interface(self) -> Optional[str]:
        return self._interface

    def read_captive_state(self) -> CaptiveReading:
        if self._interface is None:
            return CaptiveReading(CaptiveState.UNKNOWN)
        return CaptiveReading(CaptiveState.CAPTIVE, self._interface)


# ── resolve_interface_name ─────────────────────────────────────────────


def test_resolve_prefers_lookup_name_when_present() -> None:
    assert resolve_interface_name(_StubLookup("wlan0")) == "wlan0"


def test_resolve_falls_back_when_lookup_is_none() -> None:
    assert resolve_interface_name(None) == "(default route)"


def test_resolve_falls_back_when_lookup_returns_none() -> None:
    assert resolve_interface_name(_StubLookup(None)) == "(default route)"


def test_resolve_falls_back_on_empty_interface_name() -> None:
    # An empty string is not a usable label — fall back rather than surface "".
    assert resolve_interface_name(_StubLookup("")) == "(default route)"


# ── vpn_labels_from_result ─────────────────────────────────────────────


def _result(top: object, recommended: RecommendedAction = NO_ACTION) -> DiagnosisResult:
    return DiagnosisResult(
        top=top,  # type: ignore[arg-type]
        checks=(ProbeCheck(probe_name="probe", report=top),),  # type: ignore[arg-type]
        recommended=recommended,
    )


def test_vpn_labels_extracted_from_vpn_top() -> None:
    top = VpnBlocking(interface_name="tun0", is_full_tunnel=True)
    assert vpn_labels_from_result(_result(top)) == ["tun0"]


def test_vpn_labels_empty_for_healthy_top() -> None:
    assert vpn_labels_from_result(_result(Healthy())) == []


def test_vpn_labels_empty_for_non_vpn_finding() -> None:
    top = DnsHijack(host_probed="example.com", system_answer="1.2.3.4", doh_answer="5.6.7.8")
    assert vpn_labels_from_result(_result(top)) == []


def test_vpn_labels_empty_for_inconclusive_top() -> None:
    top = Inconclusive(probe_errors=("boom",))
    assert vpn_labels_from_result(_result(top)) == []


# ── _begin_diagnostics_run (click control flow, gi-free) ───────────────


class _FakeButton:
    """Minimal stand-in for the run Gtk.Button."""

    def __init__(self) -> None:
        self.sensitive = True

    def set_sensitive(self, value: bool) -> None:
        self.sensitive = value


def test_begin_run_disables_button_before_dispatch() -> None:
    """The button is disabled synchronously so a second click can't launch a
    concurrent run — the double-fire guard, tested without a live display.
    """
    button = _FakeButton()
    calls: list = []

    def fake_runner(interface_name, on_result, *, interface_resolver):
        # The button must already be disabled by the time the runner is called.
        assert button.sensitive is False
        calls.append((interface_name, on_result, interface_resolver))

    _begin_diagnostics_run(button, None, lambda _r: None, runner=fake_runner)

    assert button.sensitive is False
    assert len(calls) == 1
    interface_name, _on_result, resolver = calls[0]
    # Interface is resolved lazily (None passed directly) via a resolver...
    assert interface_name is None
    # ...and that resolver, when the worker calls it, uses resolve_interface_name.
    assert resolver() == "(default route)"


def test_begin_run_resolver_uses_the_lookup() -> None:
    button = _FakeButton()
    captured: list = []

    def fake_runner(interface_name, on_result, *, interface_resolver):
        captured.append(interface_resolver)

    _begin_diagnostics_run(button, _StubLookup("wlan3"), lambda _r: None, runner=fake_runner)

    assert captured[0]() == "wlan3"


# ── live-window path (GTK-capable hosts only) ──────────────────────────


def test_on_diagnosis_result_drives_banner_and_panel() -> None:
    """On a GTK-capable host, a VPN top reveals the banner and renders the
    panel; a non-VPN top hides the banner. Skipped where GTK 4 is absent.
    """
    import pytest  # noqa: PLC0415

    gi = pytest.importorskip("gi")
    try:
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw  # type: ignore[import-untyped]  # noqa: PLC0415
    except (ValueError, ImportError):
        pytest.skip("GTK 4 / libadwaita namespace unavailable")

    from gatepath.window import GatepathWindow  # noqa: PLC0415

    Adw.init()
    app = Adw.Application(application_id="com.ventouxlabs.GatepathTest")
    window = GatepathWindow(application=app)

    # A VPN top reveals the banner and (lazily) renders the panel in place.
    vpn = VpnBlocking(interface_name="tun0", is_full_tunnel=True)
    window._on_diagnosis_result(_result(vpn))
    assert window._vpn_banner.get_revealed() is True
    assert window._diagnosis_panel is not None
    assert window._run_button.get_sensitive() is True

    # A second, non-VPN run re-renders in place and hides the banner again.
    first_panel = window._diagnosis_panel
    window._on_diagnosis_result(_result(Healthy()))
    assert window._vpn_banner.get_revealed() is False
    assert window._diagnosis_panel is first_panel

    # Once the window is marked closed, a late in-flight continuation no-ops
    # instead of touching (possibly disposed) widgets: a VPN result now must
    # NOT reveal the banner.
    window._on_close_request(window)
    assert window._alive is False
    window._on_diagnosis_result(_result(vpn))
    assert window._vpn_banner.get_revealed() is False


def test_fallback_text_holds_whether_or_not_the_helper_is_installed() -> None:
    from gatepath.window import vpn_fallback_text  # noqa: PLC0415

    text = vpn_fallback_text(["wg0", "tun0"])
    assert "wg0 and 1 more" in text
    assert "install" not in text
    assert "this" not in text.lower().split()
    assert text.index("host helper") < text.index("pause")
    assert "unknown interface" in vpn_fallback_text([])


def test_monitoring_text_does_not_suggest_pausing_the_vpn() -> None:
    from gatepath.window import MONITORING_TEXT  # noqa: PLC0415

    assert "paus" not in MONITORING_TEXT.lower()
    assert "host helper" in MONITORING_TEXT
