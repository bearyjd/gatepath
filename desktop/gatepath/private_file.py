"""Atomic, owner-only file writes for small app state files.

Shared by :py:mod:`gatepath.app_settings` and :py:mod:`gatepath.mac_pin_journal`.
The file is written to a fresh temporary name created with ``O_EXCL`` and mode
0600, flushed to disk, then renamed over the target, so a reader never sees a
half-written file and the content is never world- or group-readable, not even
briefly. The parent directory is created 0700 if missing.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

_MODE = 0o600


def write_private_atomic(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data`` atomically, mode 0600. Raises OSError."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, _MODE)
    try:
        # The open() mode is filtered by the umask and ACLs; set it explicitly
        # before any data is written so the result never depends on either.
        os.fchmod(fd, _MODE)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
