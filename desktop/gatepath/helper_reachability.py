"""Can the netns helper be reached right now? Asked before every NM offer.

``NetnsClient.connect()`` only builds a lazy proxy, so its success says nothing
about the bus or the helper. This check asks the bus daemon itself (never the
helper) whether the helper's name has an owner or is D-Bus-activatable. Neither
call starts the helper or involves polkit.

Fails closed: no ``gi``, no bus, an error reply or a call that times out all
read as unreachable. The timeout covers the two calls, not connecting: a bus
that accepts the connection but never authenticates blocks here, as it already
blocks the NM lookup that runs first over the same shared connection. "Activatable" means a service file is installed, not that the
helper will start; a start failure is still caught when the user clicks "Open".

Flatpak: ``xdg-dbus-proxy`` answers both calls for names the sandbox may see,
so the existing ``--system-talk-name`` grant for the helper is enough
(``test_helper_reachability_bus.py`` runs the real proxy).

Blocking D-Bus calls: use only from the monitor's worker thread, never from the
GTK main loop. ``gi`` is imported lazily.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from gatepath.netns_client import BUS_NAME

logger = logging.getLogger(__name__)

_DBUS_NAME = "org.freedesktop.DBus"
_DBUS_PATH = "/org/freedesktop/DBus"
_TIMEOUT_MS = 2000


def _system_bus() -> Any:
    from gi.repository import Gio  # noqa: PLC0415

    return Gio.bus_get_sync(Gio.BusType.SYSTEM, None)


class HelperReachability:
    """Callable predicate, evaluated afresh on every call.

    No result is cached, so a helper that appears or goes away after start-up
    is noticed by the next check. *connect* returns a Gio connection.
    """

    def __init__(self, connect: Callable[[], Any] = _system_bus) -> None:
        self._connect = connect
        self._last: Optional[bool] = None

    def __call__(self) -> bool:
        detail = "name neither owned nor activatable"
        try:
            reachable = self._query(self._connect())
        except Exception as exc:  # noqa: BLE001 — any failure means unreachable
            reachable = False
            detail = str(exc)
        if reachable is not self._last:  # polled: log changes only
            self._last = reachable
            if reachable:
                logger.info("netns helper reachable; NM-triggered offers enabled")
            else:
                logger.info(
                    "netns helper not reachable (%s); no NM-triggered offers", detail
                )
        return reachable

    @staticmethod
    def _query(connection: Any) -> bool:
        from gi.repository import Gio, GLib  # noqa: PLC0415

        def ask(method: str, args: Any, reply: str) -> Any:
            return connection.call_sync(
                _DBUS_NAME, _DBUS_PATH, _DBUS_NAME, method, args,
                GLib.VariantType.new(reply), Gio.DBusCallFlags.NO_AUTO_START,
                _TIMEOUT_MS, None,
            ).unpack()[0]

        if ask("NameHasOwner", GLib.Variant("(s)", (BUS_NAME,)), "(b)"):
            return True
        return BUS_NAME in ask("ListActivatableNames", None, "(as)")
