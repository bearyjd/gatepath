#!/usr/bin/env python3
"""Record the MAC policy the APP's own NetworkManager read returns.

Run by run.sh before SetupCaptive, with the same module the app uses
(`gatepath.mac_handoff`, not a re-implementation), so assert_mac.py can check
the real read against the profile the harness configured. Prints
`{"policy": <keyword|"explicit"|null>}` on success. Exits non-zero WITHOUT
printing a policy if NetworkManager is unreachable or the device is not
activated: `take_snapshot` alone cannot tell "unset" from "read failed", and
the `default` profile expects null.

argv: <interface>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "desktop"))


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: record_policy.py <interface>", file=sys.stderr)
        return 2
    from gatepath.mac_handoff import NMDeviceMacSource, take_snapshot  # noqa: PLC0415

    source = NMDeviceMacSource()
    try:
        activated = source.is_activated(sys.argv[1])
    except Exception as exc:  # noqa: BLE001
        print(f"NM unreachable: {type(exc).__name__}", file=sys.stderr)
        return 1
    if not activated:
        print("device not activated; policy read would be meaningless", file=sys.stderr)
        return 1
    print(json.dumps({"policy": take_snapshot(source, sys.argv[1]).policy}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
