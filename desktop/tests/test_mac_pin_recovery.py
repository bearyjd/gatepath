"""Tests for gatepath.mac_pin_recovery (startup compare-and-revert)."""

from __future__ import annotations

from typing import Callable, Optional

import pytest

from gatepath.mac_pin_journal import Journal, new_entry
from gatepath.mac_pin_recovery import RecoveryStatus, recover
from gatepath.nm_profile_pin import (
    ProfileState,
    ReadOutcome,
    RevertOutcome,
    RevertResult,
)
from tests.pin_clock import clock_at

MAC = "02:00:5e:10:00:01"
OTHER_MAC = "02:00:5e:10:00:02"
UUID_A = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
UUID_B = "3f2504e0-4f89-41d3-9a0c-0305e82c3302"
BOOT = "c0ffee00-1111-4222-8333-444455556666"
OLD_BOOT = "c0ffee00-1111-4222-8333-000000000000"
LATER = 1_000_000.0  # far past any pending window


class FakePinner:
    def __init__(
        self,
        *,
        value: Optional[str] = MAC,
        unsaved: bool = True,
        read_outcome: ReadOutcome = ReadOutcome.OK,
        revert_outcome: Optional[RevertOutcome] = None,
    ) -> None:
        self.value = value
        self.unsaved = unsaved
        self.read_outcome = read_outcome
        self.revert_outcome = revert_outcome
        self.reverts: list[tuple[str, Optional[str]]] = []
        self.reads: list[str] = []
        self.flag_args: list[bool] = []

    def read_state(self, profile_uuid: str) -> ProfileState:
        self.reads.append(profile_uuid)
        if self.read_outcome is not ReadOutcome.OK:
            return ProfileState(self.read_outcome)
        return ProfileState(ReadOutcome.OK, "/settings/1", self.value, self.unsaved)

    def revert(
        self,
        settings_path: str,
        matches: Callable[[Optional[str]], bool],
        original: Optional[str],
        *,
        unsaved_flag_verified: bool = False,
    ) -> RevertResult:
        self.flag_args.append(unsaved_flag_verified)
        if self.revert_outcome is not None:
            return RevertResult(self.revert_outcome)
        if not matches(self.value):
            return RevertResult(RevertOutcome.VALUE_CHANGED)
        self.reverts.append((settings_path, original))
        return RevertResult(RevertOutcome.REVERTED)


def _journal(boot: str = BOOT, uuid: str = UUID_A, policy: Optional[str] = "random") -> Journal:
    return Journal().with_entry(new_entry(uuid, boot, MAC, policy, clock=clock_at(1.0)))


def _only(report) -> RecoveryStatus:
    assert len(report.results) == 1
    return report.results[0].status


def test_matching_unsaved_pin_is_reverted_and_dropped() -> None:
    pinner = FakePinner()
    report = recover(_journal(), BOOT, pinner, clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.REVERTED
    assert pinner.reverts == [("/settings/1", "random")]
    assert report.journal == Journal()


def test_revert_restores_unset_policy() -> None:
    pinner = FakePinner()
    recover(_journal(policy=None), BOOT, pinner, clock=clock_at(LATER))
    assert pinner.reverts == [("/settings/1", None)]


def test_mismatched_hash_is_left_alone_even_when_unsaved() -> None:
    pinner = FakePinner(value=OTHER_MAC, unsaved=True)
    report = recover(_journal(), BOOT, pinner, clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.LEFT_ALONE_CHANGED
    assert pinner.reverts == []
    assert report.journal == Journal()


def test_policy_word_now_is_left_alone() -> None:
    pinner = FakePinner(value="random")
    assert _only(recover(_journal(), BOOT, pinner, clock=clock_at(LATER))) is RecoveryStatus.LEFT_ALONE_CHANGED
    assert pinner.reverts == []


def _verified() -> Journal:
    return _journal().confirm(UUID_A, unsaved_flag_verified=True)


def test_saved_to_disk_with_pinned_value_only_warns(caplog) -> None:
    pinner = FakePinner(unsaved=False)
    report = recover(_verified(), BOOT, pinner, clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.WARN_SAVED_TO_DISK
    assert pinner.reverts == []
    assert caplog.records
    assert MAC not in caplog.text


def test_other_boot_without_the_pin_is_dropped_without_editing_nm() -> None:
    pinner = FakePinner(value="random")
    report = recover(_journal(boot=OLD_BOOT), BOOT, pinner, clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.DROPPED_OTHER_BOOT
    assert pinner.reverts == []
    assert report.journal == Journal()


def test_other_boot_still_holding_the_pin_warns_once_and_never_edits(caplog) -> None:
    # An in-memory pin cannot survive a reboot: if the profile still holds
    # it, another tool saved it to disk.
    pinner = FakePinner()
    report = recover(_journal(boot=OLD_BOOT), BOOT, pinner, clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.WARN_SAVED_TO_DISK
    assert pinner.reverts == [] and pinner.reads == [UUID_A]
    assert report.journal == Journal()
    assert caplog.records and MAC not in caplog.text


@pytest.mark.parametrize("outcome", [ReadOutcome.NM_ERROR, ReadOutcome.PROFILE_GONE])
def test_other_boot_entry_is_dropped_when_the_profile_cannot_be_read(outcome: ReadOutcome) -> None:
    report = recover(_journal(boot=OLD_BOOT), BOOT, FakePinner(read_outcome=outcome), clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.DROPPED_OTHER_BOOT
    assert report.journal == Journal()


def test_unknown_current_boot_keeps_everything_and_touches_nothing() -> None:
    pinner = FakePinner()
    journal = _journal()
    report = recover(journal, None, pinner, clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.BOOT_UNKNOWN
    assert report.journal == journal
    assert pinner.reads == []


def test_read_failure_keeps_entry() -> None:
    journal = _journal()
    report = recover(journal, BOOT, FakePinner(read_outcome=ReadOutcome.NM_ERROR), clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.READ_FAILED
    assert report.journal == journal


def test_revert_failure_keeps_entry() -> None:
    journal = _journal()
    report = recover(journal, BOOT, FakePinner(revert_outcome=RevertOutcome.NM_ERROR), clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.REVERT_FAILED
    assert report.journal == journal


def test_race_value_changed_during_revert_is_left_alone() -> None:
    report = recover(_journal(), BOOT, FakePinner(revert_outcome=RevertOutcome.VALUE_CHANGED), clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.LEFT_ALONE_CHANGED
    assert report.journal == Journal()


def test_mixed_entries() -> None:
    journal = _journal().with_entry(new_entry(UUID_B, OLD_BOOT, MAC, "random", clock=clock_at(1.0)))
    report = recover(journal, BOOT, FakePinner(), clock=clock_at(LATER))
    statuses = {r.profile_uuid: r.status for r in report.results}
    # UUID_B is from another boot; FakePinner shows the pin on every profile,
    # so the old-boot one is only warned about (never edited).
    assert statuses == {UUID_A: RecoveryStatus.REVERTED, UUID_B: RecoveryStatus.WARN_SAVED_TO_DISK}
    assert report.journal == Journal()


def test_input_journal_not_mutated() -> None:
    journal = _journal()
    recover(journal, BOOT, FakePinner(), clock=clock_at(LATER))
    assert len(journal.entries) == 1


def test_mismatch_on_saved_profile_is_left_alone_not_warned() -> None:
    pinner = FakePinner(value=OTHER_MAC, unsaved=False)
    assert _only(recover(_journal(), BOOT, pinner, clock=clock_at(LATER))) is RecoveryStatus.LEFT_ALONE_CHANGED


def test_deleted_profile_entry_is_dropped() -> None:
    report = recover(_journal(), BOOT, FakePinner(read_outcome=ReadOutcome.PROFILE_GONE), clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.DROPPED_PROFILE_GONE
    assert report.journal == Journal()



def test_recover_from_file_saves_a_clean_journal(tmp_path) -> None:
    from gatepath.mac_pin_journal import load_journal, save_journal
    from gatepath.mac_pin_recovery import recover_from_file

    path = tmp_path / "j.json"
    save_journal(_journal(boot=OLD_BOOT), path)
    report = recover_from_file(path, BOOT, FakePinner(), clock=clock_at(2.0))
    assert report.saved is True
    assert load_journal(path) == Journal()


def test_recover_from_file_never_overwrites_a_problem_journal(tmp_path) -> None:
    import json

    from gatepath.mac_pin_recovery import recover_from_file

    path = tmp_path / "j.json"
    good = json.loads(json.dumps({"version": 1, "entries": []}))
    entry = _journal(boot=OLD_BOOT).entries[0]
    raw = {
        "profile_uuid": entry.profile_uuid, "boot_id": entry.boot_id, "salt": entry.salt,
        "value_hash": entry.value_hash, "original_policy": entry.original_policy,
        "created_at": entry.created_at,
    }
    good["entries"] = [raw, {"profile_uuid": "broken"}]
    path.write_text(json.dumps(good))
    before = path.read_bytes()
    report = recover_from_file(path, BOOT, FakePinner(), clock=clock_at(2.0))
    assert report.saved is False
    assert path.read_bytes() == before



# ── unconfirmed pins may still be pending in NM ────────────────────────────

from gatepath.mac_pin_recovery import PENDING_WINDOW_SECONDS  # noqa: E402


def _unconfirmed(created: float = 1.0) -> Journal:
    return Journal().with_entry(new_entry(UUID_A, BOOT, MAC, "random", clock=clock_at(created)))


@pytest.mark.parametrize("value", ["random", "permanent"])
def test_recent_unconfirmed_entry_not_showing_the_pin_is_kept(value: str) -> None:
    pinner = FakePinner(value=value)
    journal = _unconfirmed()
    report = recover(journal, BOOT, pinner, clock=clock_at(1.0 + PENDING_WINDOW_SECONDS - 1))
    assert _only(report) is RecoveryStatus.KEPT_PENDING
    assert report.journal == journal
    assert pinner.reverts == []


def test_expired_unconfirmed_entry_is_dropped() -> None:
    report = recover(_unconfirmed(), BOOT, FakePinner(value="random"), clock=clock_at(1.0 + PENDING_WINDOW_SECONDS))
    assert _only(report) is RecoveryStatus.LEFT_ALONE_CHANGED
    assert report.journal == Journal()


def test_unconfirmed_entry_from_the_future_is_not_kept_forever() -> None:
    report = recover(_unconfirmed(created=5_000.0), BOOT, FakePinner(value="random"), clock=clock_at(1.0))
    assert _only(report) is RecoveryStatus.LEFT_ALONE_CHANGED


def test_confirmed_recent_entry_showing_the_original_is_dropped() -> None:
    journal = _unconfirmed().confirm(UUID_A, unsaved_flag_verified=True)
    report = recover(journal, BOOT, FakePinner(value="random"), clock=clock_at(2.0))
    assert _only(report) is RecoveryStatus.LEFT_ALONE_CHANGED


def test_pending_window_is_bounded() -> None:
    assert 60 <= PENDING_WINDOW_SECONDS <= 3600


def test_revert_finding_the_pin_persisted_only_warns() -> None:
    report = recover(_journal(), BOOT, FakePinner(revert_outcome=RevertOutcome.PIN_PERSISTED), clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.WARN_SAVED_TO_DISK


def test_results_repr_has_no_uuid() -> None:
    report = recover(_journal(), BOOT, FakePinner(), clock=clock_at(LATER))
    assert UUID_A not in repr(report.results)



# ── the pending window is measured on CLOCK_BOOTTIME, not the wall clock ───


@pytest.mark.parametrize("wall_now", [0.0, 1_000.0, 1_700_000_000.0 + 86_400 * 30])
def test_wall_clock_steps_do_not_change_the_pending_window(wall_now: float) -> None:
    journal = Journal().with_entry(new_entry(UUID_A, BOOT, MAC, "random", clock=clock_at(100.0, wall=1_700_000_000.0)))
    young = recover(journal, BOOT, FakePinner(value="random"), clock=clock_at(130.0, wall=wall_now))
    assert _only(young) is RecoveryStatus.KEPT_PENDING
    old = recover(journal, BOOT, FakePinner(value="random"),
                  clock=clock_at(100.0 + PENDING_WINDOW_SECONDS, wall=1_700_000_000.0))
    assert _only(old) is RecoveryStatus.LEFT_ALONE_CHANGED


def test_suspend_counts_toward_the_window() -> None:
    # CLOCK_BOOTTIME includes suspend: an hour asleep ages the entry.
    journal = Journal().with_entry(new_entry(UUID_A, BOOT, MAC, "random", clock=clock_at(100.0)))
    report = recover(journal, BOOT, FakePinner(value="random"), clock=clock_at(100.0 + 3600.0, wall=1_700_000_000.0))
    assert _only(report) is RecoveryStatus.LEFT_ALONE_CHANGED



def test_missing_unsaved_flag_without_verification_is_kept_not_warned() -> None:
    pinner = FakePinner(unsaved=False)
    report = recover(_journal(), BOOT, pinner, clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.FLAG_UNRELIABLE
    assert len(report.journal.entries) == 1
    assert pinner.reverts == []


def test_revert_gets_the_entry_flag_verification() -> None:
    pinner = FakePinner()
    recover(_verified(), BOOT, pinner, clock=clock_at(LATER))
    recover(_journal(), BOOT, pinner, clock=clock_at(LATER))
    assert pinner.flag_args == [True, False]


def test_revert_reporting_an_unreliable_flag_keeps_the_entry() -> None:
    journal = _journal()
    report = recover(journal, BOOT, FakePinner(revert_outcome=RevertOutcome.UNSAVED_FLAG_UNRELIABLE), clock=clock_at(LATER))
    assert _only(report) is RecoveryStatus.FLAG_UNRELIABLE
    assert report.journal == journal


def test_recover_from_file_reports_a_directory_that_is_not_private(tmp_path) -> None:
    import os

    from gatepath.mac_pin_journal import save_journal
    from gatepath.mac_pin_journal_write import JournalWrite
    from gatepath.mac_pin_recovery import recover_from_file

    path = tmp_path / "state" / "gatepath" / "mac-pins.json"
    save_journal(_journal(), path)
    os.chmod(tmp_path / "state", 0o777)
    report = recover_from_file(path, BOOT, FakePinner(), clock=clock_at(LATER))
    assert report.saved is False
    assert report.blocked is not None
    assert report.blocked.status is JournalWrite.DIRECTORY_NOT_PRIVATE
    assert report.blocked.path == tmp_path / "state"


def test_recover_from_file_reports_an_unreadable_journal_with_its_path(tmp_path) -> None:
    from gatepath.mac_pin_journal_write import JournalWrite
    from gatepath.mac_pin_recovery import recover_from_file

    path = tmp_path / "state" / "gatepath" / "mac-pins.json"
    path.parent.mkdir(parents=True, mode=0o700)
    (tmp_path / "state").chmod(0o700)
    path.write_text("{not json")
    path.chmod(0o600)
    report = recover_from_file(path, BOOT, FakePinner(), clock=clock_at(LATER))
    assert report.blocked is not None
    assert report.blocked.status is JournalWrite.UNREADABLE and report.blocked.path == path
