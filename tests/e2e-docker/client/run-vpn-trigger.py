#!/usr/bin/env python3
"""vpn-trigger scenario driver — runs INSIDE gatepath-client as ROOT.

Exercises the desktop NM-PORTAL trigger (#234) against the REAL app
(`python -m gatepath`, run as `tester`) with the real Rust helper, the
container's own polkitd and the dbusmock NetworkManager. Root is needed only
for the substrate knobs (adding a VPN-named link, the blackhole route, the
mock's properties); the app and the AT-SPI clicker run as `tester`.

Substrate, the same for every phase:
  * `ip route add blackhole 172.30.0.2/32` — the captive gateway (DNS + HTTP)
    becomes unreachable from the host routes, as behind a full-tunnel VPN or
    kill switch, so the app's own HTTP probe finds no portal.
  * A VPN-named link (`tun0`, a veth whose peer name matches no VPN prefix)
    when the phase wants a VPN. vpn_detector matches on the name only; the
    link carries no traffic.
  * The mock NM (client/dbusmock_nm.py) advertises the manager's
    `StateChanged` like real NM, so the app takes its event-driven path (the
    report records `monitor_path`; the assertions require event-driven).
  * The trigger has the shape of a real capture (#238): the `offer` phase
    starts with the Wi-Fi device at Ip4Connectivity NONE(1), so the app's
    start-up check finds nothing, then the device alone goes PORTAL via
    `PropertiesChanged` on org.freedesktop.NetworkManager.Device while the
    manager stays silent (State 60, no `StateChanged`). An app that wakes only
    on the manager signal never re-checks, so it never offers. The negative
    phases set their reading before start-up and trigger in `manager` mode
    (device changes + manager `StateChanged`), so any wake-up path fires.
  * `dbus-monitor` records every NM signal per phase, with its sender, plus
    the current owner of org.freedesktop.NetworkManager.

Phases (each a fresh app process, so no gate state carries over):
  offer          tun0 + PORTAL(2) → consent banner; AT-SPI click on "Open";
                 on a veth the helper refuses (no phy80211).
  no-vpn         no tun0 + PORTAL(2) → no offer (VPN-gated).
  full-under-vpn tun0 + FULL(4)    → no offer.

This script records what it did and what it saw (per-phase artifacts under
/tmp/artifacts/vpn-trigger/<phase>/) and asserts NOTHING about the security
properties: driver/vpn_trigger_assertions.py does that host-side, from the
artifacts. Its rc reflects only whether the harness itself could run.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional


ART = Path("/tmp/artifacts/vpn-trigger")
REPORT_PATH = Path("/tmp/artifacts/scenario-report.json")
HELPER_AUDIT = Path("/var/lib/gatepath/helper-audit.jsonl")
APP_AUDIT = Path("/home/tester/.local/share/gatepath/audit.jsonl")
DBUSMOCK_LOG = Path(os.environ.get("GATEPATH_DBUSMOCK_LOG", "/tmp/dbusmock-nm.log"))
ATSPI_PROBE = "/opt/e2e/atspi_probe.py"
RUNTIME_DIR = Path("/run/user/1000")
GATEWAY = "172.30.0.2"
PROBE_URL = "http://connectivity-check.ubuntu.com/"
VPN_IFACE = "tun0"
VPN_PEER = "vpnpeer0"  # matches no vpn_detector prefix

NM_MOCK = "/opt/e2e/dbusmock_nm.py"
NM_CONNECTIVITY_PORTAL = 2
NM_CONNECTIVITY_FULL = 4
NM_CONNECTIVITY_NONE = 1

MONITOR_UP = re.compile(r"event-driven NM-signal path active|falling back to polling")
OFFER_SHOWN = "NM-triggered sign-in offer shown"
CLICK_RESOLVED = re.compile(r"NM-triggered portal not opened|helper engaged")
PROBE_RAN = re.compile(r"Probe (URL|OS|protocol) error|Probe HTTP error|Unexpected probe status")

PHASE_WAIT_SECONDS = 30.0
SETTLE_SECONDS = 4.0


def log(msg: str) -> None:
    print(f"[vpn-trigger] {time.strftime('%H:%M:%S')} {msg}", file=sys.stderr, flush=True)


def sh(*argv: str, check: bool = True) -> subprocess.CompletedProcess:
    res = subprocess.run(argv, check=False, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"{argv} rc={res.returncode}: {res.stderr.strip()[-1500:]}")
    return res


# ─── substrate knobs ────────────────────────────────────────────────────────


def set_vpn(present: bool) -> None:
    sh("ip", "link", "del", VPN_IFACE, check=False)
    if present:
        sh("ip", "link", "add", VPN_IFACE, "type", "veth", "peer", "name", VPN_PEER)


def set_nm_connectivity(value: int) -> None:
    sh("python3", NM_MOCK, "set", str(value))


def trigger_nm(value: int, signals: str) -> None:
    """device = manager silent (device PropertiesChanged only); manager = the
    same plus a manager StateChanged. See dbusmock_nm.py."""
    sh("python3", NM_MOCK, "trigger", str(value), "--signals", signals)


def nm_owner() -> str:
    return sh(
        "dbus-send", "--system", "--print-reply=literal", "--dest=org.freedesktop.DBus",
        "/org/freedesktop/DBus", "org.freedesktop.DBus.GetNameOwner",
        "string:org.freedesktop.NetworkManager", check=False,
    ).stdout.strip()


def start_dbus_monitor(path: Path) -> subprocess.Popen:
    return subprocess.Popen(
        ["dbus-monitor", "--system",
         "type='signal',sender='org.freedesktop.NetworkManager'"],
        stdout=path.open("w"), stderr=subprocess.STDOUT,
    )


# ─── app + session bus ──────────────────────────────────────────────────────


def tester_env(session_bus: str) -> dict[str, str]:
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": "/home/tester",
        "USER": "tester",
        "DISPLAY": os.environ.get("DISPLAY", ":99"),
        "GDK_BACKEND": "x11",
        "XDG_RUNTIME_DIR": str(RUNTIME_DIR),
        "DBUS_SESSION_BUS_ADDRESS": session_bus,
        "DBUS_SYSTEM_BUS_ADDRESS": "unix:path=/run/dbus/system_bus_socket",
        "PYTHONUNBUFFERED": "1",
    }


def start_session_bus() -> str:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    shutil.chown(RUNTIME_DIR, "tester", "tester")
    RUNTIME_DIR.chmod(0o700)
    out = sh(
        "runuser", "-u", "tester", "--", "env", f"XDG_RUNTIME_DIR={RUNTIME_DIR}",
        "dbus-daemon", "--session", "--fork", "--print-address=1",
    ).stdout
    return out.strip().splitlines()[0]


def stop_tester_processes() -> dict[str, Any]:
    """Stop everything this scenario started as tester: the session bus, the
    accessibility bus and registry it activated, any app or AT-SPI probe a
    harness error left behind. Records what was running and what survived."""
    before = sh("ps", "-u", "tester", "-o", "pid=,args=", check=False).stdout
    sh("pkill", "-TERM", "-u", "tester", check=False)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and sh("pgrep", "-u", "tester", check=False).stdout:
        time.sleep(0.2)
    sh("pkill", "-KILL", "-u", "tester", check=False)
    time.sleep(0.3)
    after = sh("ps", "-u", "tester", "-o", "pid=,args=", check=False).stdout
    (ART / "ps-tester-before-cleanup.txt").write_text(before)
    (ART / "ps-tester-after-cleanup.txt").write_text(after)
    return {
        "tester_processes_before": len(before.splitlines()),
        "tester_processes_after": len(after.splitlines()),
    }


def as_tester(env: dict[str, str], *argv: str) -> list[str]:
    return ["runuser", "-u", "tester", "--", "env", *(f"{k}={v}" for k, v in env.items()), *argv]


class App:
    def __init__(self, phase_dir: Path, env: dict[str, str]) -> None:
        self.log_path = phase_dir / "app.log"
        self._fh = self.log_path.open("w")
        self.proc = subprocess.Popen(
            as_tester(env, "python3", "-m", "gatepath", "--log-level", "INFO",
                      "--probe-url", PROBE_URL),
            stdout=self._fh, stderr=subprocess.STDOUT, start_new_session=True,
        )

    def text(self) -> str:
        return self.log_path.read_text(errors="replace")

    def wait_for(self, pattern: "re.Pattern[str] | str", timeout: float) -> bool:
        rx = re.compile(re.escape(pattern)) if isinstance(pattern, str) else pattern
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if rx.search(self.text()):
                return True
            if self.proc.poll() is not None:
                return bool(rx.search(self.text()))
            time.sleep(0.25)
        return False

    def stop(self) -> Optional[int]:
        alive = self.proc.poll() is None
        if alive:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
        self._fh.close()
        return None if alive else self.proc.returncode


# ─── evidence snapshots (raw; judged host-side) ─────────────────────────────


def snapshot(phase_dir: Path, tag: str, env: dict[str, str], app: App) -> None:
    if HELPER_AUDIT.exists():
        shutil.copyfile(HELPER_AUDIT, phase_dir / f"helper-audit-{tag}.jsonl")
    else:
        (phase_dir / f"helper-audit-{tag}.jsonl").write_text("")
    # Always written (empty when the app has no audit file), so the
    # assertions can tell "no session audited" from "snapshot never taken".
    (phase_dir / f"app-audit-{tag}.jsonl").write_text(
        APP_AUDIT.read_text() if APP_AUDIT.exists() else "")
    (phase_dir / f"ps-{tag}.txt").write_text(sh("ps", "-eo", "pid,user,args", check=False).stdout)
    shutil.copyfile(app.log_path, phase_dir / f"app-{tag}.log")
    out = phase_dir / f"atspi-{tag}.json"
    res = subprocess.run(
        as_tester(env, "python3", ATSPI_PROBE, "dump", "/tmp/atspi-out.json"),
        capture_output=True, text=True, timeout=30, check=False,
    )
    if Path("/tmp/atspi-out.json").exists():
        shutil.move("/tmp/atspi-out.json", out)
    else:
        out.write_text(json.dumps({"error": res.stderr[-2000:], "rc": res.returncode}))


def audit_line_count() -> int:
    return len(HELPER_AUDIT.read_text().splitlines()) if HELPER_AUDIT.exists() else 0


# ─── phases ─────────────────────────────────────────────────────────────────


def run_phase(name: str, *, vpn: bool, connectivity: int, click: bool,
              env: dict[str, str]) -> dict[str, Any]:
    """*connectivity* is the reading the trigger ends on. The offer phase
    starts at NONE and reaches it through device signals only."""
    phase_dir = ART / name
    phase_dir.mkdir(parents=True, exist_ok=True)
    initial = NM_CONNECTIVITY_NONE if click else connectivity
    signals = "device" if click else "manager"
    facts: dict[str, Any] = {"vpn": vpn, "ip4_connectivity": connectivity, "click": click,
                             "initial_ip4_connectivity": initial, "signals": signals}
    log(f"phase {name}: vpn={vpn} Ip4Connectivity={connectivity}")

    set_vpn(vpn)
    set_nm_connectivity(initial)
    facts["nm_owner"] = nm_owner()
    monitor = start_dbus_monitor(phase_dir / "dbus-monitor.log")
    facts["links"] = sh("ip", "-o", "link", "show", check=False).stdout
    mock_offset = DBUSMOCK_LOG.stat().st_size if DBUSMOCK_LOG.exists() else 0
    facts["helper_audit_lines_before"] = audit_line_count()

    app = App(phase_dir, env)
    facts["monitor_up"] = app.wait_for(MONITOR_UP, PHASE_WAIT_SECONDS)
    text = app.text()
    facts["monitor_path"] = (
        "event-driven" if "event-driven NM-signal path active" in text
        else "polling" if "falling back to polling" in text else "unknown"
    )
    # Let the start-up check finish first (it probes once; the probe fails
    # against the blackhole), so the trigger below is what decides.
    facts["startup_probe_ran"] = app.wait_for(PROBE_RAN, 10.0)
    time.sleep(2.0)
    facts["offer_before_trigger"] = OFFER_SHOWN in app.text()
    # Raw facts at the trigger moment, judged host-side: what the app logged
    # before it (byte offset into app.log) and the wall-clock time, which
    # dbusmock's call log and dbus-monitor also stamp (same container clock).
    facts["app_log_offset_at_trigger"] = app.log_path.stat().st_size
    facts["trigger_epoch"] = time.time()
    t_trigger = time.monotonic()
    trigger_nm(connectivity, signals)
    facts["triggered"] = True

    if click:
        facts["offer_seen"] = app.wait_for(OFFER_SHOWN, PHASE_WAIT_SECONDS)
        # Seconds from the device signal to the offer line (None if never):
        # judged host-side against the app's safety re-read interval.
        facts["offer_latency_s"] = (
            round(time.monotonic() - t_trigger, 2) if facts["offer_seen"] else None
        )
        time.sleep(SETTLE_SECONDS)  # anything that would engage without consent, now
        snapshot(phase_dir, "preclick", env, app)
        click_out = Path("/tmp/atspi-click.json")
        res = subprocess.run(
            as_tester(env, "python3", ATSPI_PROBE, "click", "Open", str(click_out)),
            capture_output=True, text=True, timeout=30, check=False,
        )
        facts["click_rc"] = res.returncode
        if click_out.exists():
            shutil.move(str(click_out), phase_dir / "atspi-click.json")
        else:
            (phase_dir / "atspi-click.json").write_text(
                json.dumps({"clicked": False, "error": res.stderr[-2000:]}))
        facts["click_resolved"] = app.wait_for(CLICK_RESOLVED, PHASE_WAIT_SECONDS)
        time.sleep(SETTLE_SECONDS)
        snapshot(phase_dir, "postclick", env, app)
    else:
        facts["probe_ran"] = app.wait_for(PROBE_RAN, PHASE_WAIT_SECONDS)
        # Give the (synchronous) VPN check + NM lookup time to finish and any
        # offer time to reach the window.
        time.sleep(SETTLE_SECONDS * 2)
        snapshot(phase_dir, "final", env, app)

    facts["app_exit_before_stop"] = app.stop()
    monitor.terminate()
    monitor.wait()
    if DBUSMOCK_LOG.exists():
        with DBUSMOCK_LOG.open("rb") as fh:
            fh.seek(mock_offset)
            (phase_dir / "dbusmock-nm.log").write_bytes(fh.read())
    else:
        (phase_dir / "dbusmock-nm.log").write_text("")
    set_vpn(False)
    return facts


PHASES = (
    ("offer", dict(vpn=True, connectivity=NM_CONNECTIVITY_PORTAL, click=True)),
    ("no-vpn", dict(vpn=False, connectivity=NM_CONNECTIVITY_PORTAL, click=False)),
    ("full-under-vpn", dict(vpn=True, connectivity=NM_CONNECTIVITY_FULL, click=False)),
)


def main() -> int:
    ART.mkdir(parents=True, exist_ok=True)
    steps: list[dict[str, Any]] = []
    rc = 0
    try:
        sh("ip", "route", "replace", "blackhole", f"{GATEWAY}/32")
        env = tester_env(start_session_bus())
        steps.append({"name": "substrate", "ok": True,
                      "data": {"routes": sh("ip", "-4", "route", "show").stdout}})
        only = os.environ.get("GATEPATH_VPN_TRIGGER_PHASES")
        for name, kwargs in PHASES:
            if only and name not in only.split(","):
                continue
            try:
                steps.append({"name": name, "ok": True,
                              "data": run_phase(name, env=env, **kwargs)})
            except Exception as exc:  # noqa: BLE001 — record and keep collecting
                log(f"phase {name} harness error: {exc!r}")
                steps.append({"name": name, "ok": False, "error": repr(exc)})
                rc = 1
    except Exception as exc:  # noqa: BLE001
        log(f"substrate setup failed: {exc!r}")
        steps.append({"name": "substrate", "ok": False, "error": repr(exc)})
        rc = 1
    finally:
        sh("ip", "route", "del", "blackhole", f"{GATEWAY}/32", check=False)
        set_vpn(False)
        cleanup = stop_tester_processes()
    REPORT_PATH.write_text(json.dumps(
        {"scenario": "vpn-trigger", "rc": rc, "steps": steps, "cleanup": cleanup},
        indent=2, default=str))
    log(f"report → {REPORT_PATH} (rc={rc})")
    return rc


def _exit_on_term(signum: int, _frame: object) -> None:
    # podman stop / compose teardown sends SIGTERM: unwind through main()'s
    # finally so the cleanup above still runs.
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _exit_on_term)
    sys.exit(main())
