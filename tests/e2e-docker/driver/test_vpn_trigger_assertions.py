"""Tests for the vpn-trigger assertions pass.

Each check is exercised against a synthetic artifact tree: the all-good tree
passes, and breaking exactly one thing turns exactly the matching label red.
That is the property a harness assertion needs and the one #120/#134 lacked:
it must be able to fail, and fail under the right name.

The drift guard at the bottom parses the app sources for every string the
pass keys on, so a reworded banner or log line breaks this suite instead of
silently making a negative check vacuous.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import assertions
import vpn_trigger_assertions as vta

REPO = Path(__file__).resolve().parents[3]
LINKS_VPN = "1: lo: <LOOPBACK>\n5: tun0@vpnpeer0: <BROADCAST> mtu 1500\n2: wlan0@if7: <UP>\n"
LINKS_NO_VPN = "1: lo: <LOOPBACK>\n2: wlan0@if7: <UP>\n"
PROBE_FAIL = "WARNING Probe URL error for http://connectivity-check.ubuntu.com/: [Errno -3]\n"
VPN_SEEN = "INFO VPN interface detected: tun0 (unknown)\n"
MONITOR = "INFO Portal monitor: event-driven NM-signal path active\n"
PS_CLEAN = "PID USER ARGS\n1 root /sbin/tini -- /entrypoint.sh\n40 tester python3 -m gatepath\n"
# The banner containers are always in the tree and always SHOWING, revealed or
# not (as in the real AT-SPI dumps); only their label/button children appear
# when revealed. Keeping them here makes every test exercise that trap.
BASE_NODES = [
    {"role": "frame", "name": "Gatepath", "showing": True, "visible": True},
    {"role": "button", "name": "Run diagnostics", "showing": True, "visible": True},
    {"role": "grouping", "name": vta.NM_PROMPT_TEXT, "showing": True, "visible": True},
]
# dbus-monitor's format, as captured in the offer phase: device-only changes.
_DEV_SIG = ("signal time=1.{n} sender=:1.4 -> destination=(null destination) serial={n} "
            "path=/org/freedesktop/NetworkManager/Devices/0; "
            "interface=org.freedesktop.DBus.Properties; member=PropertiesChanged\n"
            '   string "org.freedesktop.NetworkManager.Device"\n'
            "   array [\n      dict entry(\n         string \"{prop}\"\n"
            "         variant             {value}\n      )\n   ]\n   array [\n   ]\n")
DEVICE_ONLY_MONITOR = "".join(
    _DEV_SIG.format(n=n, prop=prop, value=value)
    for n, (prop, value) in enumerate([
        ("State", "uint32 100"),
        ("ActiveConnection", 'object path "/org/freedesktop/NetworkManager/ActiveConnection/1"'),
        ("Ip4Connectivity", "uint32 1"),
        ("Ip4Connectivity", "uint32 2"),
    ], start=10)
)
MANAGER_SIGNAL = ("signal time=2.0 sender=:1.4 -> destination=(null destination) serial=30 "
                  "path=/org/freedesktop/NetworkManager; "
                  "interface=org.freedesktop.NetworkManager; member=StateChanged\n   uint32 70\n")
REFUSED = {"action": "setup_captive", "decision": {"kind": "refused", "reason": "kernel_error"}}


def _nodes(*names: str) -> list[dict]:
    return BASE_NODES + [
        {"role": "label", "name": n, "showing": True, "visible": True} for n in names
    ]


def _write(root: Path, rel: str, content) -> None:  # type: ignore[no-untyped-def]
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, (dict, list)):
        content = json.dumps(content)
    path.write_text(content)


def _good_tree(root: Path) -> dict:
    offer = root / "vpn-trigger" / "offer"
    pre_log = MONITOR + PROBE_FAIL + VPN_SEEN + f"INFO {vta.OFFER_SHOWN}\n"
    post_log = pre_log + (
        f"INFO {vta.OPENING_PORTAL} http://connectivity-check.ubuntu.com/\n"
        f"INFO {vta.ENGAGE_REFUSED} (stage=setup, reason=kernel_error); using in-process WebView\n"
        f"WARNING {vta.NOT_OPENED}\n"
        f"WARNING VPN interfaces active: ['tun0 (unknown)']\n"
        f"INFO {vta.ONE_DECLINE}\n"
    )
    _write(offer, "app-preclick.log", pre_log)
    _write(offer, "app-postclick.log", post_log)
    _write(offer, "helper-audit-preclick.jsonl", "")
    _write(offer, "helper-audit-postclick.jsonl", json.dumps(REFUSED) + "\n")
    _write(offer, "ps-preclick.txt", PS_CLEAN)
    _write(offer, "ps-postclick.txt", PS_CLEAN)
    pre_nodes = _nodes(vta.NM_PROMPT_TEXT) + [
        {"role": "button", "name": "Open", "showing": True, "visible": True}]
    _write(offer, "atspi-preclick.json", {"nodes": pre_nodes})
    _write(offer, "atspi-postclick.json", {"nodes": _nodes(vta.NM_REFUSAL_TEXT)})
    _write(offer, "atspi-click.json", {"clicked": True, "actions": ["click"]})
    _write(offer, "dbus-monitor.log", DEVICE_ONLY_MONITOR)

    for name, log in (("no-vpn", MONITOR + PROBE_FAIL), ("full-under-vpn", MONITOR + PROBE_FAIL + VPN_SEEN)):
        d = root / "vpn-trigger" / name
        _write(d, "app-final.log", log)
        _write(d, "helper-audit-final.jsonl", json.dumps(REFUSED) + "\n")  # the offer phase's
        _write(d, "ps-final.txt", PS_CLEAN)
        _write(d, "atspi-final.json", {"nodes": BASE_NODES})
        _write(d, "dbusmock-nm.log", "" if name == "no-vpn" else "1.0 GetDevices\n2.0 GetDevices\n")

    report = {
        "scenario": "vpn-trigger",
        "rc": 0,
        "steps": [
            {"name": "substrate", "ok": True, "data": {}},
            {"name": "offer", "ok": True, "data": {
                "links": LINKS_VPN, "ip4_connectivity": 2, "monitor_up": True,
                "monitor_path": "event-driven", "helper_audit_lines_before": 0,
                "initial_ip4_connectivity": 1, "signals": "device",
                "offer_before_trigger": False, "nm_owner": ":1.4",
                "offer_latency_s": 0.4}},
            {"name": "no-vpn", "ok": True, "data": {
                "links": LINKS_NO_VPN, "ip4_connectivity": 2, "monitor_up": True,
                "monitor_path": "event-driven", "helper_audit_lines_before": 1}},
            {"name": "full-under-vpn", "ok": True, "data": {
                "links": LINKS_VPN, "ip4_connectivity": 4, "monitor_up": True,
                "monitor_path": "event-driven", "helper_audit_lines_before": 1}},
        ],
    }
    _write(root, "scenario-report.json", report)
    return report


def _failed_labels(root: Path) -> set[str]:
    report = json.loads((root / "scenario-report.json").read_text())
    failed: list[str] = []
    vta.check(root, report, lambda label, _msg: failed.append(label), lambda *_: None)
    return set(failed)


def _append(path: Path, text: str) -> None:
    path.write_text(path.read_text() + text)


def test_the_good_tree_passes_end_to_end(tmp_path, capsys):
    _good_tree(tmp_path)
    assert _failed_labels(tmp_path) == set()
    assert assertions.main(["assertions.py", str(tmp_path), "vpn-trigger"]) == 0


def test_a_vpn_trigger_report_is_not_judged_as_baseline_or_vice_versa(tmp_path, capsys):
    _good_tree(tmp_path)
    assert assertions.main(["assertions.py", str(tmp_path)]) == 1
    assert "scenario.kind" in capsys.readouterr().err


def test_no_offer_logged_fails_offer_shown(tmp_path):
    _good_tree(tmp_path)
    p = tmp_path / "vpn-trigger/offer/app-preclick.log"
    p.write_text(p.read_text().replace(vta.OFFER_SHOWN, "something else"))
    assert _failed_labels(tmp_path) == {"offer.shown"}


def test_banner_text_present_but_not_showing_fails_offer_shown(tmp_path):
    _good_tree(tmp_path)
    p = tmp_path / "vpn-trigger/offer/atspi-preclick.json"
    nodes = json.loads(p.read_text())["nodes"]
    for n in nodes:
        if n["name"] == vta.NM_PROMPT_TEXT:
            n["showing"] = False
    p.write_text(json.dumps({"nodes": nodes}))
    assert _failed_labels(tmp_path) == {"offer.shown"}


def test_setup_before_click_fails_no_helper_before_click(tmp_path):
    _good_tree(tmp_path)
    _write(tmp_path, "vpn-trigger/offer/helper-audit-preclick.jsonl", json.dumps(REFUSED) + "\n")
    assert "offer.no_helper_before_click" in _failed_labels(tmp_path)


def test_open_attempt_logged_before_click_fails_no_helper_before_click(tmp_path):
    _good_tree(tmp_path)
    _append(tmp_path / "vpn-trigger/offer/app-preclick.log", f"INFO {vta.OPENING_PORTAL} x\n")
    assert _failed_labels(tmp_path) == {"offer.no_helper_before_click"}


def test_webkit_process_before_click_fails_no_portal_before_click(tmp_path):
    _good_tree(tmp_path)
    _append(tmp_path / "vpn-trigger/offer/ps-preclick.txt", "77 tester /usr/libexec/webkitgtk-6.0/WebKitWebProcess 7\n")
    assert _failed_labels(tmp_path) == {"offer.no_portal_before_click"}


def test_banner_container_alone_does_not_count_as_shown(tmp_path):
    """The hidden banner's container is SHOWING in real dumps; without the
    label child the offer must not count as shown."""
    _good_tree(tmp_path)
    p = tmp_path / "vpn-trigger/offer/atspi-preclick.json"
    nodes = [n for n in json.loads(p.read_text())["nodes"]
             if not (n["role"] == "label" and n["name"] == vta.NM_PROMPT_TEXT)]
    p.write_text(json.dumps({"nodes": nodes}))
    assert _failed_labels(tmp_path) == {"offer.shown"}


def test_click_not_performed_fails(tmp_path):
    _good_tree(tmp_path)
    _write(tmp_path, "vpn-trigger/offer/atspi-click.json", {"clicked": False, "error": "no button"})
    assert _failed_labels(tmp_path) == {"click.performed"}


def test_helper_never_asked_after_click_fails_helper_refused(tmp_path):
    _good_tree(tmp_path)
    _write(tmp_path, "vpn-trigger/offer/helper-audit-postclick.jsonl", "")
    assert _failed_labels(tmp_path) == {"click.helper_refused"}


def test_helper_success_fails_helper_refused(tmp_path):
    _good_tree(tmp_path)
    ok_entry = {"action": "setup_captive", "decision": {"kind": "success"}}
    _write(tmp_path, "vpn-trigger/offer/helper-audit-postclick.jsonl", json.dumps(ok_entry) + "\n")
    assert "click.helper_refused" in _failed_labels(tmp_path)


def test_click_path_exception_is_not_a_helper_refusal(tmp_path):
    _good_tree(tmp_path)
    _append(tmp_path / "vpn-trigger/offer/app-postclick.log", f"ERROR {vta.CLICK_PATH_ERROR}\n")
    assert _failed_labels(tmp_path) == {"click.app_saw_helper_refusal"}


def test_refusal_banner_missing_fails(tmp_path):
    _good_tree(tmp_path)
    _write(tmp_path, "vpn-trigger/offer/atspi-postclick.json", {"nodes": BASE_NODES})
    assert _failed_labels(tmp_path) == {"click.refusal_banner"}


def test_in_process_fallback_fails_no_in_process_fallback(tmp_path):
    _good_tree(tmp_path)
    nodes = _nodes(vta.NM_REFUSAL_TEXT) + [
        {"role": "button", "name": "Dismiss", "showing": True, "visible": True}]
    _write(tmp_path, "vpn-trigger/offer/atspi-postclick.json", {"nodes": nodes})
    assert _failed_labels(tmp_path) == {"click.no_in_process_fallback"}


def test_skipped_instead_of_declined_fails_one_decline(tmp_path):
    _good_tree(tmp_path)
    p = tmp_path / "vpn-trigger/offer/app-postclick.log"
    p.write_text(p.read_text().replace(vta.ONE_DECLINE, ""))
    assert _failed_labels(tmp_path) == {"click.one_decline"}


def test_offer_without_vpn_fails_no_vpn(tmp_path):
    _good_tree(tmp_path)
    _append(tmp_path / "vpn-trigger/no-vpn/app-final.log", f"INFO {vta.OFFER_SHOWN}\n")
    assert _failed_labels(tmp_path) == {"no-vpn.no_offer"}


def test_nm_asked_without_vpn_fails_no_vpn_premise(tmp_path):
    _good_tree(tmp_path)
    _write(tmp_path, "vpn-trigger/no-vpn/dbusmock-nm.log", "1.0 GetDevices\n")
    assert _failed_labels(tmp_path) == {"no-vpn.premise"}


def test_probe_never_ran_makes_the_negative_vacuous(tmp_path):
    _good_tree(tmp_path)
    _write(tmp_path, "vpn-trigger/no-vpn/app-final.log", MONITOR)
    assert _failed_labels(tmp_path) == {"no-vpn.premise"}


def test_banner_under_full_fails_full_under_vpn(tmp_path):
    _good_tree(tmp_path)
    _write(tmp_path, "vpn-trigger/full-under-vpn/atspi-final.json",
           {"nodes": _nodes(vta.NM_PROMPT_TEXT)})
    assert _failed_labels(tmp_path) == {"full-under-vpn.no_offer"}


def test_nm_never_asked_under_vpn_makes_full_vacuous(tmp_path):
    _good_tree(tmp_path)
    _write(tmp_path, "vpn-trigger/full-under-vpn/dbusmock-nm.log", "")
    assert _failed_labels(tmp_path) == {"full-under-vpn.premise"}


def test_an_offer_only_after_the_safety_reread_fails_offer_shown(tmp_path):
    """The re-read (every 20 s) also reaches the offer; only a prompt offer
    proves the app woke on the device signal itself."""
    report = _good_tree(tmp_path)
    report["steps"][1]["data"]["offer_latency_s"] = 20.3
    _write(tmp_path, "scenario-report.json", report)
    assert _failed_labels(tmp_path) == {"offer.shown"}


def test_no_recorded_latency_fails_offer_shown(tmp_path):
    report = _good_tree(tmp_path)
    del report["steps"][1]["data"]["offer_latency_s"]
    _write(tmp_path, "scenario-report.json", report)
    assert _failed_labels(tmp_path) == {"offer.shown"}


def test_polling_fallback_fails_the_harness(tmp_path):
    report = _good_tree(tmp_path)
    report["steps"][1]["data"]["monitor_path"] = "polling"
    _write(tmp_path, "scenario-report.json", report)
    assert _failed_labels(tmp_path) == {"offer.harness"}


def test_a_manager_state_changed_breaks_the_trigger_shape(tmp_path):
    _good_tree(tmp_path)
    _append(tmp_path / "vpn-trigger/offer/dbus-monitor.log", MANAGER_SIGNAL)
    assert _failed_labels(tmp_path) == {"offer.trigger_shape"}


def test_device_signal_from_another_sender_breaks_the_trigger_shape(tmp_path):
    _good_tree(tmp_path)
    p = tmp_path / "vpn-trigger/offer/dbus-monitor.log"
    p.write_text(p.read_text().replace("sender=:1.4", "sender=:1.99"))
    assert _failed_labels(tmp_path) == {"offer.trigger_shape"}


def test_an_offer_before_the_trigger_breaks_the_trigger_shape(tmp_path):
    report = _good_tree(tmp_path)
    report["steps"][1]["data"]["offer_before_trigger"] = True
    _write(tmp_path, "scenario-report.json", report)
    assert _failed_labels(tmp_path) == {"offer.trigger_shape"}


def test_a_missing_phase_is_a_failure_not_a_skip(tmp_path):
    report = _good_tree(tmp_path)
    report["steps"] = [s for s in report["steps"] if s["name"] != "full-under-vpn"]
    _write(tmp_path, "scenario-report.json", report)
    assert _failed_labels(tmp_path) == {"full-under-vpn.harness"}


# ── drift guard: every string the pass keys on still exists in the app ──────


def _src(rel: str) -> str:
    return (REPO / "desktop" / "gatepath" / rel).read_text()


def _joined_literals(source: str, name: str) -> str:
    """The value of NAME = ( "..." "..." ) — adjacent string literals joined."""
    m = re.search(rf"^{name} = \(?\s*((?:\"[^\"]*\"\s*)+)\)?", source, re.MULTILINE)
    assert m, f"{name} not found"
    return "".join(re.findall(r"\"([^\"]*)\"", m.group(1)))


def test_banner_texts_match_the_app():
    assert _joined_literals(_src("nm_prompt.py"), "NM_PROMPT_TEXT") == vta.NM_PROMPT_TEXT
    assert _joined_literals(_src("window_nm.py"), "NM_REFUSAL_TEXT") == vta.NM_REFUSAL_TEXT


def test_log_lines_match_the_app():
    assert vta.OFFER_SHOWN in _src("nm_prompt.py")
    assert "NM portal offer declined: %d of %d attempts used this hour" in _src("nm_retrigger_gate.py")
    assert "_BUDGET_MAX = 4" in _src("nm_retrigger_gate.py")  # ONE_DECLINE says "of 4"
    window = _src("window.py")
    for line in (vta.NOT_OPENED, vta.ENGAGE_REFUSED, "helper engaged: pid", "Opening portal: %s"):
        assert line in window, line
    assert vta.CLICK_PATH_ERROR in _src("nm_prompt.py")
    assert "while the probe found no portal" in _src("portal_monitor.py")
    assert 'logger.info("VPN interface detected: %s"' in _src("vpn_detector.py")
    assert 'logger.warning("Probe URL error for %s: %s"' in _src("portal_probe.py")
    assert '"Dismiss"' in window


def test_latency_bound_stays_below_the_safety_reread_interval():
    """If the re-read got faster than the bound, it could satisfy offer.shown
    without the direct device-signal wake."""
    m = re.search(r"^RECHECK_INTERVAL_SECONDS = (\d+)", _src("nm_recheck_timer.py"), re.MULTILINE)
    assert m, "RECHECK_INTERVAL_SECONDS not found"
    assert vta.OFFER_MAX_LATENCY_SECONDS < int(m.group(1)) / 2
