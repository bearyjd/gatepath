"""gatepath.private_file: 0600 regardless of the process umask."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from gatepath.app_settings import AppSettings, save_settings
from gatepath.mac_pin_journal import Journal, new_entry, save_journal
from gatepath.private_file import write_private_atomic


@pytest.fixture(params=[0o022, 0o000, 0o077])
def umask(request: pytest.FixtureRequest):
    old = os.umask(request.param)
    try:
        yield request.param
    finally:
        os.umask(old)


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_helper_is_0600_under_any_umask(tmp_path: Path, umask: int) -> None:
    path = tmp_path / "f.json"
    write_private_atomic(path, b"x")
    assert _mode(path) == 0o600
    write_private_atomic(path, b"y")  # replacing keeps it private
    assert _mode(path) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["f.json"]


def test_settings_file_is_0600_under_any_umask(tmp_path: Path, umask: int) -> None:
    path = tmp_path / "gatepath" / "settings.json"
    save_settings(AppSettings(mac_pin_enabled=True), path)
    assert _mode(path) == 0o600


def test_journal_file_is_0600_under_any_umask(tmp_path: Path, umask: int) -> None:
    path = tmp_path / "gatepath" / "mac-pins.json"
    entry = new_entry(
        "3f2504e0-4f89-41d3-9a0c-0305e82c3301",
        "c0ffee00-1111-4222-8333-444455556666",
        "02:00:5e:10:00:01",
        "random",
        now=1.0,
    )
    save_journal(Journal().with_entry(entry), path)
    assert _mode(path) == 0o600
