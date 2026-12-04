"""The device subscription's match rule on a real D-Bus daemon.

A private ``dbus-daemon`` is spawned for this test only, with a minimal config
(no system bus, no NetworkManager, no polkit, no extra Python packages). One connection
owns ``org.freedesktop.NetworkManager`` and emits; the subscriber must receive
only a Device-interface ``PropertiesChanged`` sent by that owner: a spoofed
sender (another connection) and another interface in arg0 must not reach it.
Spoof rejection needs GLib >= 2.80.1 (CVE-2024-34397) or a distro backport.
"""

from __future__ import annotations

import select
import shutil
import subprocess
import time
from typing import List

import pytest

# Dispatching the GLib main context runs PyGObject's asyncio integration
# (gi/events.py), which on Python 3.14+ calls the deprecated asyncio policy API.
# That is PyGObject's, not ours: ignore exactly those two messages, only here.
pytestmark = [
    pytest.mark.filterwarnings(
        "ignore:'asyncio.AbstractEventLoopPolicy' is deprecated:DeprecationWarning"
    ),
    pytest.mark.filterwarnings(
        "ignore:'asyncio.get_event_loop_policy' is deprecated:DeprecationWarning"
    ),
]

GLib = pytest.importorskip("gi.repository.GLib")
Gio = pytest.importorskip("gi.repository.Gio")
if shutil.which("dbus-daemon") is None:
    pytest.skip("no dbus-daemon binary on PATH", allow_module_level=True)

from gatepath.nm_device_signals import DbusNMConnectivitySignals  # noqa: E402
from tests.nm_device_fakes import FakeScheduler, FakeSignal  # noqa: E402

NM = "org.freedesktop.NetworkManager"
DEVICE = "/org/freedesktop/NetworkManager/Devices/3"


class _Proxy:
    def __init__(self) -> None:
        self.StateChanged = FakeSignal()


class _Bus:
    """dasbus-bus subset over a real Gio connection to the private daemon."""

    def __init__(self, connection) -> None:  # type: ignore[no-untyped-def]
        self.connection = connection
        self.proxy = _Proxy()

    def get_proxy(self, _name: str, _path: str) -> _Proxy:
        return self.proxy


def _connect(address: str):  # type: ignore[no-untyped-def]
    flags = (
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
        | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
    )
    return Gio.DBusConnection.new_for_address_sync(address, flags, None, None)


def _emit(conn, interface: str, value: int) -> None:  # type: ignore[no-untyped-def]
    params = GLib.Variant(
        "(sa{sv}as)", (interface, {"Ip4Connectivity": GLib.Variant("u", value)}, [])
    )
    conn.emit_signal(None, DEVICE, "org.freedesktop.DBus.Properties", "PropertiesChanged", params)
    conn.flush_sync(None)


def _pump(subscriber, until, timeout: float = 5.0) -> None:  # type: ignore[no-untyped-def]
    """Round-trip the daemon (so earlier signals are queued first), then
    dispatch the default main context until *until()* or the timeout."""
    subscriber.call_sync(
        "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
        "GetId", None, None, Gio.DBusCallFlags.NONE, 5000, None,
    )
    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while context.iteration(False):
            pass
        if until():
            return
        time.sleep(0.01)


_CONFIG = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:dir={dir}</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow send_destination="*"/>
    <allow receive_sender="*"/>
    <allow own="*"/>
  </policy>
</busconfig>
"""


def _stop(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _spawn_bus(argv: list[str], timeout: float = 5.0):  # type: ignore[no-untyped-def]
    """Start *argv* and read the bus address it prints, waiting at most
    *timeout* s. Returns ``(process, address)``; on no address the process is
    already stopped and the address is None."""
    proc = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
    )
    try:
        ready, _, _ = select.select([proc.stdout], [], [], timeout)
        address = proc.stdout.readline().strip() if ready else ""  # type: ignore[union-attr]
    except BaseException:
        _stop(proc)
        raise
    if not address:
        _stop(proc)
        return proc, None
    return proc, address


@pytest.fixture()
def private_bus(tmp_path):  # type: ignore[no-untyped-def]
    """A throwaway dbus-daemon for this test only; no env var is touched."""
    config = tmp_path / "bus.conf"
    config.write_text(_CONFIG.format(dir=tmp_path))
    daemon, address = _spawn_bus(
        ["dbus-daemon", "--nofork", "--print-address=1", f"--config-file={config}"]
    )
    if address is None:
        pytest.skip("dbus-daemon printed no address within 5 s")
    try:
        yield address
    finally:
        _stop(daemon)


def test_only_the_name_owner_device_signal_is_delivered(private_bus, monkeypatch) -> None:
    # Count raw deliveries to the handler, so the bus-side match rule (sender
    # pin and arg0) is what is tested, not the handler's own interface check.
    from gatepath import nm_device_signals

    delivered: List[str] = []
    real_parse = nm_device_signals.parse_device_change

    def counting_parse(path, params):  # type: ignore[no-untyped-def]
        delivered.append(params.unpack()[0])
        return real_parse(path, params)

    monkeypatch.setattr(nm_device_signals, "parse_device_change", counting_parse)
    owner, spoofer, subscriber = (_connect(private_bus) for _ in range(3))
    owner.call_sync(
        "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
        "RequestName", GLib.Variant("(su)", (NM, 4)), None,
        Gio.DBusCallFlags.NONE, 5000, None,
    )
    sched = FakeScheduler()
    calls: List[int] = []
    signals = DbusNMConnectivitySignals(
        bus=_Bus(subscriber), scheduler=sched, clock=sched.clock,
        device_type_reader=lambda path, done: done(2),
    )
    subscription = signals.subscribe(lambda: calls.append(1), recheck=lambda: None)
    try:
        sched.run_idle()  # the one-shot initial check
        calls.clear()

        _emit(spoofer, "org.freedesktop.NetworkManager.Device", 2)  # wrong sender
        _emit(owner, "org.freedesktop.NetworkManager.Device.Wireless", 2)  # wrong arg0
        _pump(subscriber, until=lambda: bool(sched.idles), timeout=0.5)
        assert sched.idles == {} and delivered == []

        _emit(owner, "org.freedesktop.NetworkManager.Device", 2)
        _pump(subscriber, until=lambda: bool(sched.idles))
        sched.run_idle()
        assert calls == [1]
        assert delivered == ["org.freedesktop.NetworkManager.Device"]
    finally:
        subscription.unsubscribe()
        for conn in (owner, spoofer, subscriber):
            conn.close_sync(None)


def test_spawn_gives_up_and_kills_a_silent_daemon() -> None:
    started = time.monotonic()

    proc, address = _spawn_bus(["sleep", "30"], timeout=0.5)

    assert address is None
    assert time.monotonic() - started < 5
    assert proc.poll() is not None  # killed, not left running
