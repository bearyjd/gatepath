"""Gio system-bus transport for :py:mod:`gatepath.nm_profile_pin`. NOT WIRED.

Why Gio and not dasbus (which the read-only NM code uses): ``Update2``
replaces the WHOLE profile, so every value ``GetSettings`` returned must go
back with its exact D-Bus type (``ssid`` is ``ay``, ``address-data`` is
``aa{sv}``, ...). dasbus unpacks replies into plain Python and loses those
types. Here ``GetSettings`` is split only down to the ``{section: {key:
GLib.Variant}}`` level, so each value stays a typed variant and is sent back
untouched.

UNVERIFIED on real NetworkManager: the round-trip is tested against GLib's
own variant encoding only; whether NM accepts every profile re-sent this way,
and which polkit action/default applies to the user session, have not been
checked (``docs/BLOCKERS.md``). ``gi`` is imported lazily.

Every call is a blocking ``call_sync`` with a 5 s timeout, and one
``read_source`` makes about ten of them, so a stuck NetworkManager can block
the caller for close to a minute. Never call this from the GTK main loop:
the future wiring must run it in a worker thread with an overall time bound.
"""

from __future__ import annotations

from typing import Any, Optional

from gatepath.nm_profile_pin import ConnectionNotFound, NMCallError, NMRejected

_NM = "org.freedesktop.NetworkManager"
_NM_PATH = "/org/freedesktop/NetworkManager"
_SETTINGS_PATH = "/org/freedesktop/NetworkManager/Settings"
_PROPS = "org.freedesktop.DBus.Properties"
_TIMEOUT_MS = 5000
_INVALID_CONNECTION = "org.freedesktop.NetworkManager.Settings.InvalidConnection"
#: Error replies that mean NM refused the call outright, so it was NOT applied.
#: Names from NM's settings error domain and the D-Bus spec; unverified
#: against a real polkit denial (docs/BLOCKERS.md).
_REJECTIONS = frozenset({
    "org.freedesktop.NetworkManager.Settings.PermissionDenied",
    "org.freedesktop.NetworkManager.Settings.InvalidArguments",
    "org.freedesktop.NetworkManager.Settings.InvalidSetting",
    "org.freedesktop.NetworkManager.Settings.NotSupported",
    "org.freedesktop.NetworkManager.Settings.ReadOnlyConnection",
    "org.freedesktop.DBus.Error.AccessDenied",
    "org.freedesktop.DBus.Error.InvalidArgs",
})


def _glib() -> Any:
    from gi.repository import GLib  # noqa: PLC0415

    return GLib


def split_settings(variant: Any) -> dict:
    """``a{sa{sv}}`` variant -> ``{section: {key: typed GLib.Variant}}``."""
    result: dict = {}
    for i in range(variant.n_children()):
        entry = variant.get_child_value(i)
        section = entry.get_child_value(0).get_string()
        inner = entry.get_child_value(1)
        values = {}
        for j in range(inner.n_children()):
            item = inner.get_child_value(j)
            values[item.get_child_value(0).get_string()] = item.get_child_value(1).get_variant()
        result[section] = values
    return result


def update2_args(settings: dict, flags: int) -> Any:
    """Build the ``(a{sa{sv}}ua{sv})`` argument tuple for ``Update2``."""
    return _glib().Variant("(a{sa{sv}}ua{sv})", (settings, flags, {}))


def _typed_error(exc: Any) -> NMCallError:
    """Map a GLib error to a typed error carrying only its name (no message)."""
    from gi.repository import Gio  # noqa: PLC0415

    name = Gio.DBusError.get_remote_error(exc) or f"{exc.domain}:{exc.code}"
    if name == _INVALID_CONNECTION:
        return ConnectionNotFound(name)
    if name in _REJECTIONS:
        return NMRejected(name)
    return NMCallError(name)


class GioNMTransport:
    def __init__(self, connection: Optional[Any] = None) -> None:
        self._connection = connection

    def _bus(self) -> Any:
        if self._connection is None:
            from gi.repository import Gio  # noqa: PLC0415

            self._connection = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        return self._connection

    def _call(self, path: str, iface: str, method: str, args: Any, reply: str) -> Any:
        from gi.repository import Gio  # noqa: PLC0415

        try:
            return self._bus().call_sync(
                _NM, path, iface, method, args, _glib().VariantType.new(reply),
                Gio.DBusCallFlags.NONE, _TIMEOUT_MS, None,
            )
        except _glib().Error as exc:
            raise _typed_error(exc) from None

    def device_path(self, interface: str) -> str:
        args = _glib().Variant("(s)", (interface,))
        return self._call(_NM_PATH, _NM, "GetDeviceByIpIface", args, "(o)").unpack()[0]

    def device_paths(self) -> list[str]:
        return list(self._call(_NM_PATH, _NM, "GetDevices", None, "(ao)").unpack()[0])

    def get_property(self, path: str, interface: str, name: str) -> object:
        args = _glib().Variant("(ss)", (interface, name))
        return self._call(path, _PROPS, "Get", args, "(v)").unpack()[0]

    def connection_path_by_uuid(self, uuid: str) -> str:
        args = _glib().Variant("(s)", (uuid,))
        reply = self._call(_SETTINGS_PATH, f"{_NM}.Settings", "GetConnectionByUuid", args, "(o)")
        return reply.unpack()[0]

    def get_settings(self, path: str) -> dict:
        reply = self._call(path, f"{_NM}.Settings.Connection", "GetSettings", None, "(a{sa{sv}})")
        return split_settings(reply.get_child_value(0))

    def unpack(self, value: object) -> object:
        unpack = getattr(value, "unpack", None)
        return unpack() if callable(unpack) else value

    def pack_string(self, value: str) -> object:
        return _glib().Variant("s", value)

    def update2(self, path: str, settings: dict, flags: int) -> None:
        self._call(
            path, f"{_NM}.Settings.Connection", "Update2", update2_args(settings, flags), "(a{sv})"
        )
