<!-- glowup:hero start -->
<div align="center">
<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner.svg">
    <img src="docs/assets/banner-light.svg" alt="Gatepath" width="880">
  </picture>
</h1>

[![Android build](https://img.shields.io/github/actions/workflow/status/bearyjd/gatepath/android.yml?branch=main&style=for-the-badge&logo=githubactions&logoColor=white&label=android)](https://github.com/bearyjd/gatepath/actions/workflows/android.yml)
[![Desktop build](https://img.shields.io/github/actions/workflow/status/bearyjd/gatepath/desktop.yml?branch=main&style=for-the-badge&logo=githubactions&logoColor=white&label=desktop)](https://github.com/bearyjd/gatepath/actions/workflows/desktop.yml)
[![License](https://img.shields.io/badge/license-GPL--3.0--or--later-blue?style=for-the-badge)](LICENSE)
[![Release](https://img.shields.io/github/v/release/bearyjd/gatepath?style=for-the-badge)](https://github.com/bearyjd/gatepath/releases)

![Kotlin](https://img.shields.io/badge/Kotlin-7F52FF?style=for-the-badge&logo=kotlin&logoColor=white)
![Android](https://img.shields.io/badge/Android-3DDC84?style=for-the-badge&logo=android&logoColor=black)
![Python](https://img.shields.io/badge/Python-3776AB?style=for-the-badge&logo=python&logoColor=white)
![GTK](https://img.shields.io/badge/GTK4-4A86CF?style=for-the-badge&logo=gtk&logoColor=white)
![Rust](https://img.shields.io/badge/Rust-000000?style=for-the-badge&logo=rust&logoColor=white)
</div>
<!-- glowup:hero end -->

A captive-portal sign-in handler for **Android** and **Linux desktop** that finishes
sign-in in an isolated window instead of weakening your VPN or system setup.

When you connect to a hotel, airport, or cafe WiFi, the network typically intercepts
HTTP traffic until you authenticate through their portal page. Gatepath gives you a
controlled, isolated window for completing that sign-in *without* exposing your VPN
tunnel, encrypted DNS, or normal browsing traffic to the portal operator (on Android
and the native Linux helper; the Flatpak cannot guarantee this, see below).

## What problem are we trying to solve?

**Getting through a hotel or airport sign-in page should never mean lowering
your guard.**

If you run an always-on VPN with a kill switch, a captive portal puts you in a
chicken-and-egg trap. The network blocks everything until you click "I agree"
on its page, but your VPN can't connect through that block, and your kill
switch (doing its job) refuses to let anything else through either. The page
you must reach to get online is the one thing your setup won't let you reach.

The usual way out is to degrade everything for the sake of one page:

- **Pause the VPN:** every app on the device is exposed to a network you
  don't trust, all at once.
- **Split-tunnel the local network:** a permanent hole that outlives the
  one hotel you opened it for.
- **Use a second device, or Qubes or Tails:** strong isolation, but heavy, and not something you can drop onto an ordinary laptop or phone.

**The approach: a compartment, the way Qubes does it.** Qubes keeps the hostile
network in its own isolated qube and opens untrusted content in disposable
ones, so your trusted VMs never touch the hostile network or the untrusted content directly. Gatepath ports that idea down to
one ordinary machine: where the platform allows it, the sign-in page is handled
in a single-purpose compartment, and on Android and the native Linux helper your
kill switch stays armed for everything else (on desktop the host has no Wi-Fi
meanwhile; a Flatpak without the helper is the exception, see below). The compartment is wiped when you close it (cookies, cache and
storage), and a local audit log records what happened.

**What "compartment" means here, and what it does not.** It is not a Qubes VM.
There is no hypervisor and no separate kernel. On desktop the portal window runs
as your own user on the host, and the helper that sets the compartment up runs
as root. On Android it is a network binding of one app process, not an isolated
container. A WebView exploit is not contained by any of this.

How far each platform gets:

- **Android:** portal traffic is bound to the Wi-Fi network, re-verified each time
  a portal is detected. If your VPN covers Gatepath, the system won't let it
  bind, so Gatepath refuses to load the portal and tells you why; nothing leaks, you just don't get a portal. The fix is to
  exclude Gatepath in your VPN app's split-tunnelling. That is a narrow, per-app
  exception (only Gatepath, not your local network), but it does put Gatepath's own
  connectivity probe outside the VPN, and strict Private DNS can still block
  portals reached by hostname. While a portal is open, everything the Gatepath
  process sends goes over the Wi-Fi network.
- **Linux desktop, native helper:** the Wi-Fi radio is moved into its own network
  namespace and the sign-in window runs inside it. This is proven on virtual
  radios only; a run on a physical Wi-Fi card is still pending. The radio is
  taken from the host, so the host has no Wi-Fi until the session ends; it is
  meant for the first sign-in, not for a network a live tunnel is already using. If the helper fails, Gatepath can fall
  back to unconfined browsing. Diagnostic requests use the host's normal route, with no Wi-Fi during the session.
- **Linux desktop, Flatpak without the helper:** this path does **not** keep the guard up. It cannot
  bind portal traffic to the Wi-Fi interface, under a full-tunnel VPN the portal
  may not load, and the documented advice is to pause the VPN, which is the
  trade-off this project exists to avoid. Install the native helper alongside it if
  you want the compartment (the Flatpak then uses the helper path).
- The portal page can still run its own trackers and navigate off-domain.
  Gatepath logs both and does not block them.
- Secured (WPA2/WPA3) captive Wi-Fi is not supported on the desktop.

The long version, including the trade-offs and the "isn't this more attack
surface?" objection, is in [`docs/RATIONALE.md`](docs/RATIONALE.md).

> **Read first:** [`docs/SECURITY_MODEL.md`](docs/SECURITY_MODEL.md) — what Gatepath
> does and does not protect, by platform.
>
> **Why this exists:** [`docs/RATIONALE.md`](docs/RATIONALE.md) — the problem, why the
> obvious fixes (pause the VPN, split-tunnel) weaken your whole posture, why the
> single-purpose compartment works, and an honest accounting of its costs.

## Repo layout

```
gatepath/
├── android/      Kotlin / Jetpack Compose / Hilt — signed APK on GitHub Releases
├── desktop/      Python 3.11+ / GTK4 / libadwaita / WebKit2GTK — Flatpak bundle; native RPM built from source
├── mockportal/   Shared mock captive portal (Python stdlib only) — used by tests
└── docs/         SECURITY_MODEL, AUDIT_LOG_SCHEMA, ARCHITECTURE, BLOCKERS
```

The two apps share the audit-log schema ([`docs/AUDIT_LOG_SCHEMA.md`](docs/AUDIT_LOG_SCHEMA.md))
and the security model. They share **no code** — see [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Platform comparison

| Capability                                             | Android        | Desktop (Flatpak) |
|--------------------------------------------------------|----------------|-------------------|
| Detect captive portal                                  | NetworkCallback| NetworkManager D-Bus + urllib fallback |
| Bind portal traffic to WiFi interface                  | Yes, when excluded from the VPN; verified per incident | **No** in Flatpak; native netns helper validated on a `mac80211_hwsim` virtual-radio harness (`tests/e2e-hwsim/`), open networks only; physical-card confirmation pending — see [`docs/BLOCKERS.md`](docs/BLOCKERS.md) |
| Keep VPN tunnel active during portal session           | Yes, if Gatepath is excluded from the VPN | **No** in a Flatpak without the helper (user warned, advised to pause it); Flatpak plus the native helper uses the helper path; native helper: N/A, the host has no Wi-Fi for the session, so there is nothing for a tunnel to ride on, and the kill switch stays armed |
| Block off-domain navigation in portal window           | Observed and counted (not blocked) | Observed and counted (not blocked) |
| Block analytics / tracker resource requests            | Observed and counted (not blocked) | Observed and counted (not blocked) |
| Wipe cookies / cache / storage on session close        | Yes            | Yes |
| Auto-close session after timeout                       | Yes (10 min)   | Yes (10 min) |
| Append-only audit log                                  | Yes (JSONL)    | Yes (JSONL) |

The desktop app is honest about what it cannot guarantee in a Flatpak sandbox — see
the security model. A privileged netns helper (`desktop/gatepath-netns-helper/`)
closes the WiFi-binding gap for native (non-Flatpak) installs on Linux, including
atomic distros like Bazzite: it moves the whole Wi-Fi PHY into a dedicated netns
(`iw phy … set netns`) and re-establishes connectivity inside it (`wpa_supplicant`
+ DHCP). This is validated end-to-end on a `mac80211_hwsim` virtual-radio harness
(`tests/e2e-hwsim/`) for **open** captive networks; physical-card confirmation is
pending. Its status, the remaining confirmation items, and the deployment options
are documented in
[`docs/DESKTOP_NETNS_DEPLOYMENT.md`](docs/DESKTOP_NETNS_DEPLOYMENT.md) and
[`docs/BLOCKERS.md`](docs/BLOCKERS.md).

## Build

### Android

```bash
cd android
./gradlew :app:assembleDebug         # produces app/build/outputs/apk/debug/app-debug.apk
./gradlew :app:test                  # full unit test suite via Android Gradle plugin
```

For development without an Android SDK install — pure-Kotlin JVM unit tests:

```bash
# Requires JDK 21 + kotlinc 2.0.x + Python 3 (for the mockportal subprocess)
bash android/run-jvm-tests.sh
```

### Desktop

```bash
cd desktop
python -m pytest tests/                # full test suite
python -m pip install -e '.[gui]'      # install with GUI extras (PyGObject, dasbus)
python -m gatepath                     # run

# Flatpak build
flatpak-builder --install --user --force-clean build com.ventouxlabs.Gatepath.yml
flatpak run com.ventouxlabs.Gatepath
```

### Mock portal (used by both test suites)

```bash
python -m pytest mockportal/           # tests for the mock server itself
python -m mockportal.server            # run on 127.0.0.1:18080 by default
```

## Install

Gatepath is not in an app store yet. Releases are published on
[GitHub Releases](https://github.com/bearyjd/gatepath/releases), and each file is
signed with keyless [cosign](https://docs.sigstore.dev/) so you can check it was
built by this repository's release workflow.

| App      | What you get | Notes |
|----------|--------------|-------|
| Android  | `.apk` and `.aab` | Release-signed. Updates are manual for now. F-Droid is a goal, not yet published. |
| Desktop  | `.flatpak` bundle; `gatepath-netns-helper.raw` (systemd sysext) | The sysext carries only the helper and needs the desktop app and its GTK/WebKit runtime on the host. Neither the Flatpak nor the sysext is in a store; Flathub is a goal, not yet published. |
| Desktop, native | RPM, built from source | Not attached to releases yet. Build it with `desktop/gatepath-netns-helper/packaging/build-rpm.sh` (see [`docs/DESKTOP_NETNS_DEPLOYMENT.md`](docs/DESKTOP_NETNS_DEPLOYMENT.md)). It installs the whole desktop app plus the helper, and is the route that gives you the isolation described above. |

## License

GPL-3.0-or-later; the license text is in [`LICENSE`](LICENSE).

## Status

Released: see [`CHANGELOG.md`](CHANGELOG.md) and the
[Releases page](https://github.com/bearyjd/gatepath/releases) for the latest version. The Android
app is the more complete of the two. The desktop native helper is proven on
virtual Wi-Fi radios only; a run on a physical card is still pending. Open
limitations are tracked in [`docs/BLOCKERS.md`](docs/BLOCKERS.md), and what is
proven versus claimed is in [`docs/ROADMAP.md`](docs/ROADMAP.md).
