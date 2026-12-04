"""Stage 2 (NOT WIRED): typed NetworkManager call errors for the MAC pin.

Only the D-Bus error NAME is kept and logged, never the message text, which
can echo profile contents. :py:class:`NMRejected` is the one class that
means "definitely not applied"; every other failure of a write is ambiguous.
"""

from __future__ import annotations

import logging

logger = logging.getLogger("gatepath.nm_profile_pin")


class NMCallError(Exception):
    """A NetworkManager D-Bus call failed. Carries only the D-Bus error name,
    never the message text."""

    def __init__(self, dbus_name: str) -> None:
        super().__init__(dbus_name)
        self.dbus_name = dbus_name


class NMRejected(NMCallError):
    """NM replied with an explicit refusal (permission denied, invalid
    arguments): the call was definitely not applied. A timeout or lost reply
    is NOT a rejection."""


class ConnectionNotFound(NMCallError):
    """``GetConnectionByUuid``: no such profile (it was deleted)."""


def log_nm_error(action: str, exc: Exception) -> None:
    """Log the failure's type and D-Bus name only; never ``exc`` itself."""
    name = exc.dbus_name if isinstance(exc, NMCallError) else ""
    logger.warning("MAC pin: %s failed: %s %s", action, type(exc).__name__, name)
