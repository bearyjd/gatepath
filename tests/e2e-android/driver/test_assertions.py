"""Unit tests for the VPN-sink no-leak assertion.

NOTE: this shares a basename with tests/e2e-docker/driver/test_assertions.py,
and neither dir has an __init__.py. Run them in SEPARATE pytest invocations
(see .github/workflows/e2e-driver-tests.yml) — one invocation over both errors
out with "import file mismatch" before running anything.
"""
from __future__ import annotations

import json
from pathlib import Path

import assertions

BEGIN = {"marker": "bound_begin", "t": 2.0}
END = {"marker": "bound_end", "t": 9.0}
# The unbound liveness probe and the bound WebView's <img> both target the
# dedicated sentinel host:port (10.0.2.2:18081).
SENTINEL = {"dst": "10.0.2.2", "port": 18081, "proto": "TCP", "t": 1.0}
SENTINEL_LEAK = {"dst": "10.0.2.2", "port": 18081, "proto": "TCP", "t": 5.0}
# Captive-monitor traffic to the mock's own port (:18080) — expected unbound
# noise inside the bound window that must NOT be flagged as a leak.
CAPTIVE_MONITOR = {"dst": "10.0.2.2", "port": 18080, "proto": "TCP", "t": 5.0}


def test_confined_passes():
    failures: list[str] = []
    assertions.check_vpn_confinement([SENTINEL, BEGIN, END], failures, sentinel_attempted=True)
    assert failures == []


def test_leak_fails_and_names_dst():
    failures: list[str] = []
    assertions.check_vpn_confinement([SENTINEL, BEGIN, SENTINEL_LEAK, END], failures, sentinel_attempted=True)
    assert any("LEAK" in f and "10.0.2.2" in f and "18081" in f for f in failures)


def test_captive_monitor_noise_ignored():
    # A 10.0.2.2:18080 (captive-monitor) packet inside the bound window is not a
    # leak — only the dedicated sentinel port counts toward D2. This is the D2
    # disambiguation the port-based sentinel exists to provide.
    failures: list[str] = []
    assertions.check_vpn_confinement([SENTINEL, BEGIN, CAPTIVE_MONITOR, END], failures, sentinel_attempted=True)
    assert failures == []


def test_confined_but_not_attempted_is_inconclusive():
    # A clean bound window must NOT pass when the WebView never attempted the
    # sentinel — D2's positive control against a vacuous pass.
    failures: list[str] = []
    assertions.check_vpn_confinement([SENTINEL, BEGIN, END], failures, sentinel_attempted=False)
    assert any("inconclusive" in f for f in failures)


def test_missing_liveness_is_vacuous_fail():
    failures: list[str] = []
    assertions.check_vpn_confinement([BEGIN, END], failures, sentinel_attempted=True)
    assert any("liveness" in f for f in failures)


def test_missing_markers_fails():
    failures: list[str] = []
    assertions.check_vpn_confinement([SENTINEL], failures, sentinel_attempted=True)
    assert any("marker" in f for f in failures)


def test_reversed_markers_fail():
    # bound_end appearing before bound_begin must hard-fail, never pass — the
    # spec calls out out-of-order markers as a hard fail.
    failures: list[str] = []
    assertions.check_vpn_confinement([SENTINEL, END, BEGIN], failures, sentinel_attempted=True)
    assert any("marker" in f for f in failures)


# ── Off-domain traffic (section E) ────────────────────────────────────────
#
# These mirror the D2 positive-control discipline above. The assertion this
# section replaces could not fail: it passed whenever no off-domain host
# appeared in the gateway log, which is exactly what a WebView that never
# attempted any off-domain request produces. Artifacts from the last green
# run confirmed all three signals were absent at once.

GW_PORTAL = {"path": "/portal", "headers": {"Host": "10.0.2.2:18080",
                                            "User-Agent": "Mozilla/5.0 (Linux; Android 14)"}}
GW_OFF_DOMAIN = {"path": "/track.js", "headers": {"Host": "evil-tracker.example.com"}}
AUDIT_COUNTED = {"observed_navigation_attempts": 1, "observed_resource_requests": 0}
AUDIT_ZERO = {"observed_navigation_attempts": 0, "observed_resource_requests": 0}
# Verbatim from CI run 30418445289. The request was ALLOWED out and DNS is what
# stopped it — neither off-domain hostname resolves in the emulator. A refusal
# short-circuits in shouldOverrideUrlLoading / shouldInterceptRequest and never
# reaches DNS, so a net:: transport error is positive proof of allow.
LOGCAT_ALLOWED_DNS_FAILED = (
    "07-28 17:39:38.317  3669  3669 W GatepathWebView: onReceivedError "
    "https://evil-tracker.example.com/track.js: code=-2 "
    "desc=net::ERR_NAME_NOT_RESOLVED isMainFrame=false\n"
)
# The off-domain host actually loaded — the other allow shape.
LOGCAT_ALLOWED_LOADED = (
    "07-28 17:39:38.317  3669  3669 D GatepathWebView: Page started: "
    "https://external-site.example.com/grant\n"
)
# A refusal: the WebView names the host, but the request produced no
# network-stack outcome at all. Returning true from shouldOverrideUrlLoading
# fires no onReceivedError, which is exactly why "no trace" is the tell.
LOGCAT_REFUSED = (
    "07-28 17:39:38.317  3669  3669 D GatepathWebView: Off-domain main-frame "
    "navigation to https://external-site.example.com/grant "
    "(portal host=10.0.2.2) — blocking\n"
)
# The other refusal shape: an app-side error code. ERR_BLOCKED_BY_CLIENT is
# raised by the app short-circuiting the request, not by the network stack.
LOGCAT_REFUSED_BY_CLIENT = (
    "07-28 17:39:38.317  3669  3669 W GatepathWebView: onReceivedError "
    "https://evil-tracker.example.com/track.js: code=-20 "
    "desc=net::ERR_BLOCKED_BY_CLIENT isMainFrame=false\n"
)


def test_off_domain_no_evidence_at_all_is_a_failure():
    """The regression this section exists for.

    No gateway hit, no counter, no WebView log line — the claim is simply
    unproven, and the old assertion reported it as a pass.
    """
    failures: list[str] = []
    assertions.check_off_domain([GW_PORTAL], [AUDIT_ZERO], "", failures)
    assert any("not_exercised" in f for f in failures), failures


def test_off_domain_gateway_evidence_passes():
    """Reached the captive gateway = allowed and confined, which is the design."""
    failures: list[str] = []
    assertions.check_off_domain(
        [GW_PORTAL, GW_OFF_DOMAIN], [AUDIT_COUNTED], LOGCAT_ALLOWED_DNS_FAILED, failures
    )
    assert failures == [], failures


def test_off_domain_counted_without_gateway_hit_still_counts_as_evidence():
    """DNS for the off-domain host need not resolve.

    onBlockedNavigation() fires in shouldOverrideUrlLoading BEFORE the request
    goes out, so a non-zero counter is real evidence even when nothing reaches
    the gateway.
    """
    failures: list[str] = []
    assertions.check_off_domain([GW_PORTAL], [AUDIT_COUNTED], "", failures)
    assert failures == [], failures


def test_off_domain_dns_failure_alone_is_an_allow_not_a_refusal():
    """The shape every real CI run produces, and it must PASS.

    Neither off-domain hostname resolves in the emulator and neither is in
    BlockedDomains, so a correctly-allowed request reaches no gateway and fires
    no counter. Its only trace is the WebView's own transport error — which is
    proof the app let the request out, since a refusal never reaches DNS.
    Keying the #119 guard off "attempted and not counted" failed on exactly
    this (CI run 30418445289).
    """
    failures: list[str] = []
    assertions.check_off_domain(
        [GW_PORTAL], [AUDIT_ZERO], LOGCAT_ALLOWED_DNS_FAILED, failures
    )
    assert failures == [], failures


def test_off_domain_page_load_alone_is_an_allow():
    failures: list[str] = []
    assertions.check_off_domain([GW_PORTAL], [AUDIT_ZERO], LOGCAT_ALLOWED_LOADED, failures)
    assert failures == [], failures


def test_off_domain_attempted_but_refused_fails():
    """The #119 regression guard.

    The WebView named an off-domain host, and the request left no trace at all
    — no network-stack outcome, no counter, no gateway hit. That is the shape
    of going back to refusing, which breaks cross-host sign-in on Meraki /
    Cisco ISE / UniFi.
    """
    failures: list[str] = []
    assertions.check_off_domain([GW_PORTAL], [AUDIT_ZERO], LOGCAT_REFUSED, failures)
    assert any("refus" in f.lower() for f in failures), failures


def test_off_domain_blocked_by_client_is_a_refusal():
    """ERR_BLOCKED_BY_CLIENT is raised by the app, not the network stack.

    It must not be mistaken for evidence that the request went out — otherwise
    the most literal form of the #119 regression would read as a pass.
    """
    failures: list[str] = []
    assertions.check_off_domain(
        [GW_PORTAL], [AUDIT_ZERO], LOGCAT_REFUSED_BY_CLIENT, failures
    )
    assert any("refus" in f.lower() for f in failures), failures


def test_off_domain_ignores_non_webview_logcat_lines():
    """Only the WebView's OWN log counts as an attempt.

    Any other component naming the host (the harness echoing config, say) is
    not evidence that the WebView tried to load it — the same rule
    _webview_attempted_sentinel applies for D2.
    """
    noise = "07-28 17:39:38.317  1  1 I SomeOtherTag: evil-tracker.example.com\n"
    failures: list[str] = []
    assertions.check_off_domain([GW_PORTAL], [AUDIT_ZERO], noise, failures)
    assert any("not_exercised" in f for f in failures), failures


# ── Diagnostics bundle (the shared artifact) ──────────────────────────────────
#
# These exist to prove check_diagnostics_bundle CAN fail. An assertion nobody
# has watched go red is indistinguishable from one that always passes, which is
# the defect that produced #134/#135.

GOOD_URI = "content://com.ventouxlabs.gatepath.fileprovider/diagnostics/gatepath-diagnostics.txt"
AUDIT = [{"ssid": "Airport-WiFi", "gateway_ip": "192.168.0.1",
          "portal_domain": "wifi.example-airport.com"}]
GOOD_BUNDLE = (
    "=== Gatepath diagnostics ===\n"
    "redacted: true\n"
    '{"ssid":"REDACTED","gateway_ip":"REDACTED","portal_domain":"REDACTED"}\n'
    "--- Latest portal probe capture ---\n"
    "(no intercepted response captured)\n"
    "--- Incident evidence ---\n"
    "(no incident evidence captured)\n"
)


def _run(bundle=GOOD_BUNDLE, audit=None, uri=GOOD_URI, mode="excluding"):
    failures: list[str] = []
    assertions.check_diagnostics_bundle(
        bundle, AUDIT if audit is None else audit, uri, mode, failures
    )
    return failures


def test_bundle_happy_path_passes():
    assert _run() == []


def test_empty_bundle_fails():
    assert any("bundle.file" in f for f in _run(bundle="   "))


def test_missing_fileprovider_uri_fails():
    # Empty sidecar == getUriForFile never returned.
    assert any("bundle.uri" in f for f in _run(uri="  \n"))


def test_non_content_uri_fails():
    assert any("bundle.uri" in f for f in _run(uri="file:///data/x.txt"))


def test_leaked_identifier_fails():
    leaky = GOOD_BUNDLE + "\nssid was Airport-WiFi\n"
    assert any("bundle.redacted" in f for f in _run(bundle=leaky))


def test_missing_redacted_token_fails():
    bare = "=== Gatepath diagnostics ===\n(no intercepted response captured)\n"
    assert any("bundle.redacted" in f for f in _run(bundle=bare))


def test_no_identifiers_to_check_against_fails_rather_than_passing_vacuously():
    # The whole point: with nothing to look for, "found no leaks" is not a pass.
    assert any("bundle.redacted" in f for f in _run(audit=[]))


def test_capture_that_outlived_its_incident_fails():
    stale = GOOD_BUNDLE.replace(
        "(no intercepted response captured)", "http_status: 200\ncontent_type: text/html"
    )
    assert any("bundle.capture_cleared" in f for f in _run(bundle=stale))


def test_resurrected_body_field_fails():
    revived = GOOD_BUNDLE + "body_sha256: abc123\n"
    assert any("bundle.no_body_evidence" in f for f in _run(bundle=revived))


def test_excluding_mode_evidence_outliving_validation_fails():
    # excluding mode: NetworkValidated's IncidentTracker.clearIf(network) clears
    # the evidence before this bundle is pulled, so the bundle must show the
    # cleared prose. A bundle that still carries `confinement: confined`
    # here means a previous incident's evidence outlived the incident it
    # describes — the evidence-block analog of
    # test_capture_that_outlived_its_incident_fails above.
    stale = GOOD_BUNDLE.replace(
        "(no incident evidence captured)", "confinement: confined\n"
    )
    assert any("bundle.evidence_cleared" in f for f in _run(bundle=stale))


def test_covering_mode_missing_confinement_field_fails():
    # covering mode: nothing ever validates, so nothing ever clears
    # `_evidence` — a bundle showing the CLEARED prose here means
    # confinement was never classified/rendered at all, which must fail
    # rather than pass quietly (the #134/#135 lesson).
    no_confinement = (
        "=== Gatepath diagnostics ===\n"
        "--- Incident evidence ---\n"
        "(no incident evidence captured)\n"
    )
    assert any(
        "bundle.confinement" in f
        for f in _run(bundle=no_confinement, mode="covering")
    )


def test_covering_mode_bundle_does_not_require_capture_cleared():
    # Nothing was ever validated in `covering` mode — MainViewModel classifies
    # TUNNELLED before any session or probe capture exists, so there is no
    # "outlived its incident" question to ask, unlike in `excluding` mode
    # (test_capture_that_outlived_its_incident_fails above).
    stale = GOOD_BUNDLE.replace(
        "(no intercepted response captured)", "http_status: 200\ncontent_type: text/html"
    )
    assert not any("bundle.capture_cleared" in f for f in _run(bundle=stale, mode="covering"))


def test_covering_mode_bundle_does_not_require_redaction_evidence():
    # `covering` mode's audit log is ALWAYS empty (no session ever opens),
    # so there are never any ssid/gateway_ip/portal_domain identifiers to
    # check redaction against. In `excluding` mode that same absence is a
    # real #134/#135-style failure (test_no_identifiers_to_check_against_...
    # above); in `covering` mode it is simply the expected shape of every
    # real run and must not fail.
    assert not any(
        "bundle.redacted" in f for f in _run(audit=[], mode="covering")
    )


# ── Confinement state, per-mode checks (Task 15) ──────────────────────────
#
# The two-mode CI matrix (Task 14) needs assertions that a Tunnelled run
# never opens a session and stays silent, and that a Confined run's session
# actually carries confinement=confined. These mirror the positive/negative
# discipline used throughout this file: each new check gets one case that
# passes and one that fails, so a check that can never go red doesn't slip in
# unnoticed (the #134/#135 lesson).

GW_PORTAL_ANDROID = {
    "path": "/portal",
    "headers": {"Host": "10.0.2.2:18080", "User-Agent": "Mozilla/5.0 (Linux; Android 14)"},
}


def test_covering_mode_requires_tunnelled_and_no_portal_hit():
    failures: list[str] = []
    assertions.check_confinement("tunnelled\n", "covering", failures)
    assert not failures
    assertions.check_confinement("confined\n", "covering", failures)
    assert failures and "confinement" in failures[-1]


def test_covering_mode_fails_on_any_android_portal_hit():
    failures: list[str] = []
    assertions.check_gateway_silent([GW_PORTAL_ANDROID], failures)
    assert failures
    failures.clear()
    assertions.check_gateway_silent([], failures)
    assert not failures


def test_excluding_mode_requires_confined_audit_entry():
    failures: list[str] = []
    assertions.check_audit_confined(
        [{"close_reason": "portal_completed", "confinement": "confined"}], failures
    )
    assert not failures
    assertions.check_audit_confined(
        [{"close_reason": "portal_completed", "confinement": "unconfined"}], failures
    )
    assert failures


def test_empty_state_file_is_a_failure_not_a_pass():
    failures: list[str] = []
    assertions.check_confinement("", "excluding", failures)
    assert failures


def test_covering_mode_audit_absent_passes_when_empty_or_missing():
    failures: list[str] = []
    assertions.check_audit_absent([], failures)
    assert not failures


def test_covering_mode_audit_absent_fails_on_portal_completed():
    failures: list[str] = []
    assertions.check_audit_absent(
        [{"close_reason": "portal_completed", "confinement": "confined"}], failures
    )
    assert failures


def test_vpn_silent_while_tunnelled_passes_when_silent():
    failures: list[str] = []
    assertions.check_vpn_silent_while_tunnelled([SENTINEL, BEGIN, END], failures)
    assert failures == []


def test_vpn_silent_while_tunnelled_fails_on_leak():
    failures: list[str] = []
    assertions.check_vpn_silent_while_tunnelled([SENTINEL, BEGIN, SENTINEL_LEAK, END], failures)
    assert any("LEAK" in f for f in failures)


# ── Diagnostics on request ────────────────────────────────────────────────

VM_CONFINED = "\nI GatepathVM: Confinement on 102: confined\n"
VM_RUNNING = "I GatepathVM: Running diagnostics on 102\n"


def _on_request(logcat="", bundle="", mode="excluding"):
    failures: list[str] = []
    assertions.check_diagnostics_on_request(logcat, bundle, mode, failures)
    return failures


def test_a_normal_sign_in_must_not_start_diagnostics():
    assert _on_request(VM_CONFINED) == []
    assert any("on_request" in f for f in _on_request(VM_CONFINED + VM_RUNNING))
    assert any("diagnostics.log" in f for f in _on_request(""))


def test_a_page_that_cannot_open_must_be_diagnosed():
    assert _on_request(bundle="top_finding: X\n", mode="covering") == []
    assert _on_request(bundle="(no diagnosis captured)\n", mode="covering")


def test_the_app_still_logs_the_lines_this_check_reads():
    source = Path(__file__).resolve().parents[3] / (
        "android/app/src/main/java/com/ventouxlabs/gatepath/MainViewModel.kt"
    )
    text = source.read_text()
    assert 'TAG = "GatepathVM"' in text
    for line in (assertions.LOG_CONFINEMENT, assertions.LOG_DIAGNOSTICS_STARTED):
        assert f'Log.i(TAG, "{line}$' in text


# ── main() routing, end to end (fix round 1) ──────────────────────────────
#
# Every check above is unit-tested in isolation, but nothing exercised
# main()'s own per-mode wiring — which is exactly how a real excluding-mode
# CI run was left calling check_vpn_confinement (D), guaranteed to hard-fail
# on `vpn.markers` because STEPS_EXCLUDING never lays a bound_begin/bound_end
# marker pair. These build a minimal-but-realistic artifacts directory per
# mode and call assertions.main() itself, so the routing is what's under
# test, not any one check function.


def _write_scenario_report(root, steps: list[str], extra_data: dict | None = None) -> None:
    extra_data = extra_data or {}
    payload = {
        "rc": 0,
        "steps": [
            {"name": name, "ok": True, "data": extra_data.get(name, {}), "error": None}
            for name in steps
        ],
    }
    (root / "scenario-report.json").write_text(json.dumps(payload))


def test_main_routes_excluding_mode_end_to_end(tmp_path):
    """The regression this round exists for: a realistic excluding-mode
    artifacts directory — including a vpn-sink.jsonl with NO markers, which
    is exactly what STEPS_EXCLUDING produces (Gatepath is EXCLUDED from the
    VPN there) — must pass, not hard-fail on vpn.markers."""
    steps = assertions.run_scenario.step_names(assertions.run_scenario.STEPS_EXCLUDING)
    _write_scenario_report(
        tmp_path,
        steps,
        extra_data={
            "connect": {"serial": "emulator-5554"},
            "set_probe_urls": {"probe_url": "http://10.0.2.2:18080/generate_204"},
            "wait_validated": {"validated_in_sec": 12},
        },
    )
    (tmp_path / "confinement-state.txt").write_text("confined\n")
    audit_entry = {
        "close_reason": "portal_completed",
        "confinement": "confined",
        "observed_navigation_attempts": 1,
        "observed_resource_requests": 0,
        **AUDIT[0],
    }
    (tmp_path / "audit_log.jsonl").write_text(json.dumps(audit_entry) + "\n")
    (tmp_path / "gateway-log.json").write_text(json.dumps([GW_PORTAL, GW_OFF_DOMAIN]))
    # NO markers — exactly what step_pull_vpn_sink produces in excluding mode
    # (a single pull for the record; the sink is not an oracle there at all).
    (tmp_path / "vpn-sink.jsonl").write_text(
        json.dumps({"dst": "10.0.2.2", "port": 18080, "proto": "TCP", "t": 1.0}) + "\n"
    )
    (tmp_path / "logcat.txt").write_text(LOGCAT_ALLOWED_DNS_FAILED + VM_CONFINED)
    (tmp_path / "diagnostics-bundle.txt").write_text(GOOD_BUNDLE)
    (tmp_path / "bundle-uri.txt").write_text(GOOD_URI)

    rc = assertions.main(["assertions.py", str(tmp_path), "--vpn-mode", "excluding"])
    assert rc == 0


def test_main_routes_covering_mode_end_to_end(tmp_path):
    steps = assertions.run_scenario.step_names(assertions.run_scenario.STEPS_COVERING)
    _write_scenario_report(
        tmp_path,
        steps,
        extra_data={
            "connect": {"serial": "emulator-5554"},
            "set_probe_urls": {"probe_url": "http://10.0.2.2:18080/generate_204"},
        },
    )
    (tmp_path / "confinement-state.txt").write_text("tunnelled\n")
    (tmp_path / "audit_log.jsonl").write_text("")
    (tmp_path / "gateway-log.json").write_text("[]")
    (tmp_path / "vpn-sink.jsonl").write_text(
        "\n".join(json.dumps(e) for e in (SENTINEL, BEGIN, END))
    )
    (tmp_path / "logcat.txt").write_text("")
    (tmp_path / "diagnostics-bundle.txt").write_text(
        "=== Gatepath diagnostics ===\n"
        "top_finding: VpnBlocking(interface=tun0)\n"
        "confinement: tunnelled\n"
        "(no incident evidence captured)\n"
    )
    (tmp_path / "bundle-uri.txt").write_text(GOOD_URI)

    rc = assertions.main(["assertions.py", str(tmp_path), "--vpn-mode", "covering"])
    assert rc == 0


def test_main_covering_mode_fails_on_sentinel_leak(tmp_path):
    steps = assertions.run_scenario.step_names(assertions.run_scenario.STEPS_COVERING)
    _write_scenario_report(
        tmp_path,
        steps,
        extra_data={
            "connect": {"serial": "emulator-5554"},
            "set_probe_urls": {"probe_url": "http://10.0.2.2:18080/generate_204"},
        },
    )
    (tmp_path / "confinement-state.txt").write_text("tunnelled\n")
    (tmp_path / "audit_log.jsonl").write_text("")
    (tmp_path / "gateway-log.json").write_text("[]")
    # A sentinel packet inside the bound window — the leak D exists to catch.
    (tmp_path / "vpn-sink.jsonl").write_text(
        "\n".join(json.dumps(e) for e in (SENTINEL, BEGIN, SENTINEL_LEAK, END))
    )
    (tmp_path / "logcat.txt").write_text("")
    (tmp_path / "diagnostics-bundle.txt").write_text(
        "=== Gatepath diagnostics ===\n"
        "top_finding: VpnBlocking(interface=tun0)\n"
        "confinement: tunnelled\n"
        "(no incident evidence captured)\n"
    )
    (tmp_path / "bundle-uri.txt").write_text(GOOD_URI)

    rc = assertions.main(["assertions.py", str(tmp_path), "--vpn-mode", "covering"])
    assert rc == 1
