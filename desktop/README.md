# Gatepath Desktop

Captive portal handler for Linux desktop, distributed as a native RPM or Flatpak.

**Flatpak ID:** `com.ventouxlabs.Gatepath`

## What it does

Gatepath uses NetworkManager signals and an HTTP probe to detect captive
portals. When the host netns helper is available, Gatepath runs the portal
WebKitGTK window in a dedicated network namespace.

- If a VPN is detected and the probe misses the portal, Gatepath can offer
  isolated sign-in when NetworkManager reports **Portal** for the Wi-Fi
  device's IPv4 connectivity and the host helper is running or can be started
  on demand. Select **Open** to use the helper.
  If the helper fails or refuses, Gatepath shows a VPN warning
  and ends the attempt.
  [Desktop security model](../docs/SECURITY_MODEL.md#desktop-specific-limitations-be-explicit)
- If the HTTP probe finds the portal and the helper is unavailable or refuses,
  Gatepath can use the host's normal route. If it detected a VPN, it shows
  a warning, but you see it only after the sign-in page closes.

## Portal sessions

- Observes and counts off-origin navigations and third-party tracker/analytics
  resource requests, but allows them so captive portals remain compatible.
- Wipes all session data (cookies, cache, localStorage) on close.
- Auto-closes after 10 minutes. With the helper, that waits for a second
  administrator prompt. After closing the page, answer that prompt within 30 seconds: a
  late or cancelled answer can leave the computer without Wi-Fi until you restart it
  ([known bug](../docs/BLOCKERS.md#open)).
- Writes an append-only audit log to `~/.local/share/gatepath/audit.jsonl`.
  [Some sessions are missed or logged with zero counts](../docs/BLOCKERS.md#open).

## Desktop limitations

- The native app can use an installed host helper. The Flatpak is allowed to as
  well, but we have not tested that. The helper moves the captive Wi-Fi radio into a dedicated network
  namespace and runs the portal window there. The helper itself has been validated with
  `mac80211_hwsim` for open captive networks. Physical Wi-Fi-card confirmation
  is pending.
- Without a reachable helper, a full-tunnel VPN can prevent the unconfined
  portal window from loading or hide the portal from detection.
- If a Wi-Fi profile uses a random MAC for each connection and the address
  changes when NetworkManager reconnects, Gatepath can warn that the portal may
  forget the sign-in. A `stable` MAC setting on the profile can preserve sign-in.
  [MAC address across the handoff](../docs/DESKTOP_NETNS_DEPLOYMENT.md#mac-address-across-the-handoff-set-networkmanager-to-stable)

## Requirements

- GNOME Platform 49 (via Flatpak)
- GTK 4 + libadwaita
- WebKitGTK 6.0 (the GTK 4 build; WebKit2GTK 4.1 does not work)
- GLib 2.80.1 or later (or a distro backport of the CVE-2024-34397 fix): older
  GLib does not stop other local processes from spoofing the NetworkManager
  signals the portal monitor listens to. The effect is bounded to extra
  connectivity checks; see `docs/SECURITY_MODEL.md` ("Signal spoofing and the
  GLib floor").

## Native Fedora installation

The `gatepath-netns-helper` RPM includes the desktop app, portal runner, and
privileged helper in one installation. Its package name is retained for upgrades
from older helper-only releases. GTK4, libadwaita, WebKitGTK 6.0, Python D-Bus
bindings, and network setup tools are required dependencies installed by DNF.

```bash
sudo dnf install git rpm-build rust cargo systemd-rpm-macros python3-devel \
  python3-pip python3-setuptools python3-wheel pyproject-rpm-macros
git clone https://github.com/bearyjd/gatepath.git && cd gatepath
desktop/gatepath-netns-helper/packaging/build-rpm.sh
sudo dnf install ~/rpmbuild/RPMS/*/gatepath-netns-helper-*.rpm
gatepath
```

You can also launch Gatepath from the desktop application menu. A separate
Python installation or Flatpak is unnecessary. Building uses committed source;
commit local changes before building an RPM. On atomic Fedora systems, run the
build steps in a Fedora toolbox, then run `rpm-ostree install` on the RPM from the
host and reboot; see
[`DESKTOP_NETNS_DEPLOYMENT.md`](../docs/DESKTOP_NETNS_DEPLOYMENT.md) for deployment
options and the physical Wi-Fi validation limitation.

## Running without Flatpak (development)

```bash
# Install GUI extras (requires PyGObject system package)
pip install -e ".[gui]"

# Run without GTK (shows --help only)
python -m gatepath --help

# Run with GTK installed
python -m gatepath
```

## Running tests

```bash
# From the repo root:
python3 -m pytest desktop/ mockportal/ -v
```

## Project layout

```
gatepath/
├── __main__.py        Entry point (argparse before GTK)
├── app.py             Adw.Application (GTK import guarded)
├── window.py          AdwApplicationWindow (GTK import guarded)
├── portal_monitor.py  NM / polling monitor (stdlib top-level)
├── portal_probe.py    urllib probe (pure stdlib)
├── portal_session.py  State machine (pure stdlib)
├── portal_webview.py  WebKit view (GTK import guarded)
├── blocked_domains.py Tracker domain list (pure stdlib)
├── vpn_detector.py    VPN detection (pure stdlib)
└── audit_log.py       JSONL audit writer (pure stdlib)
```
