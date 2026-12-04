"""Tests for gatepath.mac_pin_journal (crash journal for in-memory pins)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from gatepath.mac_pin_journal import (
    Journal,
    JournalEntry,
    journal_path,
    load_journal,
    new_entry,
    read_boot_id,
    save_journal,
    value_matches,
)

MAC = "02:00:5e:10:00:01"
UUID_A = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
UUID_B = "3f2504e0-4f89-41d3-9a0c-0305e82c3302"
BOOT = "c0ffee00-1111-4222-8333-444455556666"


def _entry(uuid: str = UUID_A, mac: str = MAC, boot: str = BOOT) -> JournalEntry:
    return new_entry(uuid, boot, mac, "random", now=1_700_000_000.0)


def test_value_matches_only_the_pinned_value() -> None:
    entry = _entry()
    assert value_matches(entry, MAC)
    assert value_matches(entry, MAC.upper())
    assert not value_matches(entry, "02:00:5e:10:00:02")
    assert not value_matches(entry, "random")
    assert not value_matches(entry, None)


def test_salt_differs_per_entry() -> None:
    a, b = _entry(), _entry()
    assert a.salt != b.salt
    assert a.value_hash != b.value_hash


def test_entry_repr_has_no_raw_mac() -> None:
    assert MAC not in repr(_entry())


def test_journal_is_immutable_and_updates_return_new_objects() -> None:
    empty = Journal()
    one = empty.with_entry(_entry())
    assert empty.entries == ()
    assert len(one.entries) == 1
    replaced = one.with_entry(_entry())
    assert len(replaced.entries) == 1
    two = replaced.with_entry(_entry(UUID_B))
    assert len(two.entries) == 2
    assert two.without(UUID_A).entries[0].profile_uuid == UUID_B
    assert len(two.entries) == 2


def test_round_trip_mode_0600_and_no_raw_mac_in_file(tmp_path: Path) -> None:
    path = tmp_path / "state" / "gatepath" / "mac-pins.json"
    journal = Journal().with_entry(_entry()).with_entry(_entry(UUID_B))
    save_journal(journal, path)
    assert load_journal(path) == journal
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    data = path.read_bytes().lower()
    bare = MAC.replace(":", "")
    for form in (MAC, MAC.replace(":", "-"), bare):
        assert form.encode() not in data
    # Also not hex-encoded as bytes in any other common way.
    assert bytes.fromhex(bare) not in path.read_bytes()


def test_missing_file_is_empty(tmp_path: Path) -> None:
    assert load_journal(tmp_path / "none.json") == Journal()


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{",
        b"[]",
        b'{"version": 1}',
        b'{"version": 2, "entries": []}',
        b'{"version": 1, "entries": {}}',
        b"\xff\xfe",
    ],
)
def test_corrupt_file_is_empty_and_logged(
    tmp_path: Path, content: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "j.json"
    path.write_bytes(content)
    assert load_journal(path) == Journal()
    assert caplog.records, "corruption must be logged"


def _valid_raw() -> dict:
    entry = _entry()
    return {
        "profile_uuid": entry.profile_uuid,
        "boot_id": entry.boot_id,
        "salt": entry.salt,
        "value_hash": entry.value_hash,
        "original_policy": entry.original_policy,
        "created_at": entry.created_at,
    }


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("profile_uuid", "not-a-uuid"),
        ("profile_uuid", 5),
        ("boot_id", "../../etc"),
        ("salt", "zz"),
        ("value_hash", "00"),
        ("value_hash", MAC),
        ("original_policy", "02:00:5e:10:00:01"),
        ("original_policy", "preserve"),
        ("created_at", "yesterday"),
        ("created_at", True),
    ],
)
def test_invalid_entries_are_skipped(tmp_path: Path, key: str, bad: object) -> None:
    good = _valid_raw()
    broken = dict(good, profile_uuid=UUID_B, **{key: bad}) if key != "profile_uuid" else dict(good, **{key: bad})
    path = tmp_path / "j.json"
    path.write_text(json.dumps({"version": 1, "entries": [good, broken]}))
    loaded = load_journal(path)
    assert [e.profile_uuid for e in loaded.entries] == [UUID_A]


def test_unset_original_policy_round_trips(tmp_path: Path) -> None:
    entry = new_entry(UUID_A, BOOT, MAC, None, now=1.0)
    path = tmp_path / "j.json"
    save_journal(Journal().with_entry(entry), path)
    assert load_journal(path).entries[0].original_policy is None


def test_new_entry_rejects_non_mac_and_bad_policy() -> None:
    with pytest.raises(ValueError):
        new_entry(UUID_A, BOOT, "random", "random", now=1.0)
    with pytest.raises(ValueError):
        new_entry(UUID_A, BOOT, MAC, "preserve", now=1.0)
    with pytest.raises(ValueError):
        new_entry("nope", BOOT, MAC, "random", now=1.0)


def test_read_boot_id(tmp_path: Path) -> None:
    path = tmp_path / "boot_id"
    path.write_text(BOOT + "\n")
    assert read_boot_id(path) == BOOT
    path.write_text("garbage\n")
    assert read_boot_id(path) is None
    assert read_boot_id(tmp_path / "missing") is None


def test_journal_path_uses_xdg_state_home(tmp_path: Path) -> None:
    assert journal_path({"XDG_STATE_HOME": str(tmp_path)}) == tmp_path / "gatepath" / "mac-pins.json"
    assert journal_path({"HOME": str(tmp_path), "XDG_STATE_HOME": "rel"}) == (
        tmp_path / ".local" / "state" / "gatepath" / "mac-pins.json"
    )
