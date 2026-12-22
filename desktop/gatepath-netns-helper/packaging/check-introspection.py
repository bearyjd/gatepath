#!/usr/bin/env python3
"""Compare a live D-Bus introspection with the shared helper contract.

Usage: check-introspection.py <contract.json> < introspect.json

stdin is the output of ``busctl --json=short call … Introspect``. Exits
non-zero, listing every difference, unless the contract's interface exposes
exactly the methods and signals in the contract, with the same signatures.
"""

from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET


def _signature(element: ET.Element, direction: str) -> list[str]:
    # A method <arg> without a direction is an input (D-Bus specification).
    return [
        arg.get("type", "")
        for arg in element.findall("arg")
        if arg.get("direction", "in") == direction
    ]


def differences(contract: dict, xml: str) -> list[str]:
    """Return one line per mismatch; an empty list means the two agree."""
    name = contract["interface"]
    interface = ET.fromstring(xml).find(f"interface[@name='{name}']")
    if interface is None:
        return [f"interface {name} is not exposed"]

    want = {
        f"method {m}": (spec["in"], [spec["out"]] if spec["out"] else [])
        for m, spec in contract["methods"].items()
    }
    want.update(
        {f"signal {s}": (spec["args"], []) for s, spec in contract["signals"].items()}
    )
    got = {
        f"method {m.get('name')}": (_signature(m, "in"), _signature(m, "out"))
        for m in interface.findall("method")
    }
    got.update(
        {
            f"signal {s.get('name')}": ([a.get("type", "") for a in s.findall("arg")], [])
            for s in interface.findall("signal")
        }
    )
    got.update({f"property {p.get('name')}": None for p in interface.findall("property")})

    return [
        f"{member}: contract (in, out)={want.get(member)}, helper={got.get(member)}"
        for member in sorted(want.keys() | got.keys())
        if member not in want or member not in got or want[member] != got[member]
    ]


def main() -> int:
    with open(sys.argv[1], encoding="utf-8") as handle:
        contract = json.load(handle)
    found = differences(contract, json.load(sys.stdin)["data"][0])
    for line in found:
        print(f"contract mismatch: {line}", file=sys.stderr)
    if not found:
        print(f"  contract {contract['interface']} matches")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
