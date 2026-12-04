"""Window-side helpers for the NM-triggered consent flow (no widgets owned).

Module-level so ``window.py`` stays small; GLib is imported lazily so this
module imports without GTK.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

from gatepath.portal_monitor import CaptiveInterfaceLookup

logger = logging.getLogger(__name__)

NM_REFUSAL_TEXT = (
    "A VPN is hiding the sign-in page and Gatepath could not open it in an "
    "isolated window. Pause the VPN, then reconnect to the network to sign in."
)


def check_still_valid(
    vpn_active: Callable[[], bool],
    lookup: Optional[CaptiveInterfaceLookup],
    offered: Optional[str],
) -> bool:
    """Blocking (D-Bus, VPN probe): run it on a worker thread. The VPN is still
    up and NM still names the offered interface (with no lookup the
    helper-less refusal path reports it instead)."""
    if not vpn_active():
        return False
    if lookup is None:
        return True
    current = lookup.get_captive_interface()
    return current is not None and (offered is None or current == offered)


def run_in_thread(
    work: Callable[[], bool],
    done: Callable[[Optional[bool]], object],
    is_alive: Callable[[], bool] = lambda: True,
) -> None:
    """Run *work* off the GTK thread and deliver ``done(result)`` on it.

    ``result`` is ``None`` if *work* raised. Nothing is delivered once the
    window is gone (*is_alive* False), as ``_show_mac_warning`` does.
    """
    from gi.repository import GLib  # noqa: PLC0415

    def target() -> None:
        try:
            result: Optional[bool] = work()
        except Exception:  # noqa: BLE001
            logger.exception("NM click-time check raised")
            result = None

        def deliver() -> bool:
            if is_alive():
                done(result)
            return False

        GLib.idle_add(deliver)

    threading.Thread(target=target, name="gatepath-nm-check", daemon=True).start()


def show_notice(banner, text: str) -> None:  # type: ignore[no-untyped-def]
    """Neutral one-line notice on an Adw.Banner (the escaped text is markup)."""
    from gi.repository import GLib  # noqa: PLC0415

    banner.set_title(GLib.markup_escape_text(text))
    banner.set_revealed(True)
