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
from tests.pin_clock import clock_at

MAC = "02:00:5e:10:00:01"
UUID_A = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
UUID_B = "3f2504e0-4f89-41d3-9a0c-0305e82c3302"
BOOT = "c0ffee00-1111-4222-8333-444455556666"


def _entry(uuid: str = UUID_A, mac: str = MAC, boot: str = BOOT) -> JournalEntry:
    return new_entry(uuid, boot, mac, "random", clock=clock_at(1_700_000_000.0))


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
    two = one.with_entry(_entry(UUID_B))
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
        "created_boottime": entry.created_boottime,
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
    entry = new_entry(UUID_A, BOOT, MAC, None, clock=clock_at(1.0))
    path = tmp_path / "j.json"
    save_journal(Journal().with_entry(entry), path)
    assert load_journal(path).entries[0].original_policy is None


def test_new_entry_rejects_non_mac_and_bad_policy() -> None:
    with pytest.raises(ValueError):
        new_entry(UUID_A, BOOT, "random", "random", clock=clock_at(1.0))
    with pytest.raises(ValueError):
        new_entry(UUID_A, BOOT, MAC, "preserve", clock=clock_at(1.0))
    with pytest.raises(ValueError):
        new_entry("nope", BOOT, MAC, "random", clock=clock_at(1.0))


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


# ── entry cap and refusing to overwrite an unreadable journal ──────────────


def _over_cap_file(path: Path) -> list:
    from gatepath.mac_pin_journal import MAX_ENTRIES

    raw = _valid_raw()
    entries = [dict(raw, profile_uuid=f"3f2504e0-4f89-41d3-9a0c-{i:012x}") for i in range(MAX_ENTRIES + 1)]
    path.write_text(json.dumps({"version": 1, "entries": entries}))
    return entries


def test_over_cap_file_is_never_read_as_empty(tmp_path: Path) -> None:
    from gatepath.mac_pin_journal import MAX_ENTRIES, read_journal

    path = tmp_path / "j.json"
    _over_cap_file(path)
    journal, problem = read_journal(path)
    assert len(journal.entries) == MAX_ENTRIES
    assert problem is not None
    assert len(load_journal(path).entries) == MAX_ENTRIES


def test_save_refuses_more_than_max_entries(tmp_path: Path) -> None:
    from gatepath.mac_pin_journal import MAX_ENTRIES, JournalFull

    path = tmp_path / "j.json"
    journal = Journal()
    for i in range(MAX_ENTRIES):
        journal = journal.with_entry(new_entry(f"3f2504e0-4f89-41d3-9a0c-{i:012x}", BOOT, MAC, "random", clock=clock_at(1.0)))
    save_journal(journal, path)
    before = path.read_bytes()
    full = journal.with_entry(new_entry(UUID_B.replace("3302", "ffff"), BOOT, MAC, "random", clock=clock_at(1.0)))
    with pytest.raises(JournalFull):
        save_journal(full, path)
    assert path.read_bytes() == before
    assert journal.is_full and not Journal().is_full


def test_max_entries_is_small() -> None:
    from gatepath.mac_pin_journal import MAX_ENTRIES

    assert 1 <= MAX_ENTRIES <= 32


def test_load_for_update_accepts_missing_and_valid(tmp_path: Path) -> None:
    from gatepath.mac_pin_journal import load_journal_for_update

    assert load_journal_for_update(tmp_path / "none.json") == Journal()
    journal = Journal().with_entry(_entry())
    save_journal(journal, tmp_path / "j.json")
    assert load_journal_for_update(tmp_path / "j.json") == journal


@pytest.mark.parametrize("content", [b"{", b'{"version": 9, "entries": []}', b"x" * (300 * 1024)])
def test_load_for_update_refuses_an_unreadable_journal(tmp_path: Path, content: bytes) -> None:
    from gatepath.mac_pin_journal import JournalUnreadable, load_journal_for_update

    path = tmp_path / "j.json"
    path.write_bytes(content)
    with pytest.raises(JournalUnreadable):
        load_journal_for_update(path)
    assert path.read_bytes() == content  # never overwritten


def test_load_for_update_refuses_a_journal_with_a_bad_entry(tmp_path: Path) -> None:
    from gatepath.mac_pin_journal import JournalUnreadable, load_journal_for_update

    path = tmp_path / "j.json"
    path.write_text(json.dumps({"version": 1, "entries": [_valid_raw(), {"profile_uuid": "x"}]}))
    with pytest.raises(JournalUnreadable):
        load_journal_for_update(path)



def test_entries_start_unconfirmed_and_confirm_returns_a_new_journal(tmp_path: Path) -> None:
    journal = Journal().with_entry(_entry())
    assert journal.entries[0].confirmed is False
    confirmed = journal.confirm(UUID_A, unsaved_flag_verified=True)
    assert confirmed.entries[0].confirmed is True
    assert confirmed.entries[0].unsaved_flag_verified is True
    assert journal.entries[0].confirmed is False
    assert confirmed.confirm(UUID_B, unsaved_flag_verified=True) == confirmed
    unseen = journal.confirm(UUID_A, unsaved_flag_verified=False).entries[0]
    assert unseen.confirmed is True and unseen.unsaved_flag_verified is False
    save_journal(confirmed, tmp_path / "j.json")
    assert load_journal(tmp_path / "j.json") == confirmed


def test_entry_without_confirmed_key_reads_unconfirmed(tmp_path: Path) -> None:
    raw = _valid_raw()
    raw.pop("confirmed", None)
    (tmp_path / "j.json").write_text(json.dumps({"version": 1, "entries": [raw]}))
    assert load_journal(tmp_path / "j.json").entries[0].confirmed is False


def test_entry_with_non_bool_confirmed_is_dropped(tmp_path: Path) -> None:
    raw = dict(_valid_raw(), confirmed="yes")
    (tmp_path / "j.json").write_text(json.dumps({"version": 1, "entries": [raw]}))
    assert load_journal(tmp_path / "j.json") == Journal()


def test_entry_repr_has_no_uuid_or_boot_id() -> None:
    text = repr(_entry())
    assert UUID_A not in text and BOOT not in text


# ── one unresolved entry per profile; the pin path's journal write ─────────


def test_with_entry_refuses_to_replace_an_entry_for_the_same_profile() -> None:
    from gatepath.mac_pin_journal import ProfileAlreadyJournaled

    journal = Journal().with_entry(_entry())
    with pytest.raises(ProfileAlreadyJournaled):
        journal.with_entry(_entry(mac="02:00:5e:10:00:02"))
    assert journal.with_entry(_entry(uuid=UUID_B)).entries[0] == journal.entries[0]


def test_duplicate_profile_in_file_keeps_the_first_and_reports_a_problem(tmp_path: Path) -> None:
    from gatepath.mac_pin_journal import read_journal

    first, second = _valid_raw(), dict(_valid_raw(), created_at=5.0)
    (tmp_path / "j.json").write_text(json.dumps({"version": 1, "entries": [first, second]}))
    journal, problem = read_journal(tmp_path / "j.json")
    assert [e.created_at for e in journal.entries] == [first["created_at"]]
    assert problem is not None


def test_record_pin_writes_a_new_entry(tmp_path: Path) -> None:
    from gatepath.mac_pin_journal_write import JournalWrite, record_pin

    path = tmp_path / "j.json"
    result = record_pin(path, _entry())
    assert result.status is JournalWrite.OK and result.path is None
    assert load_journal(path).entries == (_entry_like(load_journal(path)),)


def _entry_like(journal: Journal) -> JournalEntry:
    return journal.entries[0]


def test_record_pin_refuses_a_profile_that_already_has_an_entry(tmp_path: Path) -> None:
    from gatepath.mac_pin_journal_write import JournalWrite, record_pin

    path = tmp_path / "j.json"
    record_pin(path, _entry())
    before = path.read_bytes()
    assert record_pin(path, _entry(mac="02:00:5e:10:00:02")).status is JournalWrite.PROFILE_HAS_ENTRY
    assert path.read_bytes() == before


def test_record_pin_refuses_a_full_journal(tmp_path: Path) -> None:
    from gatepath.mac_pin_journal import MAX_ENTRIES
    from gatepath.mac_pin_journal_write import JournalWrite, record_pin

    path = tmp_path / "j.json"
    for i in range(MAX_ENTRIES):
        assert record_pin(path, _entry(uuid=f"3f2504e0-4f89-41d3-9a0c-{i:012x}")).status is JournalWrite.OK
    before = path.read_bytes()
    result = record_pin(path, _entry(uuid=UUID_B.replace("3302", "ffff")))
    assert result.status is JournalWrite.FULL and result.path == path
    assert path.read_bytes() == before


def test_record_pin_reports_an_unreadable_journal_with_its_path(tmp_path: Path) -> None:
    from gatepath.mac_pin_journal_write import JournalWrite, record_pin

    path = tmp_path / "j.json"
    path.write_text("{not json")
    result = record_pin(path, _entry())
    assert result.status is JournalWrite.UNREADABLE and result.path == path
    assert path.read_text() == "{not json"


def test_record_pin_reports_a_write_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from gatepath import mac_pin_journal
    from gatepath.mac_pin_journal_write import JournalWrite, record_pin

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(mac_pin_journal, "write_private_atomic", boom)
    assert record_pin(tmp_path / "j.json", _entry()).status is JournalWrite.FAILED


def test_reset_moves_the_journal_aside_and_never_deletes(tmp_path: Path) -> None:
    from gatepath.mac_pin_journal_write import JournalWrite, record_pin, reset_journal

    path = tmp_path / "j.json"
    path.write_text("{not json")
    moved = reset_journal(path, stamp="20261204T000000")
    assert moved == tmp_path / "j.json.bad-20261204T000000"
    assert moved.read_text() == "{not json" and not path.exists()
    assert record_pin(path, _entry()).status is JournalWrite.OK


def test_reset_never_overwrites_an_earlier_reset(tmp_path: Path) -> None:
    from gatepath.mac_pin_journal_write import reset_journal

    path = tmp_path / "j.json"
    path.write_text("second")
    (tmp_path / "j.json.bad-S").write_text("first")
    with pytest.raises(FileExistsError):
        reset_journal(path, stamp="S")
    assert (tmp_path / "j.json.bad-S").read_text() == "first" and path.read_text() == "second"


def test_reset_of_a_missing_journal_is_none(tmp_path: Path) -> None:
    from gatepath.mac_pin_journal_write import reset_journal

    assert reset_journal(tmp_path / "j.json", stamp="S") is None


@pytest.mark.parametrize("stamp", ["", "../x", "a/b", ".", "x y"])
def test_reset_rejects_a_stamp_that_is_not_a_plain_token(tmp_path: Path, stamp: str) -> None:
    from gatepath.mac_pin_journal_write import reset_journal

    (tmp_path / "j.json").write_text("x")
    with pytest.raises(ValueError):
        reset_journal(tmp_path / "j.json", stamp=stamp)



# ── age is measured on CLOCK_BOOTTIME, paired with boot_id ─────────────────


def test_entry_records_boot_time_for_age_and_wall_time_for_display() -> None:
    entry = new_entry(UUID_A, BOOT, MAC, "random", clock=clock_at(42.5, wall=7.0))
    assert entry.created_boottime == 42.5
    assert entry.created_at == 7.0


@pytest.mark.parametrize("value", [None, "1", -1.0, float("nan"), float("inf"), True])
def test_entry_with_bad_boot_time_is_dropped(tmp_path: Path, value: object) -> None:
    raw = dict(_valid_raw(), created_boottime=value)
    if value is None:
        raw.pop("created_boottime")
    (tmp_path / "j.json").write_text(json.dumps({"version": 1, "entries": [raw]}))
    assert load_journal(tmp_path / "j.json") == Journal()



def test_entry_without_flag_key_reads_unverified(tmp_path: Path) -> None:
    (tmp_path / "j.json").write_text(json.dumps({"version": 1, "entries": [_valid_raw()]}))
    assert load_journal(tmp_path / "j.json").entries[0].unsaved_flag_verified is False


def test_entry_with_non_bool_flag_key_is_dropped(tmp_path: Path) -> None:
    raw = dict(_valid_raw(), unsaved_flag_verified=1)
    (tmp_path / "j.json").write_text(json.dumps({"version": 1, "entries": [raw]}))
    assert load_journal(tmp_path / "j.json") == Journal()


@pytest.mark.parametrize("exists", [False, True])
def test_record_pin_reports_a_directory_that_is_not_private(tmp_path: Path, exists: bool) -> None:
    import os

    from gatepath.mac_pin_journal_write import JournalWrite, record_pin

    path = tmp_path / "state" / "gatepath" / "mac-pins.json"
    if exists:
        save_journal(Journal(), path)
    else:
        (tmp_path / "state").mkdir()
    os.chmod(tmp_path / "state", 0o777)
    result = record_pin(path, _entry())
    assert result.status is JournalWrite.DIRECTORY_NOT_PRIVATE
    assert result.path == tmp_path / "state" and result.mode == 0o777


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_entry_with_non_finite_created_at_is_dropped(tmp_path: Path, value: float) -> None:
    raw = dict(_valid_raw(), created_at=value)
    (tmp_path / "j.json").write_text(json.dumps({"version": 1, "entries": [raw]}))
    assert load_journal(tmp_path / "j.json") == Journal()


def test_reset_never_removes_a_journal_a_writer_replaced_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from gatepath import mac_pin_journal_write as mj

    path = tmp_path / "j.json"
    path.write_text("bad")
    real_link = os.link

    def link_then_writer_replaces(src, dst, **kw):  # noqa: ANN001, ANN003
        real_link(src, dst, **kw)
        fresh = tmp_path / "fresh"
        fresh.write_text("new journal")
        os.replace(fresh, path)  # an atomic save lands between link and unlink

    monkeypatch.setattr(mj.os, "link", link_then_writer_replaces)
    moved = mj.reset_journal(path, stamp="S")
    assert moved is not None and moved.read_text() == "bad"
    assert path.read_text() == "new journal"


def test_reset_completes_after_a_crash_between_link_and_unlink(tmp_path: Path) -> None:
    import os

    from gatepath.mac_pin_journal_write import reset_journal

    path = tmp_path / "j.json"
    path.write_text("bad")
    os.link(path, tmp_path / "j.json.bad-S")  # crashed before the unlink
    assert reset_journal(path, stamp="S") == tmp_path / "j.json.bad-S"
    assert not path.exists() and (tmp_path / "j.json.bad-S").read_text() == "bad"
