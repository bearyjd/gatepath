"""Guard: the Stage 2 NetworkManager MAC-pin writer is UNREACHABLE from the app.

Until the real-NM / real-hardware gates in ``docs/BLOCKERS.md`` are met, no
code path in the app or window may construct or call the writer, its
transport, recovery or session, and nothing in the UI may read the opt-in
setting. Wiring any of them in must fail this test and be a deliberate,
reviewed change.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from gatepath.app_settings import AppSettings

_DESKTOP = Path(__file__).resolve().parent.parent
_PKG = _DESKTOP / "gatepath"

_WRITER_MODULES = (
    "gatepath.nm_profile_pin",
    "gatepath.nm_gio_transport",
    "gatepath.mac_pin_recovery",
    "gatepath.mac_pin_session",
    "gatepath.mac_pin_journal",
)
_FORBIDDEN_NAMES = (
    "nm_profile_pin",
    "nm_gio_transport",
    "mac_pin_recovery",
    "mac_pin_session",
    "mac_pin_journal",
    "NMProfilePinner",
    "GioNMTransport",
    "Update2",
    "mac_pin_enabled",
    "mac_pin_allow_unset_policy",
    "app_settings",
)


def test_importing_app_does_not_import_the_writer() -> None:
    code = (
        "import sys, importlib; importlib.import_module('gatepath.app'); "
        f"bad = [m for m in {_WRITER_MODULES!r} if m in sys.modules]; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    env = {"PYTHONPATH": f"{_DESKTOP}:{_DESKTOP.parent}", "PATH": "/usr/bin:/bin"}
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=20, env=env)
    assert result.returncode == 0, result.stdout.decode() + result.stderr.decode()


def _sources_that_reach_the_ui() -> list[Path]:
    """app.py, window.py and the ui/ package (window.py needs gi to import, so
    a source scan is the guard that also covers it)."""
    return [_PKG / "app.py", _PKG / "window.py", _PKG / "__main__.py"] + sorted(
        (_PKG / "ui").rglob("*.py")
    )


def test_app_window_and_ui_never_name_the_writer_or_the_setting() -> None:
    hits = [
        f"{path.relative_to(_DESKTOP)}: {name}"
        for path in _sources_that_reach_the_ui()
        for name in _FORBIDDEN_NAMES
        if name in path.read_text(encoding="utf-8")
    ]
    assert hits == []


def test_setting_defaults_off() -> None:
    assert AppSettings().mac_pin_enabled is False
    assert AppSettings().mac_pin_allow_unset_policy is False
