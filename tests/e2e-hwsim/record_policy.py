#!/usr/bin/env python3
"""Record the MAC policy the APP's own NetworkManager read returns.

Run by run.sh before SetupCaptive, with the same module the app uses
(`gatepath.mac_handoff`, not a re-implementation), so assert_mac.py can check
the real read against the profile the harness configured. Prints
`{"policy": <keyword|"explicit"|null>}` on success. Exits non-zero WITHOUT
printing a policy if NetworkManager is unreachable or the device is not
activated, or if the policy read ITSELF raises. `take_snapshot` swallows read
errors and returns None, which is indistinguishable from "unset"; the `default`
profile expects null, so a failed read would pass for it. The read is therefore
made directly, for every profile.

argv: <interface>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "desktop"))


def record(source: object, interface: str) -> "dict | None":
    """`{"policy": ...}` on a successful read (null = genuinely unset), else
    None. Never lets a failed read look like an unset policy."""
    try:
        if not source.is_activated(interface):  # type: ignore[attr-defined]
            print("device not activated; policy read would be meaningless", file=sys.stderr)
            return None
        return {"policy": source.cloned_mac_policy(interface)}  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001
        print(f"NM read failed: {type(exc).__name__}", file=sys.stderr)
        return None


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: record_policy.py <interface>", file=sys.stderr)
        return 2
    from gatepath.mac_handoff import NMDeviceMacSource  # noqa: PLC0415

    result = record(NMDeviceMacSource(), sys.argv[1])
    if result is None:
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
