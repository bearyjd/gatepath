#!/usr/bin/env python3
"""dbusmock NetworkManager harness for the gatepath E2E container.

    dbusmock_nm.py                       serve: own org.freedesktop.NetworkManager
    dbusmock_nm.py set N                 set the Wi-Fi device's Ip4Connectivity
    dbusmock_nm.py trigger N --signals device|manager
                                         drive a connectivity change (see below)

Serve mode owns `org.freedesktop.NetworkManager` on the system bus and exposes
exactly the surface the production Gatepath stack queries:

  /org/freedesktop/NetworkManager:
      GetDevices() -> ao   (returns [Devices/0])
      State (u) = 60 (CONNECTED_SITE), Connectivity (u) = 3 (LIMITED)
      signal StateChanged(u)          ← advertised in introspection, like real NM

  /org/freedesktop/NetworkManager/Devices/0:
      Interface        (s)  = "wlan0"
      DeviceType       (u)  = 2   (NM_DEVICE_TYPE_WIFI)
      Ip4Connectivity  (u)  = $GATEPATH_NM_MOCK_IP4 (default 2, PORTAL)
      Ip6Connectivity  (u)  = 1   (NM_CONNECTIVITY_NONE)
      State            (u)  = 100 (ACTIVATED)
      ActiveConnection (o)  = ActiveConnection/1 (Uuid fixed)
      [Device.Wireless] ActiveAccessPoint (o) = AccessPoints/0

  /org/freedesktop/NetworkManager/AccessPoints/0:
      Ssid       (ay) = "CoffeeWiFi"
      Flags      (u)  = 0   (no PRIVACY bit → open)
      WpaFlags   (u)  = 0
      RsnFlags   (u)  = 0

Why these:
  * Python desktop (`gatepath.portal_monitor.NMCaptiveInterfaceLookup`) requires
    DeviceType == 2 AND Ip4Connectivity == 2, then keys off Interface to know
    which iface to hand the helper.
  * Rust helper (`gatepath-netns-helper::network_manager::NMCaptiveCheck`)
    iterates GetDevices(), matches Interface == "wlan0", reads Ip4Connectivity,
    and accepts only Ip4Connectivity == 2 as captive. It ALSO (DESK-002/003) reads
    Device.Wireless.ActiveAccessPoint → the AccessPoint's Ssid + security flags
    to capture the SSID and refuse secured networks up front; without the
    Device.Wireless + AccessPoint surface, active_ap_state() fails and
    setup_captive returns BACKEND_UNAVAILABLE. We mock an OPEN AP (all flags 0).
  * The app's event-driven monitor builds a dasbus proxy for the manager and
    connects `StateChanged`; dasbus resolves members from introspection. Stock
    `python -m dbusmock` does not list signals there, so against it the app
    silently fell back to polling — and a poller finds a PORTAL reading on its
    own, which hid whether the app wakes on the right NM signal at all. The
    root object is therefore hosted in-process with the signal declared.

Trigger signal modes (`--signals`):
  device   "manager silent" — the shape of a real capture (#238): the Wi-Fi
           device emits org.freedesktop.DBus.Properties.PropertiesChanged on
           interface org.freedesktop.NetworkManager.Device with {State: 100},
           {ActiveConnection: …}, {Ip4Connectivity: 1}, {Ip4Connectivity: N},
           while the manager's State/Connectivity stay 60/3 and NO manager
           StateChanged is emitted.
  manager  the same device changes, then a manager StateChanged(70): what an
           app that listens only to the manager signal needs to wake.
Every emission comes from this process, i.e. from the owner of the
org.freedesktop.NetworkManager well-known name, so a subscriber pinned to that
sender matches.
"""

from __future__ import annotations

import argparse
import os
import sys

import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop

NM_BUS = "org.freedesktop.NetworkManager"
NM_PATH = "/org/freedesktop/NetworkManager"
NM_IFACE = "org.freedesktop.NetworkManager"
DEVICE_PATH = "/org/freedesktop/NetworkManager/Devices/0"
DEVICE_IFACE = "org.freedesktop.NetworkManager.Device"
WIRELESS_IFACE = "org.freedesktop.NetworkManager.Device.Wireless"
AP_PATH = "/org/freedesktop/NetworkManager/AccessPoints/0"
AP_IFACE = "org.freedesktop.NetworkManager.AccessPoint"
ACTIVE_PATH = "/org/freedesktop/NetworkManager/ActiveConnection/1"
ACTIVE_IFACE = "org.freedesktop.NetworkManager.Connection.Active"
MOCK_IFACE = "org.freedesktop.DBus.Mock"

# Property values — kept as constants so a scenario can flip them without
# grep-search across the file.
WIFI_DEVICE_TYPE = dbus.UInt32(2)         # NM_DEVICE_TYPE_WIFI
PORTAL_CONNECTIVITY = dbus.UInt32(2)      # NM_CONNECTIVITY_PORTAL
NO_CONNECTIVITY = dbus.UInt32(1)          # NM_CONNECTIVITY_NONE
LIMITED_CONNECTIVITY = dbus.UInt32(3)     # NM_CONNECTIVITY_LIMITED
DEVICE_ACTIVATED = dbus.UInt32(100)       # NM_DEVICE_STATE_ACTIVATED
NM_STATE_CONNECTED_SITE = dbus.UInt32(60)
NM_STATE_CONNECTED_GLOBAL = dbus.UInt32(70)
INTERFACE_NAME = dbus.String("wlan0")
INITIAL_IP4 = dbus.UInt32(int(os.environ.get("GATEPATH_NM_MOCK_IP4", "2")))


def _serve() -> int:
    from gi.repository import GLib  # noqa: PLC0415
    from dbusmock import mockobject  # noqa: PLC0415

    class NetworkManagerRoot(mockobject.DBusMockObject):
        """The manager object, with StateChanged in its introspection."""

        @dbus.service.signal(NM_IFACE, signature="u")
        def StateChanged(self, state):  # noqa: N802 — D-Bus member name
            pass

    DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    bus_name = dbus.service.BusName(NM_BUS, bus, do_not_queue=True)
    # Every call to a mocked method (GetDevices, …) and every emission is
    # logged here with a timestamp. The vpn-trigger scenario slices it per
    # phase to prove an NM lookup did (or did not) happen.
    logfile = os.environ.get("GATEPATH_DBUSMOCK_LOG", "/tmp/dbusmock-nm.log")
    root = NetworkManagerRoot(bus_name, NM_PATH, NM_IFACE, {}, logfile)

    root.AddMethod(NM_IFACE, "GetDevices", "", "ao",
                   f"ret = [dbus.ObjectPath('{DEVICE_PATH}')]")
    root.AddProperties(NM_IFACE, {
        "State": NM_STATE_CONNECTED_SITE,
        "Connectivity": LIMITED_CONNECTIVITY,
    })

    root.AddObject(
        DEVICE_PATH,
        DEVICE_IFACE,
        {
            "Interface": INTERFACE_NAME,
            "DeviceType": WIFI_DEVICE_TYPE,
            # Ip4Connectivity, NOT bare `Connectivity`: real NM ≥1.16 has no
            # bare `Connectivity` property on the Device interface, and both
            # consumers (Python NMCaptiveInterfaceLookup, Rust NMCaptiveCheck)
            # read `Ip4Connectivity`. Publishing only the real name means a
            # consumer regressing to the legacy name fails here, loudly —
            # same philosophy as test_nm_dbusmock_connectivity.py.
            "Ip4Connectivity": INITIAL_IP4,
            # Real NM publishes both split properties. The Rust helper peeks
            # Ip6Connectivity on the not-captive branch (to log IPv6-only
            # portals); NONE here keeps that branch on its normal path.
            "Ip6Connectivity": NO_CONNECTIVITY,
            "State": DEVICE_ACTIVATED,
            "ActiveConnection": dbus.ObjectPath(ACTIVE_PATH),
        },
        [],
    )

    # DESK-002/003: the helper reads Device.Wireless.ActiveAccessPoint, then the
    # AccessPoint's Ssid + security flags. Add the Wireless interface to the
    # device (pointing at an AP) and an OPEN AccessPoint object.
    mockobject.objects[DEVICE_PATH].AddProperties(
        WIRELESS_IFACE,
        {"ActiveAccessPoint": dbus.ObjectPath(AP_PATH)},
    )
    root.AddObject(
        AP_PATH,
        AP_IFACE,
        {
            "Ssid": dbus.ByteArray(b"CoffeeWiFi"),  # ay
            "Flags": dbus.UInt32(0),                # no PRIVACY bit → open
            "WpaFlags": dbus.UInt32(0),             # no WPA
            "RsnFlags": dbus.UInt32(0),             # no WPA2/WPA3
        },
        [],
    )
    root.AddObject(ACTIVE_PATH, ACTIVE_IFACE,
                   {"Uuid": dbus.String("8f2d6c1e-0000-4000-8000-00000000e2e0")}, [])

    sys.stderr.write("[dbusmock-nm] NetworkManager mock seeded; idling.\n")
    sys.stderr.flush()
    GLib.MainLoop().run()
    return 0


def _device() -> dbus.Interface:
    return dbus.Interface(dbus.SystemBus().get_object(NM_BUS, DEVICE_PATH), MOCK_IFACE)


def _set(connectivity: int) -> int:
    _device().UpdateProperties(DEVICE_IFACE, {"Ip4Connectivity": dbus.UInt32(connectivity)})
    return 0


def _trigger(connectivity: int, signals: str) -> int:
    device = _device()
    device.UpdateProperties(DEVICE_IFACE, {"State": DEVICE_ACTIVATED})
    # dbusmock's UpdateProperties cannot wrap an ObjectPath in a variant
    # (AttributeError: 'dbus.ObjectPath' has no 'conjugate'), and the value is
    # unchanged anyway, so emit this one PropertiesChanged directly — still
    # from the device object, i.e. from the NM name's owner.
    device.EmitSignal(
        "org.freedesktop.DBus.Properties", "PropertiesChanged", "sa{sv}as",
        [
            DEVICE_IFACE,
            dbus.Dictionary({"ActiveConnection": dbus.ObjectPath(ACTIVE_PATH)}, signature="sv"),
            dbus.Array([], signature="s"),
        ],
    )
    for value in (NO_CONNECTIVITY, dbus.UInt32(connectivity)):
        device.UpdateProperties(DEVICE_IFACE, {"Ip4Connectivity": value})
    if signals == "manager":
        root = dbus.Interface(dbus.SystemBus().get_object(NM_BUS, NM_PATH), MOCK_IFACE)
        root.EmitSignal(NM_IFACE, "StateChanged", "u", [NM_STATE_CONNECTED_GLOBAL])
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="dbusmock_nm.py")
    sub = parser.add_subparsers(dest="cmd")
    set_p = sub.add_parser("set")
    set_p.add_argument("connectivity", type=int)
    trig = sub.add_parser("trigger")
    trig.add_argument("connectivity", type=int)
    trig.add_argument("--signals", choices=("device", "manager"), default="device")
    args = parser.parse_args(argv)
    if args.cmd == "set":
        return _set(args.connectivity)
    if args.cmd == "trigger":
        return _trigger(args.connectivity, args.signals)
    return _serve()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
