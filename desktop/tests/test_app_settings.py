"""Tests for gatepath.app_settings (tiny validated JSON settings file)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from gatepath.app_settings import (
    AppSettings,
    load_settings,
    save_settings,
    settings_path,
)


def test_defaults_are_off() -> None:
    s = AppSettings()
    assert s.mac_pin_enabled is False
    assert s.mac_pin_allow_unset_policy is False


def test_missing_file_gives_defaults(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "nope.json") == AppSettings()


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{not json",
        b"[]",
        b"null",
        b'"string"',
        b'{"mac_pin_enabled": "yes"}',
        b'{"mac_pin_enabled": 1}',
        b"\xff\xfe\x00",
    ],
)
def test_corrupt_or_wrong_typed_file_gives_defaults(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "settings.json"
    path.write_bytes(content)
    assert load_settings(path) == AppSettings()


def test_wrong_type_for_one_key_keeps_the_other(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"mac_pin_enabled": True, "mac_pin_allow_unset_policy": "x"}))
    assert load_settings(path) == AppSettings(mac_pin_enabled=True)


def test_unknown_keys_ignored(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"mac_pin_enabled": True, "evil": [1, 2], "x": None}))
    assert load_settings(path) == AppSettings(mac_pin_enabled=True)


def test_round_trip_and_mode_0600(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "settings.json"
    wanted = AppSettings(mac_pin_enabled=True, mac_pin_allow_unset_policy=True)
    save_settings(wanted, path)
    assert load_settings(path) == wanted
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert not list(path.parent.glob("*.tmp"))


def test_settings_is_immutable() -> None:
    s = AppSettings()
    with pytest.raises(Exception):
        s.mac_pin_enabled = True  # type: ignore[misc]


def test_settings_path_uses_xdg_config_home(tmp_path: Path) -> None:
    assert settings_path({"XDG_CONFIG_HOME": str(tmp_path)}) == tmp_path / "gatepath" / "settings.json"


def test_settings_path_falls_back_to_home(tmp_path: Path) -> None:
    got = settings_path({"HOME": str(tmp_path)})
    assert got == tmp_path / ".config" / "gatepath" / "settings.json"


def test_settings_path_ignores_relative_xdg(tmp_path: Path) -> None:
    got = settings_path({"XDG_CONFIG_HOME": "relative/dir", "HOME": str(tmp_path)})
    assert got == tmp_path / ".config" / "gatepath" / "settings.json"
