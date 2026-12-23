"""Helper reachability against a real ``dbus-daemon`` (private, this test only).

``test_app_offer`` runs the app's own wiring (``_try_build_isolation`` and
``_monitor_starter``) in a subprocess whose *system* bus is the private one, so
the lazy-proxy bug is reproduced end to end: a bus without the helper must
produce no offer. The NM reading is faked as captive, so the dead-socket case
checks only that this check fails closed: in the real app NM is read over the
same bus and could not report a portal either. The Flatpak cases put the real ``xdg-dbus-proxy``
in front with exactly the names the manifest grants.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Iterator, Optional

import pytest

from gatepath.helper_reachability import HelperReachability
from gatepath.netns_client import BUS_NAME

# Skips this module too when gi or dbus-daemon is missing.
from tests.test_nm_device_signals_gio_bus import Gio, GLib, _connect, _spawn_bus, _stop

MANIFEST = Path(__file__).resolve().parents[1] / "com.ventouxlabs.Gatepath.yml"

_CONFIG = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:dir={dir}</listen>
  <auth>EXTERNAL</auth>
  <servicedir>{services}</servicedir>
  <policy context="default">
    <allow send_destination="*"/>
    <allow receive_sender="*"/>
    <allow own="*"/>
  </policy>
</busconfig>
"""


def _bus_call(conn, method: str, args):  # type: ignore[no-untyped-def]
    return conn.call_sync(
        "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
        method, args, None, Gio.DBusCallFlags.NONE, 5000, None,
    )


class _Bus:
    def __init__(self, address: str, services: Path, marker: Path, pid: int) -> None:
        self.address = address
        self.pid = pid
        self.marker = marker  # created if the "helper" is ever started
        self._services = services
        self._conns: list = []

    def connect(self, address: Optional[str] = None):  # type: ignore[no-untyped-def]
        conn = _connect(address or self.address)
        self._conns.append(conn)
        return conn

    def own_helper(self):  # type: ignore[no-untyped-def]
        conn = self.connect()
        _bus_call(conn, "RequestName", GLib.Variant("(su)", (BUS_NAME, 4)))
        return conn

    def release_helper(self, conn) -> None:  # type: ignore[no-untyped-def]
        _bus_call(conn, "ReleaseName", GLib.Variant("(s)", (BUS_NAME,)))

    def install_helper(self) -> None:
        touch = shutil.which("touch")
        (self._services / f"{BUS_NAME}.service").write_text(
            f"[D-BUS Service]\nName={BUS_NAME}\nExec={touch} {self.marker}\n"
        )
        _bus_call(self.connect(), "ReloadConfig", None)

    def close(self) -> None:
        for conn in self._conns:
            if not conn.is_closed():
                conn.close_sync(None)


@pytest.fixture()
def bus(tmp_path) -> Iterator[_Bus]:  # type: ignore[no-untyped-def]
    services = tmp_path / "services"
    services.mkdir()
    config = tmp_path / "bus.conf"
    config.write_text(_CONFIG.format(dir=tmp_path, services=services))
    daemon, address = _spawn_bus(
        ["dbus-daemon", "--nofork", "--print-address=1", f"--config-file={config}"]
    )
    if address is None:
        pytest.skip("dbus-daemon printed no address within 5 s")
    private = _Bus(address, services, tmp_path / "started", daemon.pid)
    try:
        yield private
    finally:
        private.close()
        _stop(daemon)


def test_neither_owned_nor_activatable_is_unreachable(bus: _Bus) -> None:
    assert HelperReachability(bus.connect)() is False


def test_helper_appearing_and_going_away_is_followed(bus: _Bus) -> None:
    conn = bus.connect()
    check = HelperReachability(lambda: conn)
    assert check() is False

    owner = bus.own_helper()
    assert check() is True

    bus.release_helper(owner)
    assert check() is False


def test_activatable_helper_is_reachable_and_not_started(bus: _Bus) -> None:
    bus.install_helper()

    assert HelperReachability(bus.connect)() is True
    time.sleep(0.3)  # an activation would have run by now
    assert not bus.marker.exists()

    # Not vacuous: a real activation does leave the marker.
    with pytest.raises(GLib.Error):  # `touch` exits without owning the name
        _bus_call(
            bus.connect(), "StartServiceByName", GLib.Variant("(su)", (BUS_NAME, 0))
        )
    assert bus.marker.exists()


def test_a_connection_that_died_is_unreachable(bus: _Bus) -> None:
    bus.own_helper()
    conn = bus.connect()
    conn.close_sync(None)

    assert HelperReachability(lambda: conn)() is False


def test_a_bus_that_stops_answering_times_out_as_unreachable(bus: _Bus) -> None:
    bus.own_helper()
    conn = bus.connect()
    check = HelperReachability(lambda: conn)
    assert check() is True

    os.kill(bus.pid, signal.SIGSTOP)
    try:
        started = time.monotonic()
        assert check() is False
        elapsed = time.monotonic() - started
    finally:
        os.kill(bus.pid, signal.SIGCONT)

    assert 1 < elapsed < 10  # the 2 s call timeout, not GDBus's 25 s default


# ── the app's wiring, in a process whose system bus is the private one ──────

_APP = """
import sys
from gatepath.app import _monitor_starter, _try_build_isolation
from gatepath.nm_retrigger_gate import CaptiveReading, CaptiveState

isolation, lookup = _try_build_isolation()
assert isolation is not None and lookup is not None, "client not configured"
lookup.read_captive_state = lambda: CaptiveReading(CaptiveState.CAPTIVE, "wlan0")

class Signals:
    def subscribe(self, callback, recheck=None):
        self.callback = callback
        return type("Sub", (), {"unsubscribe": lambda self: None})()

signals = Signals()
events = []
monitor = _monitor_starter(lookup)(
    lambda url: events.append("plain"),
    probe_url="http://127.0.0.1:1/",
    signals_factory=lambda: signals,
    vpn_active=lambda: True,
    on_nm_triggered=lambda item: events.append("offer"),
)
signals.callback()
monitor._worker.join(20)
assert not monitor._worker.is_alive()
monitor.stop()
print("EVENTS", events)
"""


def _app_events(address: str) -> str:
    pytest.importorskip("dasbus")
    desktop = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", _APP],
        capture_output=True,
        text=True,
        timeout=60,
        env={
            **os.environ,
            "PYTHONPATH": str(desktop),
            "DBUS_SYSTEM_BUS_ADDRESS": address,
        },
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip().splitlines()[-1]


def test_app_offer_dead_bus_socket(tmp_path) -> None:  # type: ignore[no-untyped-def]
    assert _app_events(f"unix:path={tmp_path}/no-such-socket") == "EVENTS []"


def test_app_offer_live_bus_without_the_helper(bus: _Bus) -> None:
    assert _app_events(bus.address) == "EVENTS []"


@pytest.mark.parametrize("setup", [_Bus.own_helper, _Bus.install_helper])
def test_app_offer_with_a_reachable_helper(
    bus: _Bus, setup: Callable[[_Bus], object]
) -> None:
    setup(bus)

    assert _app_events(bus.address) == "EVENTS ['offer']"
    assert not bus.marker.exists()


# ── behind the Flatpak's filtering bus proxy ────────────────────────────────


def _manifest_talk_args() -> list[str]:
    yaml = pytest.importorskip("yaml")
    prefix = "--system-talk-name="
    args = yaml.safe_load(MANIFEST.read_text())["finish-args"]
    return [f"--talk={a[len(prefix):]}" for a in args if a.startswith(prefix)]


@pytest.fixture()
def proxied(bus: _Bus, tmp_path) -> Iterator[Callable[[list[str]], bool]]:  # type: ignore[no-untyped-def]
    if shutil.which("xdg-dbus-proxy") is None:
        pytest.skip("no xdg-dbus-proxy on PATH")
    procs: list[subprocess.Popen] = []

    def check(talk: list[str]) -> bool:
        sock = tmp_path / f"proxy-{len(procs)}"
        procs.append(
            subprocess.Popen(["xdg-dbus-proxy", bus.address, str(sock), "--filter", *talk])
        )
        deadline = time.monotonic() + 5
        while not sock.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert sock.exists(), "xdg-dbus-proxy did not start"
        conn = bus.connect(f"unix:path={sock}")  # a dead proxy fails here, loudly
        return HelperReachability(lambda: conn)()

    try:
        yield check
    finally:
        bus.close()
        for proc in procs:
            _stop(proc)


@pytest.mark.parametrize("setup", [_Bus.own_helper, _Bus.install_helper])
def test_flatpak_grants_are_enough_to_see_the_helper(
    bus: _Bus, proxied: Callable[[list[str]], bool], setup: Callable[[_Bus], object]
) -> None:
    setup(bus)
    grants = _manifest_talk_args()

    assert proxied(grants) is True
    # Without the helper's grant the app cannot talk to it: no offer.
    assert proxied([g for g in grants if BUS_NAME not in g]) is False
    assert not bus.marker.exists()


def test_flatpak_without_a_host_helper_is_unreachable(
    proxied: Callable[[list[str]], bool],
) -> None:
    assert proxied(_manifest_talk_args()) is False
