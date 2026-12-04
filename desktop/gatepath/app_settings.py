"""Tiny app settings file (``$XDG_CONFIG_HOME/gatepath/settings.json``).

There is no GSettings schema today. The file is read as untrusted input: a
missing, unreadable, corrupt or wrong-typed file gives the defaults, a key with
the wrong type falls back to its own default, and unknown keys are ignored.
Every setting defaults to OFF.

``mac_pin_enabled`` gates the opt-in Stage 2 NetworkManager in-memory MAC pin
(see ``docs/superpowers/plans/2026-12-04-desktop-mac-privacy.md``). Nothing in
the app reads it yet: the pin is not wired to the UI or startup.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Mapping

from gatepath.private_file import read_private_file, write_private_atomic

logger = logging.getLogger(__name__)

_APP_DIR = "gatepath"
_FILE_NAME = "settings.json"
_MAX_BYTES = 64 * 1024


@dataclass(frozen=True)
class AppSettings:
    mac_pin_enabled: bool = False
    mac_pin_allow_unset_policy: bool = False


def settings_path(environ: Mapping[str, str]) -> Path:
    """XDG config location. A relative ``XDG_CONFIG_HOME`` is ignored, as the
    XDG base-directory spec requires."""
    base = environ.get("XDG_CONFIG_HOME", "")
    if not base or not Path(base).is_absolute():
        base = str(Path(environ.get("HOME", "~")).expanduser() / ".config")
    return Path(base) / _APP_DIR / _FILE_NAME


def _parse(raw: object) -> AppSettings:
    if not isinstance(raw, dict):
        logger.warning("settings: top level is not an object; using defaults")
        return AppSettings()
    values = {}
    for spec in fields(AppSettings):
        value = raw.get(spec.name)
        if isinstance(value, bool):
            values[spec.name] = value
        elif value is not None:
            logger.warning("settings: %s has the wrong type; using default", spec.name)
    return AppSettings(**values)


def load_settings(path: Path) -> AppSettings:
    """Read and validate. Never raises; anything wrong gives defaults."""
    try:
        data = read_private_file(path, _MAX_BYTES, root=path.parent.parent)
    except OSError as exc:
        logger.warning("settings unreadable (%s); using defaults", type(exc).__name__)
        return AppSettings()
    if data is None:
        return AppSettings()
    if len(data) > _MAX_BYTES:
        logger.warning("settings file too large; using defaults")
        return AppSettings()
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        logger.warning("settings file is not valid JSON; using defaults")
        return AppSettings()
    return _parse(raw)


def save_settings(settings: AppSettings, path: Path) -> None:
    """Write atomically, mode 0600. Raises OSError on failure."""
    data = json.dumps(asdict(settings), sort_keys=True).encode("utf-8")
    write_private_atomic(path, data, root=path.parent.parent)  # <XDG base>/gatepath/<file>
