"""Guard: the Stage 2 NetworkManager MAC-pin code is UNREACHABLE from the app.

Until the real-NM / real-hardware gates in ``docs/BLOCKERS.md`` are met, no
other ``gatepath`` module may import, name or construct any Stage 2 module,
and nothing may read the opt-in settings. Wiring any of it in must fail this
test and be a deliberate, reviewed change.

Two layers:

* an AST scan of EVERY ``gatepath/**/*.py`` outside the Stage 2 set (by
  relative path): imports at any level (including inside functions), str and
  bytes literals, identifiers, and any ``import_module`` / ``__import__`` /
  ``find_spec`` call whose target is not a plain literal. Only docstrings
  (and comments, which the AST drops) may mention the names. Not caught: a
  ``getattr`` on an already-imported module with a computed name;
* a runtime check that importing every other module leaves every Stage 2
  module out of ``sys.modules`` (only a missing ``gi``/``dasbus`` is
  tolerated, so gi-free modules must import);
* the packaging entry points name no Stage 2 module.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from gatepath.app_settings import AppSettings

_DESKTOP = Path(__file__).resolve().parent.parent
_PKG = _DESKTOP / "gatepath"

STAGE2_MODULES = frozenset({
    "nm_profile_pin",
    "nm_gio_transport",
    "nm_pin_errors",
    "nm_pin_results",
    "mac_pin_clock",
    "mac_pin_session",
    "mac_pin_recovery",
    "mac_pin_journal",
    "mac_pin_journal_write",
    "mac_pin_policy",
    "app_settings",
})
STAGE2_PATHS = frozenset(f"{m}.py" for m in STAGE2_MODULES)
_DYNAMIC_IMPORTERS = frozenset({"import_module", "__import__", "find_spec"})
_FORBIDDEN = STAGE2_MODULES | {
    "NMProfilePinner",
    "GioNMTransport",
    "AppSettings",
    "mac_pin_enabled",
    "mac_pin_allow_unset_policy",
}


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def _hits_in_text(text: str) -> set[str]:
    return {name for name in _FORBIDDEN if name in text}


def _node_texts(node: ast.AST, docstrings: set[int]) -> list[str]:
    if isinstance(node, ast.Import):
        return [a.name for a in node.names] + [a.asname or "" for a in node.names]
    if isinstance(node, ast.ImportFrom):
        return [node.module or ""] + [a.name for a in node.names] + [a.asname or "" for a in node.names]
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
        return [node.value]
    if isinstance(node, ast.Constant) and isinstance(node.value, bytes):
        return [node.value.decode("latin-1")]
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        return [node.attr]
    if isinstance(node, ast.keyword):
        return [node.arg or ""]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    return []


def _is_dynamic_import(node: ast.AST) -> bool:
    """A call to import_module / __import__ / find_spec whose module name is
    not a plain string literal (so the scan could not see what it loads)."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
    if name not in _DYNAMIC_IMPORTERS:
        return False
    first = node.args[0] if node.args else None
    return not (isinstance(first, ast.Constant) and isinstance(first.value, str))


def forbidden_references(source: str) -> set[str]:
    """Every Stage 2 name the source references outside docstrings/comments,
    plus ``<dynamic import>`` for an import whose target is computed."""
    tree = ast.parse(source)
    docstrings = _docstring_nodes(tree)
    hits: set[str] = set()
    for node in ast.walk(tree):
        for text in _node_texts(node, docstrings):
            hits |= _hits_in_text(text)
        if _is_dynamic_import(node):
            hits.add("<dynamic import>")
    return hits


def _scanned_files() -> list[Path]:
    return sorted(
        p for p in _PKG.rglob("*.py") if p.relative_to(_PKG).as_posix() not in STAGE2_PATHS
    )


# ── the scanner itself ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "source",
    [
        "import gatepath.nm_profile_pin\n",
        "from gatepath import mac_pin_session\n",
        "from .mac_pin_recovery import recover\n",
        "def f():\n    from gatepath.nm_gio_transport import GioNMTransport\n",
        "import importlib\nm = importlib.import_module('gatepath.mac_pin_journal')\n",
        "m = __import__('gatepath.mac_pin_policy')\n",
        "x = getattr(settings, 'mac_pin_enabled')\n",
        "x = settings.mac_pin_allow_unset_policy\n",
        "x = AppSettings()\n",
        "def f(**kw):\n    return g(mac_pin_enabled=True)\n",
        "name = 'gatepath.' + 'app_settings'\n",
        "m = importlib.import_module(b'gatepath.nm_profile_pin'.decode())\n",
        "m = importlib.import_module('gatepath.nm_profile' + '_pin')\n",
        "m = __import__(name)\n",
        "spec = importlib.util.find_spec(name)\n",
        "m = import_module(f'gatepath.{x}')\n",
    ],
)
def test_scanner_catches(source: str) -> None:
    assert forbidden_references(source)


@pytest.mark.parametrize(
    "source",
    [
        '"""Mentions nm_profile_pin in the module docstring only."""\n',
        "def f():\n    '''See mac_pin_session.'''\n    return 1\n",
        "# import gatepath.nm_profile_pin\nx = 1\n",
        "from gatepath.mac_handoff import take_snapshot\n",
    ],
)
def test_scanner_allows_docstrings_comments_and_other_modules(source: str) -> None:
    assert forbidden_references(source) == set()


# ── the guard ──────────────────────────────────────────────────────────────


def test_scan_covers_the_whole_package() -> None:
    names = {p.relative_to(_PKG).as_posix() for p in _scanned_files()}
    for expected in ("app.py", "window.py", "session_controller.py", "desktop_isolation.py",
                     "mac_handoff.py", "portal_monitor.py", "ui/diagnosis_panel.py"):
        assert expected in names
    assert any(n.startswith("diag/") for n in names)
    assert not names & STAGE2_PATHS


def test_no_other_module_references_stage2() -> None:
    hits = {
        p.relative_to(_DESKTOP).as_posix(): sorted(forbidden_references(p.read_text(encoding="utf-8")))
        for p in _scanned_files()
    }
    assert {k: v for k, v in hits.items() if v} == {}


def test_importing_every_other_module_never_loads_stage2() -> None:
    modules = [
        "gatepath." + ".".join(p.relative_to(_PKG).with_suffix("").parts)
        for p in _scanned_files()
    ]
    code = (
        "import importlib, sys\n"
        f"for m in {modules!r}:\n"
        "    try:\n        importlib.import_module(m.removesuffix('.__init__'))\n"
        "    except ImportError as exc:\n"
        "        if not (exc.name or '').split('.')[0] in ('gi', 'dasbus'):\n            raise\n"
        f"bad = sorted(m for m in sys.modules if m.rpartition('.')[2] in {sorted(STAGE2_MODULES)!r})\n"
        "print(bad); sys.exit(1 if bad else 0)\n"
    )
    env = {"PYTHONPATH": f"{_DESKTOP}:{_DESKTOP.parent}", "PATH": "/usr/bin:/bin"}
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60, env=env)
    assert result.returncode == 0, result.stdout.decode() + result.stderr.decode()


def test_setting_defaults_off() -> None:
    assert AppSettings().mac_pin_enabled is False
    assert AppSettings().mac_pin_allow_unset_policy is False


def test_packaging_entry_points_name_no_stage2_module() -> None:
    for path in (_DESKTOP / "pyproject.toml", _DESKTOP / "com.ventouxlabs.Gatepath.yml"):
        text = path.read_text(encoding="utf-8")
        assert _hits_in_text(text) == set(), path.name


def test_stage2_exclusion_is_by_relative_path() -> None:
    assert STAGE2_PATHS == {f"{m}.py" for m in STAGE2_MODULES}


# ── logging and polkit rules for the Stage 2 modules ───────────────────────

_STAGE2_SOURCES = sorted(_PKG / p for p in STAGE2_PATHS) + [_PKG / "private_file.py"]
_LOG_METHODS = frozenset({"debug", "info", "warning", "error", "exception", "critical", "log"})


def _logged_exception_names(tree: ast.AST) -> list[int]:
    handler_names = {
        node.name for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler) and node.name
    }
    lines = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _LOG_METHODS
        ):
            args = list(node.args) + [k.value for k in node.keywords]
            if any(isinstance(a, ast.Name) and a.id in handler_names for a in args):
                lines.append(node.lineno)
    return lines


def test_stage2_never_logs_an_exception_object() -> None:
    offenders = {
        p.name: _logged_exception_names(ast.parse(p.read_text()))
        for p in _STAGE2_SOURCES
    }
    assert {k: v for k, v in offenders.items() if v} == {}


def test_the_log_guard_catches_a_logged_exception() -> None:
    src = "try:\n    pass\nexcept Exception as exc:\n    logger.warning('x %s', exc)\n"
    assert _logged_exception_names(ast.parse(src)) == [4]


def test_stage2_never_asks_for_interactive_authorization() -> None:
    for p in _STAGE2_SOURCES:
        assert "ALLOW_INTERACTIVE_AUTHORIZATION" not in p.read_text(), p.name
