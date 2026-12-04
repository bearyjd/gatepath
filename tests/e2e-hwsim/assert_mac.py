#!/usr/bin/env python3
"""Host-side MAC carry-through assertions for the hwsim harness.

A separate pass, like tests/e2e-docker/driver/assertions.py: run.sh reports its
own step results, and THIS script re-reads the artifacts it pulled and asserts
on them directly. A step can succeed (SetupCaptive returned a netns) without the
invariant holding (the portal now sees a different client MAC).

Evidence, per phase:
  before   host sysfs MAC of the client netdev + the AP's station list
  in-netns the in-netns MAC the runner recorded in its verdict, and every
           station MAC the AP saw while the session was up (poller output)
  after    host sysfs + NetworkManager HwAddress once NM re-activated the
           device, and the AP's station list

The gateway-side view is the AP's `iw station dump` (L2), because HTTP requests
at the mock portal carry no MAC. Profile matrix (NetworkManager
`802-11-wireless.cloned-mac-address`): default/preserve/stable/permanent must
keep one MAC end to end; random must change on the post-handoff reconnect AND
make the app's own handoff check (gatepath.mac_handoff) raise its warning.

Details never contain a MAC address. Exit 0 iff every check passed.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

PROFILES = ("default", "preserve", "stable", "permanent", "random")
_MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def _mac(value: object) -> Optional[str]:
    """Lower-cased MAC, or None for anything that is not one (fail closed)."""
    if isinstance(value, str) and _MAC_RE.fullmatch(value.strip().lower()):
        return value.strip().lower()
    return None


def _macs(values: object) -> set[str]:
    out: set[str] = set()
    for v in values if isinstance(values, (list, tuple, set)) else []:
        m = _mac(v)
        if m is not None:
            out.add(m)
    return out


def _handoff_warns(
    before: Optional[str], after: Optional[str], policy: Optional[str]
) -> bool:
    """Ask the app's own decision function, fed the policy the app's own NM
    read RECORDED (never the --profile string, which would only prove
    "random" == "random")."""
    from gatepath.mac_handoff import MacSnapshot, evaluate_handoff  # noqa: PLC0415

    return evaluate_handoff(
        MacSnapshot(before, policy), MacSnapshot(after, policy)
    ).should_warn


def evaluate(
    profile: str, before: dict, netns_mac: object, during: list, after: dict
) -> list[Check]:
    if profile not in PROFILES:
        raise ValueError(f"unknown profile {profile!r}; expected one of {PROFILES}")
    b_mac = _mac(before.get("host_mac"))
    a_mac = _mac(after.get("host_mac"))
    n_mac = _mac(netns_mac)
    during_set = _macs(during)
    checks: list[Check] = []
    recorded = before.get("policy")
    expected_policy = None if profile == "default" else profile

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append(Check(name, bool(ok), detail))

    add(
        "recorded_policy_matches_profile",
        "policy" in before and recorded == expected_policy,
        "the app's own NetworkManager policy read (recorded before SetupCaptive) "
        f"returned the {'unset' if expected_policy is None else repr(expected_policy)} "
        "policy this profile configures",
    )
    add("before_mac_readable", b_mac is not None, "pre-move host MAC is a valid MAC")
    add(
        "gateway_saw_mac_before",
        b_mac is not None and b_mac in _macs(before.get("ap_stations")),
        "AP station list contains the pre-move MAC",
    )
    add(
        "mac_equal_in_netns",
        b_mac is not None and n_mac is not None and n_mac == b_mac,
        "MAC inside the netns equals the pre-move MAC",
    )
    add(
        "gateway_saw_one_identity_in_netns",
        b_mac is not None and bool(during_set) and during_set <= {b_mac},
        "every station MAC the AP saw during the session is the pre-move MAC "
        "(and at least one was seen)",
    )
    add("after_mac_readable", a_mac is not None, "post-handoff host MAC is a valid MAC")
    add(
        "gateway_saw_mac_after",
        a_mac is not None and a_mac in _macs(after.get("ap_stations")),
        "AP station list contains the post-handoff MAC",
    )
    nm_mac = _mac(after.get("nm_hwaddr"))
    add(
        "nm_agrees_with_kernel_after",
        nm_mac is not None and nm_mac == a_mac,
        "NetworkManager HwAddress equals the kernel address after handoff",
    )

    add(
        "reconnect_was_autonomous",
        not after.get("assisted"),
        "NetworkManager re-activated the device without the harness's "
        "`nmcli connection up` assist",
    )

    changed = b_mac is not None and a_mac is not None and b_mac != a_mac
    if profile == "random":
        add(
            "random_changes_on_handoff",
            changed,
            "random profile: the post-handoff reconnect picked a new MAC",
        )
        add(
            "handoff_warning",
            _handoff_warns(b_mac, a_mac, recorded),
            "random profile: the app's handoff check raises its UI warning",
        )
    else:
        add(
            "mac_equal_after_handoff",
            b_mac is not None and a_mac is not None and not changed,
            f"{profile} profile: MAC after handoff equals the pre-move MAC",
        )
        add(
            "no_handoff_warning",
            not _handoff_warns(b_mac, a_mac, recorded),
            f"{profile} profile: the app raises no warning",
        )
    return checks


def _read_json(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--profile", required=True, choices=PROFILES)
    ap.add_argument("--before", required=True, help="mac-before.json")
    ap.add_argument("--verdict", required=True, help="runner verdict JSON (netns_mac)")
    ap.add_argument("--during", required=True, help="one station MAC per line")
    ap.add_argument("--after", required=True, help="mac-after.json")
    args = ap.parse_args(argv)

    try:
        before = _read_json(args.before)
        after = _read_json(args.after)
        verdict = _read_json(args.verdict)
        during = Path(args.during).read_text(encoding="utf-8").split()
    except (OSError, ValueError) as exc:
        print(f"FAIL artifacts_readable: {type(exc).__name__}", file=sys.stderr)
        return 1

    checks = evaluate(args.profile, before, verdict.get("netns_mac"), during, after)
    for c in checks:
        print(f"{'PASS' if c.ok else 'FAIL'} {c.name}: {c.detail}")
    return 0 if all(c.ok for c in checks) else 1


if __name__ == "__main__":
    # Make the app's own decision function importable when run from run.sh.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "desktop"))
    sys.exit(main())
