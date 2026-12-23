"""Test helper: a second Gatepath "instance" in a REAL separate process.

Run as a script it answers one JSON command per line on stdin. The parent side
is :py:class:`Instance`. NetworkManager is a JSON file both processes share
(profile uuid to its current MAC setting), so a revert made by one process is
visible to the other. Stage 2 names are looked up per command, so the tests
that only need ``record_pin`` and ``recover_from_file`` can also be run
against the code before the lock existed, to show that they fail there.
"""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Optional

_DESKTOP = Path(__file__).resolve().parent.parent
if str(_DESKTOP) not in sys.path:
    sys.path.insert(0, str(_DESKTOP))

from gatepath import mac_pin_journal_write as journal_write  # noqa: E402
from gatepath.mac_pin_clock import SYSTEM_CLOCK  # noqa: E402
from gatepath.mac_pin_journal import new_entry  # noqa: E402
from gatepath.mac_pin_recovery import recover_from_file  # noqa: E402
from gatepath.nm_profile_pin import (  # noqa: E402
    ProfileState,
    ReadOutcome,
    RevertOutcome,
    RevertResult,
)

MAC = "02:00:5e:10:00:01"
BOOT = "c0ffee00-1111-4222-8333-444455556666"
_REPLY_TIMEOUT = 60.0


def profile(number: int) -> str:
    return f"3f2504e0-4f89-41d3-9a0c-{number:012x}"


class SharedNM:
    """A ProfilePinner over one JSON file per profile."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.on_read: Callable[[str], None] = lambda _uuid: None

    def set(self, uuid: str, value: Optional[str]) -> None:
        (self.directory / uuid).write_text(json.dumps(value))

    def get(self, uuid: str) -> Optional[str]:
        return json.loads((self.directory / uuid).read_text())

    def read_state(self, uuid: str) -> ProfileState:
        self.on_read(uuid)
        return ProfileState(ReadOutcome.OK, uuid, self.get(uuid), True)

    def revert(
        self, settings_path: str, matches: Callable[[Optional[str]], bool],
        original: Optional[str], *, unsaved_flag_verified: bool = False,
    ) -> RevertResult:
        if not matches(self.get(settings_path)):
            return RevertResult(RevertOutcome.VALUE_CHANGED)
        self.set(settings_path, original)
        return RevertResult(RevertOutcome.REVERTED)


class Instance:
    """The parent's handle on one child process. Every wait is bounded."""

    def __init__(self, journal: Path, nm: Path) -> None:
        self.process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), str(journal), str(nm)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        self._buffer = b""
        assert self.reply() == "ready"

    def send(self, *command: Any) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(command).encode() + b"\n")
        self.process.stdin.flush()

    def reply(self) -> Any:
        assert self.process.stdout is not None
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            while b"\n" not in self._buffer:
                assert selector.select(_REPLY_TIMEOUT), "the other instance did not answer"
                chunk = os.read(self.process.stdout.fileno(), 65536)
                assert chunk, "the other instance exited"
                self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return json.loads(line)

    def ask(self, *command: Any) -> Any:
        self.send(*command)
        return self.reply()

    def kill(self) -> None:
        """SIGKILL: no cleanup code runs in the child."""
        self.process.kill()
        self.process.wait(timeout=_REPLY_TIMEOUT)
        for stream in (self.process.stdin, self.process.stdout):
            if stream is not None:
                stream.close()


class _Child:
    def __init__(self, journal: Path, nm: Path) -> None:
        self.journal = journal
        self.nm = SharedNM(nm)
        self.pins: dict[str, Any] = {}
        self.locks: list[Any] = []
        # The contention tests are about lost entries, not timing: a slow disk
        # on a busy runner must not turn a wait into a refusal here.
        journal_write.JOURNAL_LOCK_TIMEOUT = 50.0

    def record(self, *uuids: str) -> list[str]:
        """What the executor does for WRITE_JOURNAL then PIN."""
        statuses = []
        for uuid in uuids:
            entry = new_entry(uuid, BOOT, MAC, "random", clock=SYSTEM_CLOCK)
            result = journal_write.record_pin(self.journal, entry)
            if result.status is journal_write.JournalWrite.OK:
                self.nm.set(uuid, MAC)
                self.pins[uuid] = getattr(result, "pin", None)
            statuses.append(result.status.value)
        return statuses

    def confirm(self, *uuids: str) -> list[bool]:
        return [journal_write.confirm_pin(self.pins[u], unsaved_flag_verified=True) for u in uuids]

    def clear(self, *uuids: str) -> list[bool]:
        return [journal_write.clear_pin(self.pins.pop(u)) for u in uuids]

    def release(self, *uuids: str) -> None:
        for uuid in uuids:
            journal_write.release_pin(self.pins.pop(uuid))

    def recover(self) -> dict[str, str]:
        report = recover_from_file(self.journal, BOOT, self.nm, clock=SYSTEM_CLOCK)
        return {r.profile_uuid: r.status.value for r in report.results}

    def hold(self, lock_file: str) -> None:
        from gatepath.private_lock import acquire_lock

        path = Path(lock_file)
        self.locks.append(acquire_lock(path, root=path.parent, timeout=5))


def _serve(child: _Child) -> None:
    print(json.dumps("ready"), flush=True)
    for line in sys.stdin:
        name, *args = json.loads(line)
        print(json.dumps(getattr(child, name)(*args)), flush=True)


if __name__ == "__main__":
    _serve(_Child(Path(sys.argv[1]), Path(sys.argv[2])))
