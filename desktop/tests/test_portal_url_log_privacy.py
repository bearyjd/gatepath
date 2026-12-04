"""A portal URL (and a URL loaded by a portal page) often carries the client's
MAC, IP or a session token in its path or query: no log record at INFO or
above may contain one; only scheme and host, with the full URL at DEBUG.

Two layers: behaviour tests for the launcher (probe and NM-trigger paths), and
a source guard over every ``logger.<info|warning|error|exception>`` call in
``gatepath`` so a new call cannot reintroduce it unnoticed.
"""

from __future__ import annotations

import ast
import logging
import pathlib

import pytest

from gatepath import portal_launcher
from gatepath.nm_retrigger_gate import NMTriggered
from gatepath.portal_launcher import PortalLauncher

URL = "http://portal.example/login?mac=02:00:5e:00:00:01&ip=10.9.8.7&token=s3cr3t"
_SECRETS = ("mac=", "10.9.8.7", "s3cr3t", "/login")


def _launcher() -> PortalLauncher:
    return PortalLauncher(
        lambda *a, **k: None,
        lambda: False,
        detect_vpn=lambda: [],
        dispatch=lambda fn: fn(),
    )


def _assert_private(caplog) -> None:  # type: ignore[no-untyped-def]
    loud = [r for r in caplog.records if r.levelno >= logging.INFO]
    assert loud, "the failure path logged nothing at INFO or above"
    for record in loud:
        text = record.getMessage() + (record.exc_text or "")
        for secret in _SECRETS:
            assert secret not in text, (secret, text)
    assert any("portal.example" in r.getMessage() for r in loud)


@pytest.mark.parametrize("nm", [False, True], ids=["probe", "nm-trigger"])
def test_session_build_failure_logs_only_the_host(caplog, monkeypatch, nm) -> None:
    monkeypatch.setattr(portal_launcher, "build_detected_session", lambda *a, **k: None)
    launcher = _launcher()

    with caplog.at_level(logging.DEBUG, logger="gatepath"):
        if nm:
            launcher.on_nm_detected(NMTriggered(URL, 1, "wlp-synth0"))
        else:
            launcher.on_detected(URL)

    _assert_private(caplog)


@pytest.mark.parametrize("nm", [False, True], ids=["probe", "nm-trigger"])
def test_detection_exception_logs_only_the_host(caplog, monkeypatch, nm) -> None:
    def boom(*_a, **_k):  # type: ignore[no-untyped-def]
        raise RuntimeError("session store broke")

    monkeypatch.setattr(portal_launcher, "build_detected_session", boom)
    launcher = _launcher()

    with caplog.at_level(logging.DEBUG, logger="gatepath"):
        if nm:
            launcher.on_nm_detected(NMTriggered(URL, 1, "wlp-synth0"))
        else:
            launcher.on_detected(URL)

    _assert_private(caplog)


# ── source guard ────────────────────────────────────────────────────────

_PACKAGE = pathlib.Path(__file__).resolve().parents[1] / "gatepath"
_LOUD = {"info", "warning", "error", "exception", "critical"}
_URLISH = ("url", "uri", "redirect", "location")


def _raw_url_args(call: ast.Call) -> list[str]:
    """Names (or attributes) passed straight through that look like a URL."""
    found = []
    for arg in call.args[1:]:
        name = arg.id if isinstance(arg, ast.Name) else arg.attr if isinstance(arg, ast.Attribute) else None
        if name and any(part in name.lower() for part in _URLISH):
            found.append(name)
    return found


def test_no_loud_log_call_passes_a_raw_url() -> None:
    offenders = []
    for path in sorted(_PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _LOUD
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in ("logger", "log", "_log", "logging")
            ):
                for name in _raw_url_args(node):
                    offenders.append(f"{path.name}:{node.lineno} {name}")
    assert offenders == []
