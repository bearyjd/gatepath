"""gatepath.private_file: 0600 regardless of the process umask."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from gatepath.app_settings import AppSettings, load_settings, save_settings
from gatepath.mac_pin_journal import Journal, new_entry, save_journal
from gatepath.private_file import write_private_atomic
from tests.pin_clock import clock_at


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
    write_private_atomic(path, b"x", root=tmp_path)
    assert _mode(path) == 0o600
    write_private_atomic(path, b"y", root=tmp_path)  # replacing keeps it private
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
        clock=clock_at(1.0),
    )
    save_journal(Journal().with_entry(entry), path)
    assert _mode(path) == 0o600


def test_mode_is_0600_even_when_umask_strips_owner_bits(tmp_path: Path) -> None:
    old = os.umask(0o277)
    try:
        write_private_atomic(tmp_path / "f.json", b"x", root=tmp_path)
    finally:
        os.umask(old)
    assert _mode(tmp_path / "f.json") == 0o600


def test_refuses_a_planted_tmp_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import gatepath.private_file as pf

    monkeypatch.setattr(pf.secrets, "token_hex", lambda n: "0" * (2 * n))
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep")
    (tmp_path / f".f.json.{'0' * 16}.tmp").symlink_to(victim)
    with pytest.raises(FileExistsError):
        write_private_atomic(tmp_path / "f.json", b"x", root=tmp_path)
    assert victim.read_bytes() == b"keep"


def _open_fds() -> int:
    return len(os.listdir("/proc/self/fd"))


def test_fd_closed_and_tmp_removed_when_fchmod_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gatepath.private_file as pf

    def boom(fd: int, mode: int) -> None:
        raise PermissionError("nope")

    monkeypatch.setattr(pf.os, "fchmod", boom)
    before = _open_fds()
    with pytest.raises(PermissionError):
        write_private_atomic(tmp_path / "f.json", b"x", root=tmp_path)
    assert _open_fds() == before
    assert list(tmp_path.iterdir()) == []


# ── reading: never block or follow into something that is not our file ────


def test_read_returns_none_for_missing(tmp_path: Path) -> None:
    from gatepath.private_file import read_private_file

    assert read_private_file(tmp_path / "none", 100, root=tmp_path) is None


def test_read_returns_content(tmp_path: Path) -> None:
    from gatepath.private_file import read_private_file

    write_private_atomic(tmp_path / "f", b"abc", root=tmp_path)
    assert read_private_file(tmp_path / "f", 100, root=tmp_path) == b"abc"


def test_read_caps_size(tmp_path: Path) -> None:
    from gatepath.private_file import read_private_file

    (tmp_path / "f").write_bytes(b"x" * 50)
    assert read_private_file(tmp_path / "f", 10, root=tmp_path) == b"x" * 11


def test_read_refuses_symlink(tmp_path: Path) -> None:
    from gatepath.private_file import read_private_file

    (tmp_path / "real").write_bytes(b"{}")
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(OSError):
        read_private_file(tmp_path / "link", 100, root=tmp_path)


def test_read_refuses_fifo_without_blocking(tmp_path: Path) -> None:
    from gatepath.private_file import read_private_file

    os.mkfifo(tmp_path / "fifo")
    with pytest.raises(OSError):
        read_private_file(tmp_path / "fifo", 100, root=tmp_path)


def test_loaders_give_defaults_for_a_fifo(tmp_path: Path) -> None:
    from gatepath.app_settings import load_settings
    from gatepath.mac_pin_journal import load_journal

    os.mkfifo(tmp_path / "settings.json")
    os.mkfifo(tmp_path / "mac-pins.json")
    assert load_settings(tmp_path / "settings.json") == AppSettings()
    assert load_journal(tmp_path / "mac-pins.json") == Journal()


# ── ownership and permission checks ────────────────────────────────────────


def _as_other_user(monkeypatch: pytest.MonkeyPatch) -> None:
    import gatepath.private_file as pf

    real = os.getuid()
    monkeypatch.setattr(pf.os, "getuid", lambda: real + 4242)


def test_read_refuses_a_file_owned_by_another_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gatepath.private_file import read_private_file

    write_private_atomic(tmp_path / "f", b"{}", root=tmp_path)
    _as_other_user(monkeypatch)
    with pytest.raises(PermissionError):
        read_private_file(tmp_path / "f", 100, root=tmp_path)


def test_loaders_degrade_when_the_file_has_another_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gatepath.app_settings import load_settings
    from gatepath.mac_pin_journal import load_journal

    save_settings(AppSettings(mac_pin_enabled=True), tmp_path / "settings.json")
    entry = new_entry(
        "3f2504e0-4f89-41d3-9a0c-0305e82c3301",
        "c0ffee00-1111-4222-8333-444455556666",
        "02:00:5e:10:00:01",
        "random",
        clock=clock_at(1.0),
    )
    save_journal(Journal().with_entry(entry), tmp_path / "mac-pins.json")
    _as_other_user(monkeypatch)
    assert load_settings(tmp_path / "settings.json") == AppSettings()
    assert load_journal(tmp_path / "mac-pins.json") == Journal()


@pytest.mark.parametrize("mode", [0o620, 0o602, 0o666])
def test_read_refuses_group_or_world_writable(tmp_path: Path, mode: int) -> None:
    from gatepath.private_file import read_private_file

    write_private_atomic(tmp_path / "f", b"{}", root=tmp_path)
    os.chmod(tmp_path / "f", mode)
    with pytest.raises(PermissionError):
        read_private_file(tmp_path / "f", 100, root=tmp_path)


def test_read_accepts_a_group_readable_file(tmp_path: Path) -> None:
    from gatepath.private_file import read_private_file

    write_private_atomic(tmp_path / "f", b"{}", root=tmp_path)
    os.chmod(tmp_path / "f", 0o640)
    assert read_private_file(tmp_path / "f", 100, root=tmp_path) == b"{}"


@pytest.mark.parametrize("mode", [0o770, 0o707, 0o777])
def test_write_refuses_a_group_or_world_writable_directory(
    tmp_path: Path, mode: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    _group_is(monkeypatch, "staff", [])  # a shared group
    d = tmp_path / "d"
    d.mkdir()
    os.chmod(d, mode)
    with pytest.raises(PermissionError):
        write_private_atomic(d / "f", b"x", root=tmp_path)
    assert list(d.iterdir()) == []


def test_write_refuses_a_symlinked_directory(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(PermissionError):
        write_private_atomic(tmp_path / "link" / "f", b"x", root=tmp_path)
    assert list(real.iterdir()) == []


def test_write_refuses_a_directory_owned_by_another_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = tmp_path / "d"
    d.mkdir(mode=0o700)
    _as_other_user(monkeypatch)
    with pytest.raises(PermissionError):
        write_private_atomic(d / "f", b"x", root=tmp_path)


def test_read_refuses_a_hard_linked_file(tmp_path: Path) -> None:
    from gatepath.private_file import read_private_file

    write_private_atomic(tmp_path / "f", b"{}", root=tmp_path)
    os.link(tmp_path / "f", tmp_path / "g")
    with pytest.raises(PermissionError):
        read_private_file(tmp_path / "f", 100, root=tmp_path)


@pytest.mark.parametrize("mode", [0o770, 0o707])
def test_read_refuses_a_foreign_writable_parent(
    tmp_path: Path, mode: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gatepath.private_file import read_private_file

    _group_is(monkeypatch, "staff", [])  # a shared group

    d = tmp_path / "d"
    write_private_atomic(d / "f", b"{}", root=tmp_path)
    os.chmod(d, mode)
    with pytest.raises(PermissionError):
        read_private_file(d / "f", 100, root=tmp_path)


def test_read_missing_file_in_a_foreign_writable_parent_is_still_missing(tmp_path: Path) -> None:
    from gatepath.private_file import read_private_file

    d = tmp_path / "d"
    d.mkdir()
    os.chmod(d, 0o777)
    assert read_private_file(d / "none", 100, root=tmp_path) is None


# ── every directory up to the XDG root is checked; created dirs are 0700 ──


def test_missing_directories_are_created_0700_under_a_permissive_umask(tmp_path: Path) -> None:
    old = os.umask(0o002)
    try:
        write_private_atomic(tmp_path / "state" / "gatepath" / "f", b"x", root=tmp_path / "state")
    finally:
        os.umask(old)
    assert _mode(tmp_path / "state") == 0o700
    assert _mode(tmp_path / "state" / "gatepath") == 0o700


@pytest.mark.parametrize("level", ["root", "middle"])
@pytest.mark.parametrize("mode", [0o775, 0o757])
def test_write_and_read_refuse_a_foreign_writable_ancestor(
    tmp_path: Path, level: str, mode: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gatepath.private_file import read_private_file

    _group_is(monkeypatch, "staff", [])  # a shared group

    root = tmp_path / "state"
    path = root / "gatepath" / "sub" / "f"
    write_private_atomic(path, b"{}", root=root)
    os.chmod(root if level == "root" else root / "gatepath", mode)
    with pytest.raises(PermissionError):
        write_private_atomic(path, b"x", root=root)
    with pytest.raises(PermissionError):
        read_private_file(path, 100, root=root)


def test_a_symlinked_ancestor_is_refused(tmp_path: Path) -> None:
    from gatepath.private_file import read_private_file

    real = tmp_path / "real"
    write_private_atomic(real / "gatepath" / "f", b"{}", root=real)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "gatepath").symlink_to(real / "gatepath")
    with pytest.raises(PermissionError):
        read_private_file(tmp_path / "state" / "gatepath" / "f", 100, root=tmp_path / "state")
    with pytest.raises(PermissionError):
        write_private_atomic(tmp_path / "state" / "gatepath" / "f", b"x", root=tmp_path / "state")


def test_root_must_contain_the_path(tmp_path: Path) -> None:
    from gatepath.private_file import read_private_file

    with pytest.raises(ValueError):
        write_private_atomic(tmp_path / "a" / "f", b"x", root=tmp_path / "b")
    with pytest.raises(ValueError):
        read_private_file(tmp_path / "a" / "f", 100, root=tmp_path / "b")


def test_journal_and_settings_refuse_a_foreign_writable_xdg_root(tmp_path: Path) -> None:
    state = tmp_path / "state"
    save_journal(Journal(), state / "gatepath" / "mac-pins.json")
    os.chmod(state, 0o777)
    with pytest.raises(PermissionError):
        save_journal(Journal(), state / "gatepath" / "mac-pins.json")
    config = tmp_path / "config"
    save_settings(AppSettings(mac_pin_enabled=True), config / "gatepath" / "settings.json")
    os.chmod(config, 0o777)
    assert load_settings(config / "gatepath" / "settings.json") == AppSettings()


def test_created_directories_are_0700_even_when_umask_strips_owner_bits(tmp_path: Path) -> None:
    old = os.umask(0o277)
    try:
        write_private_atomic(tmp_path / "state" / "gatepath" / "f", b"x", root=tmp_path / "state")
    finally:
        os.umask(old)
    assert _mode(tmp_path / "state") == 0o700
    assert _mode(tmp_path / "state" / "gatepath") == 0o700


# ── a user-private group (Debian/Ubuntu umask 002) may have group write ────


def _group_is(monkeypatch: pytest.MonkeyPatch, name: str, members: list[str]) -> None:
    import grp

    import gatepath.private_file as pf

    def fake(gid: int) -> grp.struct_group:
        return grp.struct_group((name, "x", gid, members))

    monkeypatch.setattr(pf.grp, "getgrgid", fake)


def _user_name() -> str:
    import pwd

    return pwd.getpwuid(os.getuid()).pw_name


def _state(tmp_path: Path, mode: int) -> tuple[Path, Path]:
    root = tmp_path / "state"
    path = root / "gatepath" / "f"
    write_private_atomic(path, b"{}", root=root)
    os.chmod(root, mode)
    return root, path


def test_group_writable_dir_of_the_users_private_group_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gatepath.private_file import read_private_file

    _group_is(monkeypatch, _user_name(), [])
    root, path = _state(tmp_path, 0o775)
    write_private_atomic(path, b"[]", root=root)
    assert read_private_file(path, 100, root=root) == b"[]"


@pytest.mark.parametrize(
    ("name", "members"),
    [("staff", []), ("USER_NAME", ["someone-else"]), ("staff", ["USER_NAME", "bob"])],
)
def test_group_writable_dir_of_a_shared_group_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, members: list[str]
) -> None:
    from gatepath.private_file import DirectoryNotPrivate, read_private_file

    user = _user_name()
    _group_is(monkeypatch, name.replace("USER_NAME", user), [m.replace("USER_NAME", user) for m in members])
    root, path = _state(tmp_path, 0o775)
    with pytest.raises(DirectoryNotPrivate) as info:
        read_private_file(path, 100, root=root)
    assert info.value.path == root and info.value.mode == 0o775
    with pytest.raises(DirectoryNotPrivate):
        write_private_atomic(path, b"x", root=root)


def test_world_writable_dir_is_refused_even_for_a_private_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gatepath.private_file import DirectoryNotPrivate

    _group_is(monkeypatch, _user_name(), [])
    root, path = _state(tmp_path, 0o777)
    with pytest.raises(DirectoryNotPrivate):
        write_private_atomic(path, b"x", root=root)


def test_group_writable_dir_whose_group_is_not_the_users_primary_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gatepath.private_file as pf

    _group_is(monkeypatch, _user_name(), [])
    root, path = _state(tmp_path, 0o775)
    real = os.getgid()
    monkeypatch.setattr(pf.os, "getgid", lambda: real + 4242)
    with pytest.raises(pf.DirectoryNotPrivate):
        pf.read_private_file(path, 100, root=root)


def test_check_private_dirs_skips_levels_not_created_yet(tmp_path: Path) -> None:
    from gatepath.private_file import DirectoryNotPrivate, check_private_dirs

    check_private_dirs(tmp_path / "state" / "gatepath" / "f", root=tmp_path / "state")
    (tmp_path / "state").mkdir()
    os.chmod(tmp_path / "state", 0o777)
    with pytest.raises(DirectoryNotPrivate):
        check_private_dirs(tmp_path / "state" / "gatepath" / "f", root=tmp_path / "state")
