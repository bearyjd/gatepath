<div align="center">
<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner.svg">
    <img src="docs/assets/banner-light.svg" alt="Gatepath" width="880">
  </picture>
</h1>

[![Android build](https://img.shields.io/github/actions/workflow/status/bearyjd/gatepath/android.yml?branch=main&style=flat-square&label=android)](https://github.com/bearyjd/gatepath/actions/workflows/android.yml)
[![Desktop build](https://img.shields.io/github/actions/workflow/status/bearyjd/gatepath/desktop.yml?branch=main&style=flat-square&label=desktop)](https://github.com/bearyjd/gatepath/actions/workflows/desktop.yml)
[![Release](https://img.shields.io/github/v/release/bearyjd/gatepath?style=flat-square)](https://github.com/bearyjd/gatepath/releases/latest)
[![License](https://img.shields.io/badge/license-GPL--3.0--or--later-blue?style=flat-square)](LICENSE)

**Get past the Wi-Fi sign-in page. Keep your VPN on.**

[Install](#install) · [What it does not do](#what-it-does-not-do) · [Security model](docs/SECURITY_MODEL.md) · [Why it exists](docs/RATIONALE.md)

</div>

Hotel, airport and cafe Wi-Fi blocks everything until you click "I agree" on its
page. Your VPN can't connect through that block, and its kill switch won't let
you reach the page. If you turn the VPN off to sign in, every app on the device is
exposed to a network you don't trust.

On Android, and on Linux with the host helper, Gatepath opens the sign-in page in
a temporary compartment on the captive Wi-Fi. It wipes cookies, cache and storage
when you close it. Gatepath never changes your VPN's settings. On Android you
exclude Gatepath in your VPN app yourself.

<p align="center"><img src="docs/assets/how-it-works.svg" alt="On Android, and on Linux with the host helper: Gatepath's sign-in window runs in a temporary compartment that uses the captive Wi-Fi. Other apps are not moved into it: on Android they rely on your VPN app's kill switch until the VPN reconnects, and on Linux the rest of the computer has no Wi-Fi until you finish." width="880"></p>

If you don't run an always-on VPN, you probably don't need Gatepath. Your
system's own sign-in window is fine.

## Where it stands

| | Android | Linux desktop |
|---|---|---|
| **Maturity** | The more complete app | Preview |
| **How it isolates** | Binds its own traffic to the captive Wi-Fi, and checks the binding each time | A host helper moves the Wi-Fi radio into its own network namespace |
| **What you must set up** | Exclude Gatepath in your VPN app. If you use Android's "Block connections without VPN", expect to turn it off while you sign in and back on afterwards ([why](#what-it-does-not-do)) | Install the host helper. Without it there is **no isolation** |
| **Tested on** | One Pixel running GrapheneOS, with Tailscale and TorGuard, on a test router ([results](docs/TESTING_ANDROID.md#physical-results-2026-12-06-to-2026-12-07)), plus an emulator leak test in CI | Virtual Wi-Fi radios only. A physical card test is [still pending](https://github.com/bearyjd/gatepath/issues/45) |
| **Networks** | Captive Wi-Fi | With the helper, open captive Wi-Fi only, not password-protected |

Sign-in pages are meant to close after 10 minutes and be recorded in a local audit
log. Desktop has [known gaps](docs/BLOCKERS.md#open) in both. On Android, a page has
no log entry if the system kills the app while it is open, or if you opened it inside
Gatepath and then closed the app. In version 1.2.2 and earlier, sign-ins opened from
Android's own notification have no time limit and are not logged.

Neither app has an account.

## Install

Gatepath is not in an app store yet. Downloads are on the
[latest release](https://github.com/bearyjd/gatepath/releases/latest). Gatepath does not
update itself, and only the latest release gets security fixes, so check that page now
and then.

**Android 10 or later**

1. Install `app-release.apk`.
2. In your VPN app, exclude Gatepath (often called split tunnelling).
3. Optional: [make Gatepath your sign-in app](docs/howto/android-default-sign-in-app.md).

**Linux desktop**

- **With isolation, on Fedora:** [build and install the RPM](desktop/README.md#native-fedora-installation).
  It includes the app and the helper, and DNF installs what they need. On image-based
  Fedora systems such as Bazzite, build it in a Fedora toolbox, layer it with
  `rpm-ostree install`, then reboot. CI tests the DNF route; we have not tested this one.
- **Helper only, for hosts that already have the rest:** `gatepath-netns-helper.raw` is
  the helper as a systemd sysext for x86-64. The host itself must already have
  [everything it needs](docs/DESKTOP_NETNS_DEPLOYMENT.md#what-the-host-must-already-have).
  The version 1.2.2 image has a known bug: a sign-in page address can make it send your
  username or home folder path to the portal. An RPM built from the current source has
  the fix.
- **Without isolation:** `gatepath.flatpak` (x86-64) is the app alone, on your normal
  network route. Install it with `flatpak install --user ./gatepath.flatpak` and start it
  with `flatpak run com.ventouxlabs.Gatepath`. It is allowed to use the helper if the host has it and its
  requirements, but we have not tested that.

The [desktop deployment guide](docs/DESKTOP_NETNS_DEPLOYMENT.md) covers the RPM and the
helper image.
Every release file is signed with cosign:
[how to verify a download](docs/RELEASING.md#4-verify-release-provenance-cosign).

## What it does not do

- **It does not contain a browser exploit.** The compartment mainly separates
  network traffic. It is not a virtual machine.
- **It does not judge the page.** Gatepath can't tell a real portal from a fake
  one. The page can send you to other sites and load trackers. Gatepath tries
  to count both in the sessions it logs, but blocks neither, because blocking breaks real
  sign-in pages.
- **It accepts invalid certificates from the portal's own host and its
  subdomains,** because many gateways use them. Other sites are checked as usual.
- **Expect it not to work with Android's "Block connections without VPN" on.**
  [Mullvad says](https://mullvad.net/en/help/split-tunneling-with-the-mullvad-app)
  that setting blocks excluded apps too. We have not tested it. If you
  turn it off to sign in, Android itself no longer stops your other apps using the
  Wi-Fi while the VPN is disconnected. Whether anything does then depends on your
  VPN app's own kill switch. Turn it back on afterwards.
- **On Android, Gatepath stays outside your VPN until you undo the exclusion.** Its
  own connectivity checks then never use the VPN. Only Gatepath is excluded, not
  your local network.
- **Diagnostics can send one DNS query to Cloudflare.** On Android they run
  when a sign-in page can't be opened or fails to load, or when you ask. In version 1.2.2
  and earlier they run each time the app detects a sign-in page. On desktop they run only
  when you press "Run diagnostics". The query uses your normal route or, on
  Android while a sign-in page is open, possibly the captive Wi-Fi.
- **Strict Private DNS can block portals** that are reached by hostname.
- **On desktop, having the helper does not guarantee isolation.** If it refuses, for
  example on a password-protected network or if you cancel the password prompt,
  Gatepath can still open the page on your normal route, and the page itself doesn't
  say so. If Gatepath detected a VPN, its main window shows a warning after you close
  the page. The exception is the offer to sign in behind a VPN, which stops
  instead.
- **On desktop with the helper, your computer has no Wi-Fi during sign-in.** The
  radio belongs to the compartment until you finish. The helper is a small
  system service that runs as root. It asks for an administrator
  password to start, and usually again to give the Wi-Fi back. **Answer that second
  prompt within 30 seconds of closing the page.** If you cancel it or answer late, a
  [known bug](docs/BLOCKERS.md#open) can leave the computer without Wi-Fi until you
  restart it. At the 10-minute limit the page stays open until you answer.
- **On desktop without the helper,** the page uses the normal route. An active
  VPN can stop it loading or hide the portal from Gatepath. With the helper,
  Gatepath can still offer to sign in behind a VPN, but we have not confirmed that
  with a real VPN client.

The [security model](docs/SECURITY_MODEL.md) has the full detail by platform, and
the [roadmap](docs/ROADMAP.md) separates what is proven from what is only claimed.

## Build from source

```bash
# Android (JDK 21 and the Android SDK)
cd android && ./gradlew :app:assembleDebug

# Desktop (Python 3.11+, GTK 4, WebKitGTK)
cd desktop && python -m pip install -e '.[gui]' && python -m gatepath
```

| Folder | Contents |
|---|---|
| [`android/`](android/README.md) | Kotlin and Jetpack Compose app |
| [`desktop/`](desktop/README.md) | Python and GTK 4 app, plus the Rust host helper |
| `mockportal/` | A fake captive portal, used by the tests |
| `tests/` | End-to-end tests on emulators, containers and virtual radios |
| [`docs/`](docs/README.md) | Security model, design and guides |

The two apps share a security model and an audit-log format, but
[no code](docs/ARCHITECTURE.md).

## Contributing and security

Start with [CONTRIBUTING](docs/CONTRIBUTING.md). Test reports from real captive
networks and real Wi-Fi cards are especially useful; the
[physical card checklist](docs/PHYSICAL_CARD_TEST.md) walks you through one.

Please report vulnerabilities privately, as described in [SECURITY](SECURITY.md).

## License

[GPL-3.0-or-later](LICENSE)
