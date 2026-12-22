"""The MAC pin journal shared by two REAL processes of the same user."""

from __future__ import annotations

import ast
import os
import time
from pathlib import Path
from typing import Callable, Iterator

import pytest

from gatepath.mac_pin_clock import SYSTEM_CLOCK
from gatepath.mac_pin_journal import load_journal, new_entry
from gatepath.mac_pin_journal_write import JournalWrite, record_pin, reset_journal
from gatepath.mac_pin_recovery import RecoveryStatus, recover_from_file
from tests.mac_pin_instance import BOOT, MAC, Instance, SharedNM, profile

A, B, C = profile(1), profile(2), profile(3)
Spawn = Callable[[], Instance]


@pytest.fixture()
def journal(tmp_path: Path) -> Path:
    return tmp_path / "state" / "gatepath" / "mac-pins.json"


@pytest.fixture()
def nm(tmp_path: Path) -> SharedNM:
    (tmp_path / "nm").mkdir()
    return SharedNM(tmp_path / "nm")


@pytest.fixture()
def spawn(journal: Path, nm: SharedNM) -> Iterator[Spawn]:
    started: list[Instance] = []

    def start() -> Instance:
        started.append(Instance(journal, nm.directory))
        return started[-1]

    yield start
    for instance in started:
        instance.kill()


def _profiles(path: Path) -> set[str]:
    return {e.profile_uuid for e in load_journal(path).entries}


def _entry(uuid: str):
    return new_entry(uuid, BOOT, MAC, "random", clock=SYSTEM_CLOCK)


def _recover(path: Path, nm: SharedNM):
    return recover_from_file(path, BOOT, nm, clock=SYSTEM_CLOCK)


def _statuses(report) -> dict[str, RecoveryStatus]:
    return {r.profile_uuid: r.status for r in report.results}


# ── every read-modify-write ────────────────────────────────────────────────


def test_two_instances_adding_entries_at_once_lose_none(journal: Path, spawn: Spawn) -> None:
    one, two = spawn(), spawn()
    mine, theirs = [profile(n) for n in range(8)], [profile(n) for n in range(100, 108)]
    one.send("record", *mine)
    two.send("record", *theirs)
    assert one.reply() == ["ok"] * 8
    assert two.reply() == ["ok"] * 8
    assert _profiles(journal) == {*mine, *theirs}


def test_mixed_updates_from_two_instances_all_land(journal: Path, spawn: Spawn) -> None:
    one, two = spawn(), spawn()
    ones, twos = [profile(n) for n in range(6)], [profile(n) for n in range(100, 106)]
    assert one.ask("record", *ones) == ["ok"] * 6
    two.send("record", *twos)
    one.send("confirm", *ones)
    assert one.reply() == [True] * 6
    assert two.reply() == ["ok"] * 6
    one.send("clear", *ones[:3])
    two.send("confirm", *twos)
    assert one.reply() == [True] * 3
    assert two.reply() == [True] * 6
    assert {e.profile_uuid: e.confirmed for e in load_journal(journal).entries} == {
        uuid: True for uuid in ones[3:] + twos
    }


def test_recovery_keeps_an_entry_another_instance_adds_meanwhile(
    journal: Path, nm: SharedNM, spawn: Spawn
) -> None:
    crashed, live = spawn(), spawn()
    crashed.ask("record", A)
    crashed.kill()
    nm.on_read = lambda _uuid: live.ask("record", B) and None  # while recovery talks to NM
    assert _statuses(_recover(journal, nm)) == {A: RecoveryStatus.REVERTED}
    assert _profiles(journal) == {B}
    assert nm.get(A) == "random" and nm.get(B) == MAC


# ── the pin's lifetime ─────────────────────────────────────────────────────


def test_recovery_does_not_revert_the_live_pin_of_another_instance(
    journal: Path, nm: SharedNM, spawn: Spawn
) -> None:
    live, starting = spawn(), spawn()
    assert live.ask("record", A) == ["ok"]
    assert starting.ask("recover") == {A: "kept_locked"}
    assert nm.get(A) == MAC
    assert _profiles(journal) == {A}


def test_a_killed_instance_releases_its_pin_to_recovery(
    journal: Path, nm: SharedNM, spawn: Spawn
) -> None:
    doomed, live, starting = spawn(), spawn(), spawn()
    doomed.ask("record", A)
    live.ask("record", B)
    assert starting.ask("recover") == {A: "kept_locked", B: "kept_locked"}
    doomed.kill()
    assert starting.ask("recover") == {A: "reverted", B: "kept_locked"}
    assert nm.get(A) == "random" and nm.get(B) == MAC
    assert _profiles(journal) == {B}


def test_a_released_pin_is_recovered_while_its_instance_still_runs(
    journal: Path, nm: SharedNM, spawn: Spawn
) -> None:
    abandoning = spawn()
    abandoning.ask("record", A)
    abandoning.ask("release", A)
    assert _profiles(journal) == {A}
    assert _statuses(_recover(journal, nm)) == {A: RecoveryStatus.REVERTED}
    assert _profiles(journal) == set()


def test_recovery_skips_this_instance_s_own_live_pin(journal: Path, nm: SharedNM) -> None:
    result = record_pin(journal, _entry(A))
    nm.set(A, MAC)
    assert _statuses(_recover(journal, nm)) == {A: RecoveryStatus.KEPT_LOCKED}
    assert result.pin is not None
    result.pin.lock.release()


def test_an_entry_its_owner_resolves_after_the_snapshot_is_not_touched(
    journal: Path, nm: SharedNM, spawn: Spawn
) -> None:
    crashed, live = spawn(), spawn()
    crashed.ask("record", A)
    live.ask("record", B)
    crashed.kill()
    reads: list[str] = []

    def resolve_b(uuid: str) -> None:
        reads.append(uuid)
        if uuid == A:
            live.ask("clear", B)

    nm.on_read = resolve_b
    report = _recover(journal, nm)
    assert _statuses(report) == {A: RecoveryStatus.REVERTED}
    assert reads == [A] and report.saved and report.journal.entries == ()


def test_clearing_a_pin_leaves_no_lock_file_naming_the_profile(journal: Path, spawn: Spawn) -> None:
    owner = spawn()
    owner.ask("record", A, B)
    assert any(A in p.name for p in journal.parent.iterdir())
    owner.ask("clear", A)
    owner.kill()
    assert not any(A in p.name for p in journal.parent.iterdir())
    assert _profiles(journal) == {B}


def test_a_pin_can_be_cleared_only_while_its_lock_is_held(journal: Path) -> None:
    from gatepath.mac_pin_journal_write import clear_pin, confirm_pin

    pin = record_pin(journal, _entry(A)).pin
    assert pin is not None
    assert clear_pin(pin) is True
    with pytest.raises(ValueError):
        clear_pin(pin)
    with pytest.raises(ValueError):
        confirm_pin(pin, unsaved_flag_verified=True)


# ── a lock that cannot be taken: no pin, no unbounded wait ─────────────────


def _lock_files(path: Path) -> dict[str, Path]:
    from gatepath.mac_pin_journal import lock_path, pin_lock_path

    return {"journal": lock_path(path), "pin": pin_lock_path(path, A)}


@pytest.mark.parametrize("which", ["journal", "pin"])
def test_a_lock_held_elsewhere_refuses_the_pin_in_bounded_time(
    journal: Path, spawn: Spawn, which: str
) -> None:
    other = spawn()
    other.ask("record", B)
    other.ask("hold", str(_lock_files(journal)[which]))
    started = time.monotonic()
    result = record_pin(journal, _entry(A))
    assert time.monotonic() - started < 20  # the wait itself is 2 s
    assert result.status is JournalWrite.LOCKED and result.pin is None
    assert _profiles(journal) == {B}


def test_recovery_touches_nothing_while_the_journal_lock_is_held(
    journal: Path, nm: SharedNM, spawn: Spawn
) -> None:
    crashed, other = spawn(), spawn()
    crashed.ask("record", A)
    crashed.kill()
    other.ask("hold", str(_lock_files(journal)["journal"]))
    report = _recover(journal, nm)
    assert report.blocked is not None and report.blocked.status is JournalWrite.LOCKED
    assert report.saved is False and report.results == ()
    assert nm.get(A) == MAC and _profiles(journal) == {A}
    with pytest.raises(OSError):
        reset_journal(journal, stamp="S")
    assert _profiles(journal) == {A}


def _plant(kind: str, path: Path) -> None:
    target = path.with_name("target")
    if kind == "symlink":
        target.write_text("")
        path.symlink_to(target)
    elif kind == "hard link":
        target.write_text("")
        target.chmod(0o600)
        os.link(target, path)
    elif kind == "fifo":
        os.mkfifo(path, 0o600)
    else:
        path.write_text("")
        path.chmod(0o622)


@pytest.mark.parametrize("which", ["journal", "pin"])
@pytest.mark.parametrize("kind", ["symlink", "hard link", "fifo", "writable by others"])
def test_a_planted_lock_file_refuses_the_pin(journal: Path, which: str, kind: str) -> None:
    journal.parent.mkdir(parents=True, mode=0o700)
    journal.parent.parent.chmod(0o700)
    _plant(kind, _lock_files(journal)[which])
    result = record_pin(journal, _entry(A))
    assert result.status is JournalWrite.FAILED and result.pin is None
    assert not journal.exists()


def test_recovery_skips_an_entry_whose_lock_file_is_unusable(
    journal: Path, nm: SharedNM, spawn: Spawn
) -> None:
    crashed = spawn()
    crashed.ask("record", A)
    crashed.kill()
    pin_lock = _lock_files(journal)["pin"]
    pin_lock.unlink()
    _plant("symlink", pin_lock)
    assert _statuses(_recover(journal, nm)) == {A: RecoveryStatus.KEPT_LOCKED}
    assert nm.get(A) == MAC and _profiles(journal) == {A}


def test_a_failed_journal_write_releases_the_pin_lock(
    journal: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gatepath import mac_pin_journal

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(mac_pin_journal, "write_private_atomic", boom)
        assert record_pin(journal, _entry(A)).status is JournalWrite.FAILED
    assert record_pin(journal, _entry(A)).status is JournalWrite.OK


# ── guards ─────────────────────────────────────────────────────────────────

_PKG = Path(__file__).resolve().parent.parent / "gatepath"


def _modules_naming(name: str) -> set[str]:
    found = set()
    for path in _PKG.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [getattr(node, "id", None), getattr(node, "attr", None)]
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names += [getattr(node, "module", None)] + [a.name for a in node.names]
            if any(isinstance(n, str) and n.rpartition(".")[2] == name for n in names):
                found.add(path.relative_to(_PKG).as_posix())
    return found


def test_only_the_locked_module_writes_the_journal() -> None:
    assert _modules_naming("save_journal") == {"mac_pin_journal_write.py"}


def test_only_the_journal_writer_uses_the_lock_primitive() -> None:
    """``private_lock`` is not in the Stage 2 set of test_mac_pin_unreachable."""
    assert _modules_naming("private_lock") == {"mac_pin_journal_write.py"}
