#!/usr/bin/env python3
"""AT-SPI probe for the vpn-trigger scenario — runs as `tester` on the app's
session bus, so it sees the app's accessibility tree the way a screen reader
(or a user) would.

    atspi_probe.py dump  OUT.json          — every accessible node: role, name,
                                             SHOWING/VISIBLE states
    atspi_probe.py click LABEL OUT.json    — activate the SHOWING push button
                                             named LABEL via its AT-SPI action

Clicking through AT-SPI fires the button's real "clicked" signal: no hook in
the app is involved. It reports what it saw and did; it asserts nothing (the
host-side assertions pass reads the JSON).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Iterator

# Imported in main(), so the pure helpers below (click_outcome) can be unit
# tested on a host without the Atspi typelib.
Atspi: Any = None

_MAX_DEPTH = 60
_MAX_NODES = 5000


def _walk(node: Any, depth: int = 0) -> Iterator[Any]:
    if node is None or depth > _MAX_DEPTH:
        return
    yield node
    try:
        count = node.get_child_count()
    except Exception:  # noqa: BLE001 — a vanished node ends its branch
        return
    for i in range(count):
        try:
            child = node.get_child_at_index(i)
        except Exception:  # noqa: BLE001
            continue
        yield from _walk(child, depth + 1)


def _describe(node: Any) -> dict[str, Any]:
    try:
        states = node.get_state_set()
        showing = states.contains(Atspi.StateType.SHOWING)
        visible = states.contains(Atspi.StateType.VISIBLE)
    except Exception:  # noqa: BLE001
        showing = visible = None
    try:
        role = node.get_role_name()
    except Exception:  # noqa: BLE001
        role = None
    try:
        name = node.get_name()
    except Exception:  # noqa: BLE001
        name = None
    return {"role": role, "name": name, "showing": showing, "visible": visible}


def _nodes() -> list[tuple[Any, dict[str, Any]]]:
    desktop = Atspi.get_desktop(0)
    found: list[tuple[Any, dict[str, Any]]] = []
    for node in _walk(desktop):
        found.append((node, _describe(node)))
        if len(found) >= _MAX_NODES:
            break
    return found


def dump(out: Path) -> int:
    nodes = [d for _, d in _nodes()]
    out.write_text(json.dumps({"nodes": nodes}, indent=1))
    return 0


def click_outcome(actions: list[str], done: object) -> dict[str, Any]:
    """What a click attempt reports: ``clicked`` only if AT-SPI said the
    action ran (``do_action`` returned true), never just because a matching
    button was found."""
    return {"actions": actions, "done": bool(done), "clicked": bool(done)}


def click(label: str, out: Path) -> int:
    result: dict[str, Any] = {"label": label, "clicked": False}
    for node, desc in _nodes():
        if desc["name"] != label or not desc["showing"]:
            continue
        if desc["role"] not in ("push button", "button"):
            continue
        action = node.get_action_iface()
        if action is None:
            result["error"] = "matching button has no Action interface"
            continue
        names = [action.get_action_name(i) for i in range(action.get_n_actions())]
        index = names.index("click") if "click" in names else 0
        result.update(click_outcome(names, action.do_action(index)))
        break
    else:
        result.setdefault("error", f"no SHOWING button named {label!r}")
    out.write_text(json.dumps(result, indent=1))
    return 0 if result["clicked"] else 1


def main(argv: list[str]) -> int:
    global Atspi
    import gi  # noqa: PLC0415

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi as _Atspi  # noqa: PLC0415

    Atspi = _Atspi
    Atspi.init()
    if len(argv) == 3 and argv[1] == "dump":
        return dump(Path(argv[2]))
    if len(argv) == 4 and argv[1] == "click":
        return click(argv[2], Path(argv[3]))
    sys.stderr.write("usage: atspi_probe.py dump OUT | click LABEL OUT\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
