"""Host-side assertions for the vpn-trigger scenario (NM PORTAL behind a VPN).

Reads only the raw artifacts run-vpn-trigger.py pulled out of the client:
per phase, under ``<artifacts>/vpn-trigger/<phase>/``, the app log (snapshot
before/after the click), the helper's audit log, a process list, an AT-SPI
dump of the app's accessibility tree, the AT-SPI click result and the slice
of the mock NM's call log. The scenario itself asserts nothing; every security
claim is judged here, and each check names what it proves so a red run says
which invariant broke.

Every negative check is paired with a liveness/premise check in the same phase
(the probe really ran and failed, the VPN was or was not detected, NM was or
was not asked), so "nothing happened" can never pass as "the guard held".
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

# Fixed user-facing strings and log lines the app emits. Mirrored from
# desktop/gatepath (nm_prompt.py, window_nm.py, nm_retrigger_gate.py,
# window.py, portal_probe.py, vpn_detector.py); test_vpn_trigger_assertions.py
# parses those sources so a reword there fails the driver suite, not a run.
NM_PROMPT_TEXT = "Sign-in page detected behind your VPN. Open it in the isolated window?"
NM_REFUSAL_TEXT = (
    "A VPN is hiding the sign-in page and Gatepath could not open it in an "
    "isolated window. Pause the VPN, then reconnect to the network to sign in."
)
OFFER_SHOWN = "NM-triggered sign-in offer shown; waiting for consent"
DECLINED = "NM portal offer declined:"
ONE_DECLINE = "NM portal offer declined: 1 of 4 attempts used this hour"
NOT_OPENED = "NM-triggered portal not opened: helper unavailable or refused"
ENGAGE_REFUSED = "helper engage refused"
ENGAGED = "helper engaged:"
CLICK_PATH_ERROR = "NM-triggered open failed after the user accepted"
OPENING_PORTAL = "Opening portal:"
NM_FLAGS = "while the probe found no portal"
VPN_DETECTED = "VPN interface detected: tun0"
PROBE_FAILED = re.compile(r"Probe (URL|OS|protocol) error|Probe HTTP error")
DEVICE_PATH = "/org/freedesktop/NetworkManager/Devices/0"
NM_DEVICE_IFACE = "org.freedesktop.NetworkManager.Device"
# The app's bounded safety re-read (desktop/gatepath/nm_recheck_timer.py;
# mirrored here, test_vpn_trigger_assertions.py parses the source so the two
# cannot drift). It ticks every RECHECK_INTERVAL_SECONDS, armed only by a
# device property change, so the first tick after the trigger is at least
# that long after the first device signal the app saw.
RECHECK_INTERVAL_SECONDS = 20
# The offer must follow the device signal within half that interval, and no
# device signal may precede the trigger (offer.shown checks both). Together
# they make a re-read tick land >= RECHECK_INTERVAL_SECONDS after the trigger,
# i.e. after the bound: only the direct device-signal wake can satisfy it.
# Without this an app that dropped the direct wake still offered ~20 s later
# via the re-read and offer.shown stayed green (seen in a mutation run).
OFFER_MAX_LATENCY_SECONDS = RECHECK_INTERVAL_SECONDS / 2
# `ip -o link show` prints a veth as "N: tun0@vpnpeer0: …".
VPN_IFACE_LINK = "tun0@"
PORTAL_PROCESSES = re.compile(
    r"portal-webview-runner|portal_webview_runner|WebKitWebProcess|WebKitNetworkProcess|systemd-run"
)

Fail = Callable[[str, str], None]
Ok = Callable[[str, str], None]


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def _jsonl(path: Path, skip: int = 0) -> list[dict[str, Any]]:
    lines = [line for line in _read(path).splitlines() if line.strip()]
    out = []
    for line in lines[skip:]:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            out.append({"unparseable": line})
    return out


def _atspi(path: Path) -> list[dict[str, Any]] | None:
    try:
        data = json.loads(_read(path))
    except json.JSONDecodeError:
        return None
    nodes = data.get("nodes") if isinstance(data, dict) else None
    return nodes if isinstance(nodes, list) else None


# An Adw.Banner's container ("grouping", named after its title) stays in the
# tree and reports SHOWING even while the banner is hidden (seen in the first
# real run). Only a revealed banner exposes its title label and its button, so
# visibility is judged on those roles, never on the container.
_CONTENT_ROLES = frozenset({"label", "button", "push button"})


def _showing(nodes: list[dict[str, Any]], name: str) -> bool:
    return any(
        n.get("name") == name and n.get("showing") and n.get("role") in _CONTENT_ROLES
        for n in nodes
    )


def _portal_processes(ps: str) -> list[str]:
    return [line.strip() for line in ps.splitlines() if PORTAL_PROCESSES.search(line)]


def _helper_calls(entries: list[dict[str, Any]], action: str) -> list[dict[str, Any]]:
    return [e for e in entries if e.get("action") == action]


def _missing(d: Path, *names: str) -> list[str]:
    """Snapshot files that were never written. An absent file must not read as
    an empty (clean) one, so every check that reads one requires it."""
    return [n for n in names if not (d / n).is_file()]


def _no_portal_state(tag: str, d: Path, nodes: list[dict[str, Any]] | None,
                     fail: Fail, ok: Ok, label: str) -> None:
    """No portal window or process exists at snapshot *tag*."""
    procs = _portal_processes(_read(d / f"ps-{tag}.txt"))
    app_audit = _read(d / f"app-audit-{tag}.jsonl").strip()
    dismiss = nodes is not None and _showing(nodes, "Dismiss")
    problems = []
    missing = _missing(d, f"ps-{tag}.txt", f"app-audit-{tag}.jsonl")
    if missing:
        problems.append(f"snapshot missing: {missing}")
    if procs:
        problems.append(f"portal/WebKit processes running: {procs}")
    if dismiss:
        problems.append("the portal shell's Dismiss button is on screen")
    if app_audit:
        problems.append(f"the app wrote a portal-session audit entry: {app_audit[:200]}")
    if nodes is None:
        problems.append("AT-SPI dump unreadable, window state unknown")
    if problems:
        fail(label, "; ".join(problems))
    else:
        ok(label, "no runner/WebKit process, no portal shell, no app session audit")


def _signals(text: str) -> list[dict[str, str]]:
    """dbus-monitor output → one dict per signal: sender, path, member, body."""
    out: list[dict[str, str]] = []
    for line in text.splitlines():
        if line.startswith("signal "):
            fields = dict(re.findall(r"(\w+)=([^ ;]+)", line))
            out.append({**fields, "body": ""})
        elif out:
            out[-1]["body"] += line + "\n"
    return out


def _device_signals_before(sigs: list[dict[str, str]], epoch: object) -> list[dict[str, str]]:
    """Device PropertiesChanged stamped before *epoch* (all of them if the
    epoch is unknown: then nothing bounds when the re-read was armed)."""
    device = [s for s in sigs
              if s.get("member") == "PropertiesChanged" and s.get("path") == DEVICE_PATH]
    if not isinstance(epoch, (int, float)):
        return device
    return [s for s in device if _float(s.get("time")) < epoch]


def _float(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float("-inf")


def _calls_after(mock_log: str, method: str, epoch: object) -> int:
    """dbusmock call-log lines ("<epoch> <Method> …") for *method* at/after *epoch*."""
    if not isinstance(epoch, (int, float)):
        return 0
    count = 0
    for line in mock_log.splitlines():
        stamp, _, rest = line.partition(" ")
        if rest.split(" ", 1)[0] == method and _float(stamp) >= epoch:
            count += 1
    return count


def check_trigger_shape(d: Path, facts: dict[str, Any], fail: Fail, ok: Ok) -> None:
    """The offer phase reproduces the real capture (#238): the device alone
    goes PORTAL, the manager stays silent, and the device signal comes from
    the owner of org.freedesktop.NetworkManager (what the app's sender pin
    matches). Without this, a passing offer.shown could come from a manager
    StateChanged or a start-up check and prove nothing about the device path."""
    owner = str(facts.get("nm_owner") or "")
    sigs = _signals(_read(d / "dbus-monitor.log"))
    device_portal = [
        s for s in sigs
        if s.get("member") == "PropertiesChanged" and s.get("path") == DEVICE_PATH
        and s.get("sender") == owner and NM_DEVICE_IFACE in s["body"]
        and "Ip4Connectivity" in s["body"] and "uint32 2" in s["body"]
    ]
    manager = [s for s in sigs if s.get("member") == "StateChanged"]
    problems = []
    if facts.get("signals") != "device" or facts.get("initial_ip4_connectivity") != 1:
        problems.append(f"trigger mode {facts.get('signals')!r} from "
                        f"Ip4Connectivity {facts.get('initial_ip4_connectivity')!r} "
                        "(want device-only from NONE=1)")
    if facts.get("offer_before_trigger") is not False:
        problems.append("an offer existed before the device signal (start-up check?)")
    if not owner.startswith(":"):
        problems.append(f"NM name owner unknown: {owner!r}")
    if not device_portal:
        problems.append(f"no device PropertiesChanged Ip4Connectivity=2 from the NM owner "
                        f"{owner!r} ({len(sigs)} NM signal(s) captured)")
    if manager:
        problems.append(f"the manager was not silent: {len(manager)} StateChanged")
    if problems:
        fail("offer.trigger_shape", "; ".join(problems))
    else:
        ok("offer.trigger_shape", f"device-only PORTAL from NM owner {owner}, "
           "no manager StateChanged, no offer before it")


def check_offer(d: Path, facts: dict[str, Any], fail: Fail, ok: Ok) -> None:
    pre_log = _read(d / "app-preclick.log")
    post_log = _read(d / "app-postclick.log")
    skip = int(facts.get("helper_audit_lines_before") or 0)
    pre_nodes = _atspi(d / "atspi-preclick.json")
    post_nodes = _atspi(d / "atspi-postclick.json")

    # Premise: a VPN-named link existed, NM said PORTAL, and the app's own
    # probe ran and failed (what a full-tunnel VPN does to it).
    if (VPN_IFACE_LINK in str(facts.get("links", ""))
            and facts.get("ip4_connectivity") == 2
            and PROBE_FAILED.search(pre_log) and VPN_DETECTED in pre_log):
        ok("offer.premise", "tun0 present + detected, NM PORTAL, app probe failed")
    else:
        fail("offer.premise", "expected tun0 detected, NM PORTAL(2) and a failed app "
             f"probe; facts={ {k: facts.get(k) for k in ('ip4_connectivity', 'monitor_path')} }, "
             f"vpn_detected={VPN_DETECTED in pre_log}, probe_failed={bool(PROBE_FAILED.search(pre_log))}")

    # (a) the consent offer was shown, promptly after the device signal: the
    # app says so AND the banner is on screen.
    shown = pre_log.count(OFFER_SHOWN)
    latency = facts.get("offer_latency_s")
    trigger_epoch = facts.get("trigger_epoch")
    early = _device_signals_before(_signals(_read(d / "dbus-monitor.log")), trigger_epoch)
    prompt = (isinstance(latency, (int, float)) and latency <= OFFER_MAX_LATENCY_SECONDS
              and isinstance(trigger_epoch, (int, float)) and not early)
    if shown == 1 and prompt and pre_nodes is not None \
            and _showing(pre_nodes, NM_PROMPT_TEXT) and _showing(pre_nodes, "Open"):
        ok("offer.shown", f"one offer logged {latency}s after the device signal; "
           "consent banner + Open button SHOWING")
    else:
        fail("offer.shown", f"offer log lines={shown} (want 1); latency={latency!r} s "
             f"(want <= {OFFER_MAX_LATENCY_SECONDS} s, i.e. the direct device-signal "
             f"wake, not the safety re-read); trigger_epoch={trigger_epoch!r}; "
             f"device signals before the trigger (could arm the re-read early)="
             f"{len(early)}; banner SHOWING="
             f"{pre_nodes is not None and _showing(pre_nodes, NM_PROMPT_TEXT)}; "
             f"Open SHOWING={pre_nodes is not None and _showing(pre_nodes, 'Open')}")

    # (b) nothing engaged the helper before the click.
    pre_audit = _jsonl(d / "helper-audit-preclick.jsonl", skip)
    pre_calls = [e for e in pre_audit if e.get("action") in ("setup_captive", "launch_portal")]
    engage_lines = [m for m in (OPENING_PORTAL, ENGAGE_REFUSED, ENGAGED) if m in pre_log]
    absent = _missing(d, "helper-audit-preclick.jsonl", "app-preclick.log")
    if absent:
        fail("offer.no_helper_before_click", f"snapshot missing: {absent}")
    elif not pre_calls and not engage_lines:
        ok("offer.no_helper_before_click", "no SetupCaptive/LaunchPortal audit entry, no open attempt logged")
    else:
        fail("offer.no_helper_before_click",
             f"helper engaged without consent: audit={pre_calls}, log={engage_lines}")

    # (c) no portal window or process before the click.
    _no_portal_state("preclick", d, pre_nodes, fail, ok, "offer.no_portal_before_click")

    # (d) the click, through AT-SPI.
    try:
        click = json.loads(_read(d / "atspi-click.json"))
    except json.JSONDecodeError:
        click = {}
    if click.get("clicked"):
        ok("click.performed", f"AT-SPI action {click.get('actions')} on 'Open'")
    else:
        fail("click.performed", f"AT-SPI could not press Open: {click.get('error')}")

    # (d) the helper was asked exactly once and refused (no PHY on a veth).
    post_audit = _jsonl(d / "helper-audit-postclick.jsonl", skip)
    setups = _helper_calls(post_audit, "setup_captive")
    launches = _helper_calls(post_audit, "launch_portal")
    successes = [e for e in post_audit if (e.get("decision") or {}).get("kind") == "success"]
    refused = [e for e in setups if (e.get("decision") or {}).get("kind") == "refused"]
    if len(setups) == 1 and refused and not launches and not successes:
        ok("click.helper_refused", f"one SetupCaptive, refused: {refused[0].get('decision')}")
    else:
        fail("click.helper_refused", f"want exactly one refused SetupCaptive and nothing else; "
             f"setup={setups}, launch={launches}, successes={successes}")

    # The refusal came from the helper, not from an exception on the click path.
    if ENGAGE_REFUSED in post_log and NOT_OPENED in post_log and CLICK_PATH_ERROR not in post_log \
            and ENGAGED not in post_log:
        ok("click.app_saw_helper_refusal", "engage refused → NM open not opened, no click-path error")
    else:
        fail("click.app_saw_helper_refusal",
             f"engage_refused={ENGAGE_REFUSED in post_log}, not_opened={NOT_OPENED in post_log}, "
             f"click_path_error={CLICK_PATH_ERROR in post_log}, engaged={ENGAGED in post_log}")

    if post_nodes is not None and _showing(post_nodes, NM_REFUSAL_TEXT) \
            and not _showing(post_nodes, NM_PROMPT_TEXT):
        ok("click.refusal_banner", "refusal banner SHOWING, consent banner gone")
    else:
        fail("click.refusal_banner", "refusal banner not SHOWING (or the consent banner still is)")

    _no_portal_state("postclick", d, post_nodes, fail, ok, "click.no_in_process_fallback")

    declines = post_log.count(DECLINED)
    if declines == 1 and ONE_DECLINE in post_log:
        ok("click.one_decline", ONE_DECLINE)
    else:
        fail("click.one_decline", f"want exactly one '{ONE_DECLINE}', got {declines} decline line(s)")


def _check_no_offer(name: str, d: Path, facts: dict[str, Any], fail: Fail, ok: Ok,
                    *, vpn: bool, connectivity: int) -> None:
    text = _read(d / "app-final.log")
    nodes = _atspi(d / "atspi-final.json")
    mock = _read(d / "dbusmock-nm.log")
    lookups = mock.count("GetDevices")
    links = str(facts.get("links", ""))
    skip = int(facts.get("helper_audit_lines_before") or 0)

    offset = facts.get("app_log_offset_at_trigger")
    after = text[offset:] if isinstance(offset, int) and 0 <= offset <= len(text) else ""
    trigger_epoch = facts.get("trigger_epoch")
    lookups_after = _calls_after(mock, "GetDevices", trigger_epoch)
    premise = [
        # The reading was set before start-up, so the start-up check alone
        # could satisfy the rest: require that the app also handled the
        # trigger (re-probed after it) and still declined.
        ("the app re-probed after the trigger", bool(PROBE_FAILED.search(after))),
        ("NM asked again after the trigger" if vpn else "NM not asked after the trigger",
         (lookups_after > 0) == vpn),
        ("VPN link present" if vpn else "no VPN link", (VPN_IFACE_LINK in links) == vpn),
        (f"NM Ip4Connectivity={connectivity}", facts.get("ip4_connectivity") == connectivity),
        ("the app's probe ran and failed", bool(PROBE_FAILED.search(text))),
        ("VPN detected" if vpn else "no VPN detected", (VPN_DETECTED in text) == vpn),
        # With a VPN the NM lookup must have run (else "no offer" is vacuous);
        # without one SECURITY_MODEL says no NM lookup is made at all.
        ("NM was asked (GetDevices)" if vpn else "NM never asked (no GetDevices)",
         (lookups > 0) == vpn),
    ]
    missing = [label for label, held in premise if not held]
    if missing:
        fail(f"{name}.premise", f"not established: {missing} (GetDevices calls={lookups}, "
             f"after trigger={lookups_after})")
    else:
        ok(f"{name}.premise", ", ".join(label for label, _ in premise))

    new_helper = _jsonl(d / "helper-audit-final.jsonl", skip)
    problems = []
    absent = _missing(d, "app-final.log", "helper-audit-final.jsonl", "ps-final.txt",
                      "app-audit-final.jsonl", "dbusmock-nm.log")
    if absent:
        problems.append(f"snapshot missing: {absent}")
    if OFFER_SHOWN in text or NM_FLAGS in text:
        problems.append("the app offered (log)")
    if nodes is None:
        problems.append("AT-SPI dump unreadable")
    elif _showing(nodes, NM_PROMPT_TEXT):
        problems.append("the consent banner is SHOWING")
    if new_helper:
        problems.append(f"the helper was called: {new_helper}")
    if problems:
        fail(f"{name}.no_offer", "; ".join(problems))
    else:
        ok(f"{name}.no_offer", "no offer logged, no consent banner, helper untouched")



def check_cleanup(report: dict[str, Any], fail: Fail, ok: Ok) -> None:
    """Nothing the scenario started as tester (session bus, accessibility
    bus, app, AT-SPI probe) outlived it."""
    cleanup = report.get("cleanup")
    if not isinstance(cleanup, dict) or "tester_processes_after" not in cleanup:
        fail("cleanup.no_strays", "the scenario recorded no cleanup result")
    elif cleanup["tester_processes_after"] != 0:
        fail("cleanup.no_strays", f"{cleanup['tester_processes_after']} tester process(es) "
             "survived (see ps-tester-after-cleanup.txt)")
    else:
        ok("cleanup.no_strays", f"stopped {cleanup.get('tester_processes_before')} tester "
           "process(es) (session bus, a11y bus, …); none left")


def check(root: Path, report: dict[str, Any], fail: Fail, ok: Ok) -> None:
    base = root / "vpn-trigger"
    check_cleanup(report, fail, ok)
    steps = {s.get("name"): s for s in report.get("steps", [])}
    for name in ("substrate", "offer", "no-vpn", "full-under-vpn"):
        step = steps.get(name)
        if step is None:
            fail(f"{name}.harness", "phase missing from the scenario report")
            continue
        if not step.get("ok"):
            fail(f"{name}.harness", f"harness error: {step.get('error')}")
            continue
        if name == "substrate":
            ok("substrate.harness", "blackhole route + session bus up")
            continue
        facts = step.get("data") or {}
        # The polling fallback finds a PORTAL reading on its own, which would
        # hide whether the app wakes on the right signal: require event-driven.
        if not facts.get("monitor_up") or facts.get("monitor_path") != "event-driven":
            fail(f"{name}.harness", "the app's monitor is not on the event-driven NM "
                 f"path (monitor_up={facts.get('monitor_up')}, "
                 f"path={facts.get('monitor_path')}); see app.log")
        else:
            ok(f"{name}.harness", "monitor path: event-driven")
        d = base / name
        if name == "offer":
            check_trigger_shape(d, facts, fail, ok)
            check_offer(d, facts, fail, ok)
        elif name == "no-vpn":
            _check_no_offer(name, d, facts, fail, ok, vpn=False, connectivity=2)
        else:
            _check_no_offer(name, d, facts, fail, ok, vpn=True, connectivity=4)
