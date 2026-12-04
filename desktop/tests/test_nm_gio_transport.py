"""GLib-variant round-trip for gatepath.nm_gio_transport (no bus, no NM).

Proves only that the split/rebuild keeps each value's D-Bus type and that the
pinner's dict reaches Update2's argument with ``s`` for the pin and no
``cloned-mac-address``. Whether real NetworkManager accepts it is unverified.
"""

from __future__ import annotations

import pytest

GLib = pytest.importorskip("gi.repository.GLib")

from gatepath.nm_gio_transport import GioNMTransport, split_settings, update2_args  # noqa: E402
from gatepath.nm_profile_pin import PIN_UPDATE2_FLAGS, _with_assigned  # noqa: E402

V = GLib.Variant
MAC = "02:00:5e:10:00:01"


def _profile() -> object:
    return V(
        "a{sa{sv}}",
        {
            "connection": {"id": V("s", "Cafe"), "autoconnect": V("b", True), "timestamp": V("t", 7)},
            "802-11-wireless": {
                "ssid": V("ay", b"Cafe"),
                "assigned-mac-address": V("s", "random"),
                "cloned-mac-address": V("ay", b"\x02\x00\x5e\x10\x00\x01"),
                "seen-bssids": V("as", ["00:00:5e:00:53:01"]),
            },
            "ipv4": {
                "method": V("s", "auto"),
                "address-data": V("aa{sv}", []),
                "dns": V("au", [1]),
            },
        },
    )


def test_split_keeps_typed_variants() -> None:
    split = split_settings(_profile())
    assert split["802-11-wireless"]["ssid"].get_type_string() == "ay"
    assert split["ipv4"]["address-data"].get_type_string() == "aa{sv}"
    assert split["connection"]["timestamp"].get_type_string() == "t"


def test_pin_dict_round_trips_into_update2_args() -> None:
    t = GioNMTransport(connection=object())
    pinned = _with_assigned(split_settings(_profile()), t.pack_string(MAC))
    args = update2_args(pinned, PIN_UPDATE2_FLAGS)
    assert args.get_type_string() == "(a{sa{sv}}ua{sv})"
    settings = split_settings(args.get_child_value(0))
    wireless = settings["802-11-wireless"]
    assert wireless["assigned-mac-address"].get_type_string() == "s"
    assert wireless["assigned-mac-address"].get_string() == MAC
    assert "cloned-mac-address" not in wireless
    assert wireless["ssid"].get_type_string() == "ay"
    assert settings["ipv4"]["dns"].get_type_string() == "au"
    assert args.get_child_value(1).get_uint32() == 0x42


def test_unpack_and_pack() -> None:
    t = GioNMTransport(connection=object())
    assert t.unpack(V("s", "x")) == "x"
    assert t.unpack("plain") == "plain"
    assert t.pack_string("random").get_type_string() == "s"


class _RaisingConnection:
    def __init__(self, error: object) -> None:
        self.error = error

    def call_sync(self, *args: object) -> object:
        raise self.error


def test_invalid_connection_maps_to_connection_not_found() -> None:
    from gi.repository import Gio

    from gatepath.nm_profile_pin import ConnectionNotFound

    err = Gio.DBusError.new_for_dbus_error(
        "org.freedesktop.NetworkManager.Settings.InvalidConnection", "No connection with the UUID was found."
    )
    with pytest.raises(ConnectionNotFound):
        GioNMTransport(connection=_RaisingConnection(err)).connection_path_by_uuid("u")


def test_other_dbus_errors_map_to_nm_call_error_with_name_only() -> None:
    from gi.repository import Gio

    from gatepath.nm_profile_pin import ConnectionNotFound, NMCallError

    err = Gio.DBusError.new_for_dbus_error("org.freedesktop.NetworkManager.PermissionDenied", "secret detail")
    with pytest.raises(NMCallError) as info:
        GioNMTransport(connection=_RaisingConnection(err)).device_path("wlan0")
    assert not isinstance(info.value, ConnectionNotFound)
    assert info.value.dbus_name == "org.freedesktop.NetworkManager.PermissionDenied"
    assert "secret" not in str(info.value)


@pytest.mark.parametrize(
    "name",
    [
        "org.freedesktop.NetworkManager.Settings.PermissionDenied",
        "org.freedesktop.NetworkManager.Settings.InvalidArguments",
        "org.freedesktop.NetworkManager.Settings.InvalidSetting",
        "org.freedesktop.DBus.Error.AccessDenied",
        "org.freedesktop.DBus.Error.InvalidArgs",
    ],
)
def test_explicit_rejections_map_to_nm_rejected(name: str) -> None:
    from gi.repository import Gio

    from gatepath.nm_profile_pin import NMRejected

    err = Gio.DBusError.new_for_dbus_error(name, "denied")
    with pytest.raises(NMRejected):
        GioNMTransport(connection=_RaisingConnection(err)).update2("/s/1", {}, 0x42)


def test_timeout_is_not_a_rejection() -> None:
    from gi.repository import Gio, GLib

    from gatepath.nm_profile_pin import NMCallError, NMRejected

    err = GLib.Error.new_literal(Gio.io_error_quark(), "Timeout was reached", int(Gio.IOErrorEnum.TIMED_OUT))
    with pytest.raises(NMCallError) as info:
        GioNMTransport(connection=_RaisingConnection(err)).update2("/s/1", {}, 0x42)
    assert not isinstance(info.value, NMRejected)


@pytest.mark.parametrize(
    "name",
    [
        "org.freedesktop.DBus.Error.NoReply",
        "org.freedesktop.DBus.Error.ServiceUnknown",
        "org.freedesktop.DBus.Error.Disconnected",
        "org.freedesktop.DBus.Error.TimedOut",
        "org.freedesktop.DBus.Error.Timeout",
        "org.freedesktop.NetworkManager.Settings.Failed",
        "org.freedesktop.DBus.Error.Failed",
    ],
)
def test_lost_or_unknown_outcomes_never_map_to_nm_rejected(name: str) -> None:
    from gi.repository import Gio

    from gatepath.nm_profile_pin import NMCallError, NMRejected

    err = Gio.DBusError.new_for_dbus_error(name, "lost")
    with pytest.raises(NMCallError) as info:
        GioNMTransport(connection=_RaisingConnection(err)).update2("/s/1", {}, 0x42)
    assert not isinstance(info.value, NMRejected)
    assert info.value.dbus_name == name


def test_every_call_uses_no_interactive_authorization() -> None:
    from gi.repository import Gio

    class Recording:
        def __init__(self) -> None:
            self.flags: list[object] = []

        def call_sync(self, *args: object) -> object:
            self.flags.append(args[6])
            raise Gio.DBusError.new_for_dbus_error("org.freedesktop.DBus.Error.NoReply", "x")

    conn = Recording()
    with pytest.raises(Exception):
        GioNMTransport(connection=conn).update2("/s/1", {}, 0x42)
    assert conn.flags == [Gio.DBusCallFlags.NONE]
