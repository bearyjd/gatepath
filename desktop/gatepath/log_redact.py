"""Log redaction for URLs. Stdlib only.

A captive portal's URL, and URLs its pages load, often carry the client's MAC,
IP or a session token in the path or query. Logs at INFO and above get
:py:func:`url_host` (scheme and host); the full URL goes to DEBUG only. Guarded
by ``tests/test_portal_url_log_privacy.py``.
"""

from __future__ import annotations

from urllib.parse import urlsplit


def url_host(url: object) -> str:
    """``scheme://host`` of *url*; never raises, never returns path or query."""
    try:
        parts = urlsplit(str(url))
        return f"{parts.scheme}://{parts.hostname or ''}"
    except ValueError:
        return "<unparseable>"
