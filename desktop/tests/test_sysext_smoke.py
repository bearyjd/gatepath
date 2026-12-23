"""Headless guards for the CI-only sysext smoke test.

The smoke test itself merges an image into ``/usr``, so it is never run here.
These tests cover the parts that can drift without it noticing: the contract
comparison, and the agreement between the script and the documented commands.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_PACKAGING = _ROOT / "desktop/gatepath-netns-helper/packaging"

_spec = importlib.util.spec_from_file_location(
    "check_introspection", _PACKAGING / "check-introspection.py"
)
check_introspection = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_introspection)

_CONTRACT = json.loads(
    (_ROOT / "docs/netns_helper_dbus_contract.json").read_text(encoding="utf-8")
)


def _arg(code: str, direction: str | None = None) -> str:
    attr = f' direction="{direction}"' if direction else ""
    return f'<arg type="{code}"{attr}/>'


def _xml() -> str:
    """Introspection XML of a helper that matches the contract exactly."""
    members = []
    for name, spec in _CONTRACT["methods"].items():
        args = "".join(_arg(c, "in") for c in spec["in"])
        args += _arg(spec["out"], "out") if spec["out"] else ""
        members.append(f'<method name="{name}">{args}</method>')
    for name, spec in _CONTRACT["signals"].items():
        args = "".join(_arg(c) for c in spec["args"])
        members.append(f'<signal name="{name}">{args}</signal>')
    return (
        f'<node><interface name="{_CONTRACT["interface"]}">'
        f'{"".join(members)}</interface></node>'
    )


def test_matching_introspection_has_no_differences() -> None:
    assert check_introspection.differences(_CONTRACT, _xml()) == []


@pytest.mark.parametrize(
    ("old", "new", "member"),
    [
        ('name="TeardownCaptive"', 'name="Teardown"', "method TeardownCaptive"),
        ('type="u" direction="out"', 'type="i" direction="out"', "method LaunchPortal"),
        (
            '<method name="TeardownCaptive">',
            '<method name="TeardownCaptive"><arg type="s" direction="in"/>',
            "method TeardownCaptive",
        ),
        (
            "</interface>",
            '<method name="Extra"/></interface>',
            "method Extra",
        ),
        (
            "</interface>",
            '<property name="Secret" type="s"/></interface>',
            "property Secret",
        ),
        (
            'name="PortalSubprocessExited"',
            'name="Exited"',
            "signal PortalSubprocessExited",
        ),
    ],
)
def test_drift_is_reported(old: str, new: str, member: str) -> None:
    xml = _xml()
    assert old in xml
    found = check_introspection.differences(_CONTRACT, xml.replace(old, new, 1))
    assert any(line.startswith(f"{member}:") for line in found), found


def test_missing_interface_is_reported() -> None:
    found = check_introspection.differences(_CONTRACT, "<node/>")
    assert found == [f"interface {_CONTRACT['interface']} is not exposed"]


def _documented_commands() -> list[str]:
    """Commands in the install and removal blocks of deployment doc section 6."""
    doc = (_ROOT / "docs/DESKTOP_NETNS_DEPLOYMENT.md").read_text(encoding="utf-8")
    install = doc.split("### Install (on the target box, as root)", 1)[1]
    blocks = re.findall(r"^```bash\n(.*?)^```", install, re.M | re.S)
    assert len(blocks) >= 2, "expected an install block and a removal block"
    lines = (line.split("#", 1)[0].strip() for block in blocks[:2] for line in block.splitlines())
    return [line for line in lines if line]


def test_smoke_script_runs_the_documented_commands_in_order() -> None:
    script = (_PACKAGING / "smoke-sysext.sh").read_text(encoding="utf-8")
    # Only the happy path counts: the exit trap repeats some of these commands.
    body = script.split("\ntrap on_exit EXIT\n", 1)[1]
    remaining = iter(line.strip() for line in body.splitlines())
    commands = _documented_commands()
    assert "systemd-sysext merge" in commands
    for command in commands:
        assert command in remaining, f"smoke-sysext.sh does not run, in order: {command!r}"
