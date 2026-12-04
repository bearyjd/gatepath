"""Portal WebView runner subprocess (Phase 5c.2).

This module is invoked by the helper via `execv` AFTER it has setns'd into
the gatepath netns and dropped privilege to the calling user's UID. The
process inherits the netns via spawn, so all WebKit network requests go
through the captive interface — kernel-enforced, no leakage to the host
VPN regardless of what WebKit's network process decides to do.

The runner does NOT talk to the helper. Communication back to the parent
Gatepath process is via process exit code (and stderr captured by the
helper for the journal):

  - exit 0  → window closed cleanly (user-dismiss or sign-in complete)
  - exit 1  → portal URL failed to parse or load
  - exit 2  → required GTK/WebKit modules unavailable

Top-level imports stay stdlib only so the argv-validation / URL-parsing
surface is testable without GTK. The actual GTK + WebKit imports happen
inside :py:func:`run_window`.

Invocation contract: ``portal-webview-runner <portal_url>``.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Optional
from urllib.parse import urlparse

# Pure (stdlib-only) module — safe at top level, keeps the no-GTK import
# contract above intact.
from gatepath.log_redact import url_host
from gatepath.portal_load_error import PortalLoadError
from gatepath.portal_observations import (
    PortalObservations,
    observations_path,
    write_observations,
)
from gatepath.ui.portal_error_panel import build_error_panel

logger = logging.getLogger(__name__)


def parse_argv(argv: list[str]) -> Optional[str]:
    """Validate and extract the portal URL from process argv.

    Mirrors the helper's URL gate: only ``http`` / ``https`` schemes are
    accepted, no control bytes, length-bounded. The helper validates
    before exec but we re-check in the spawned process so a future
    refactor can't accidentally widen the surface.

    Returns the URL string on success, ``None`` on validation failure.
    Caller is expected to exit non-zero when ``None`` is returned.
    """
    if len(argv) != 2:
        logger.error("expected exactly one argument (portal URL); got %d", len(argv) - 1)
        return None

    raw = argv[1]
    if len(raw) > 4096:
        logger.error("portal URL exceeds 4096 bytes")
        return None
    for byte in raw.encode("utf-8", errors="surrogateescape"):
        if byte < 0x20 or byte == 0x7F:
            logger.error("portal URL contains control byte 0x%02X", byte)
            return None

    try:
        parsed = urlparse(raw)
    except ValueError as exc:
        logger.error("portal URL parse failed: %s", exc)
        return None

    if parsed.scheme not in {"http", "https"}:
        logger.error("portal URL scheme '%s' not allowed", parsed.scheme)
        return None
    if not parsed.netloc:
        logger.error("portal URL has no netloc")
        return None
    return raw


def run_window(portal_url: str) -> int:
    """Open the portal WebView and run the GTK main loop.

    Returns the exit code. Imports gi/GTK/WebKit inside the function so
    the module stays importable without PyGObject.

    Exit codes:
      - 0 — window closed cleanly
      - 1 — load failed
      - 2 — GTK or WebKit unavailable
    """
    try:
        import gi  # noqa: PLC0415

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gtk  # noqa: PLC0415
    except (ImportError, ValueError) as exc:
        logger.error("GTK/Adw unavailable: %s", exc)
        return 2

    try:
        from gatepath.portal_webview import make_webview  # noqa: PLC0415
    except ImportError as exc:
        logger.error("portal_webview unavailable: %s", exc)
        return 2

    blocked_count = {"nav": 0, "resource": 0, "tls_bypass": 0}

    def on_blocked_nav(url: str) -> None:
        blocked_count["nav"] += 1
        logger.info("blocked off-domain nav: %s", url_host(url))
        logger.debug("blocked off-domain nav URL: %s", url)

    def on_blocked_resource(url: str) -> None:
        blocked_count["resource"] += 1
        logger.info("blocked tracker resource: %s", url_host(url))
        logger.debug("blocked tracker resource URL: %s", url)

    def on_tls_cert_bypassed(host: str) -> None:
        # A trust grant, not an observation: the session is about to render a
        # page whose certificate did not validate. Logged at warning level so
        # it stands out in a support bundle.
        blocked_count["tls_bypass"] += 1
        logger.warning("TLS certificate error bypassed for portal host %s", host)

    # The window doesn't exist yet when make_webview() is called, so a failure
    # during the very first load has to be held until do_activate() builds the
    # toolbar. Without this the earliest (and most likely) failure would be the
    # one the user never sees.
    ui_state: dict = {"toolbar": None, "pending": None}

    def render_error(toolbar_view: object, err: PortalLoadError) -> None:
        def _retry() -> None:
            ui_state["pending"] = None
            toolbar_view.set_content(webview)  # type: ignore[attr-defined]
            webview.load_uri(portal_url)  # type: ignore[attr-defined]

        page = build_error_panel(err, on_retry=_retry)
        toolbar_view.set_content(page)  # type: ignore[attr-defined]

    def on_load_error(err: PortalLoadError) -> None:
        logger.warning("portal load error: %s (%s)", err.kind.value, err.technical_detail)
        toolbar_view = ui_state["toolbar"]
        if toolbar_view is None:
            ui_state["pending"] = err
            return
        render_error(toolbar_view, err)

    try:
        webview = make_webview(
            initial_url=portal_url,
            on_blocked_nav=on_blocked_nav,
            on_blocked_resource=on_blocked_resource,
            on_load_error=on_load_error,
            on_tls_cert_bypassed=on_tls_cert_bypassed,
        )
    except ImportError as exc:
        logger.error("WebKit unavailable: %s", exc)
        return 2

    exit_code_holder = {"code": 0}

    class RunnerApp(Adw.Application):
        def __init__(self) -> None:
            super().__init__(application_id="com.ventouxlabs.Gatepath.PortalRunner")

        def do_activate(self) -> None:  # type: ignore[override]
            window = Adw.ApplicationWindow(application=self)
            window.set_title("Gatepath: Captive Portal Sign-in")
            window.set_default_size(900, 650)
            toolbar = Adw.ToolbarView()
            toolbar.add_top_bar(Adw.HeaderBar())
            toolbar.set_content(webview)
            ui_state["toolbar"] = toolbar
            pending = ui_state["pending"]
            if pending is not None:
                # The first load already failed before this window existed.
                render_error(toolbar, pending)
            window.set_content(toolbar)
            window.connect("close-request", self._on_close)
            window.present()

        def _on_close(self, *_args: object) -> bool:
            # Returning False allows the window to close.
            return False

    app = RunnerApp()
    rc = app.run([])
    if rc != 0:
        logger.error("GTK app exited with rc=%d", rc)
        exit_code_holder["code"] = 1
    logger.info(
        "runner exiting code=%d (off-domain nav=%d, tracker resources=%d, "
        "tls cert bypasses=%d)",
        exit_code_holder["code"],
        blocked_count["nav"],
        blocked_count["resource"],
        blocked_count["tls_bypass"],
    )
    # Hand the counts to the app so they reach the audit log — without this
    # they die with this process and every counter is written as 0 (#123).
    write_observations(
        observations_path(os.environ.get("XDG_RUNTIME_DIR")),
        PortalObservations(
            off_domain_navigations=blocked_count["nav"],
            tracker_resources=blocked_count["resource"],
            tls_cert_errors_bypassed=blocked_count["tls_bypass"],
        ),
    )
    return exit_code_holder["code"]


def main(argv: list[str]) -> int:
    """Entry point. Returns the exit code instead of calling ``sys.exit``
    directly so tests can drive the parsing path without exiting pytest.
    """
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    portal_url = parse_argv(argv)
    if portal_url is None:
        return 1
    return run_window(portal_url)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
