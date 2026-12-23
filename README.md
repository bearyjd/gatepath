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
you reach the page. So most people turn the VPN off, and every app on the device
is exposed to a network they don't trust.

On Android, and on Linux with the host helper, Gatepath opens the sign-in page in
a temporary compartment on the captive Wi-Fi. It wipes cookies, cache and storage
when you close it. Gatepath never changes your VPN's settings. On Android you
exclude Gatepath in your VPN app yourself.

<p align="center"><img src="docs/assets/how-it-works.svg" alt="On Android, and on Linux with the host helper: Gatepath's sign-in window runs in a temporary compartment that uses the captive Wi-Fi. Everything else stays with your VPN." width="880"></p>

If you don't run an always-on VPN, you probably don't need Gatepath. Your
system's own sign-in window is fine.

## Where it stands

| | Android | Linux desktop |
|---|---|---|
| **Maturity** | The more complete app | Preview |
| **How it isolates** | Binds its own traffic to the captive Wi-Fi, and checks the binding each time | A host helper moves the Wi-Fi radio into its own network namespace |
| **What you must set up** | Exclude Gatepath in your VPN app, and keep Android's "Block connections without VPN" off ([why](#what-it-does-not-do)) | Install the host helper. Without it there is **no isolation** |
| **Tested on** | One Pixel running GrapheneOS, with Tailscale and TorGuard, on a test router ([results](docs/TESTING_ANDROID.md#physical-results-2026-12-06-to-2026-12-07)), plus an emulator leak test in CI | Virtual Wi-Fi radios only. A physical card test is [still pending](https://github.com/bearyjd/gatepath/issues/45) |
| **Networks** | Captive Wi-Fi | With the helper, open captive Wi-Fi only, not password-protected |

Sessions on desktop, and those you start inside the Android app, are meant to close
after 10 minutes and be recorded in a local audit log. Desktop has
[known gaps](docs/BLOCKERS.md#open) in both. **Sign-ins opened from Android's
own "Sign in to network" notification are not covered by either yet.** They stay
open until you close them, unless Gatepath notices that sign-in worked. Off-site
links, trackers and certificate errors are not counted there either.

Neither app has an account.

## Install

Gatepath is not in an app store yet. Downloads are on the
[latest release](https://github.com/bearyjd/gatepath/releases/latest).

**Android 10 or later**

1. Install `app-release.apk`.
2. In your VPN app, exclude Gatepath (often called split tunnelling).
3. Optional: [make Gatepath your sign-in app](docs/howto/android-default-sign-in-app.md).

**Linux desktop**

- **With isolation, on Fedora:** [build and install the RPM](desktop/README.md#native-fedora-installation).
  It includes the app and the helper, and DNF installs what they need. On image-based
  Fedora systems such as Bazzite, build it in a Fedora toolbox and layer it with
  `rpm-ostree install`.
- **Helper only, for hosts that already have the rest:** `gatepath-netns-helper.raw` is
  the helper as a systemd sysext for x86-64. The host itself must already have
  [everything it needs](docs/DESKTOP_NETNS_DEPLOYMENT.md#what-the-host-must-already-have).
- **Without isolation:** `gatepath.flatpak` is the app alone, on your normal network
  route. It is allowed to use the helper if the host has it and its
  requirements, but we have not tested that.

The [desktop deployment guide](docs/DESKTOP_NETNS_DEPLOYMENT.md) covers each route.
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
- **Diagnostics can send one DNS query to Cloudflare.** On Android they run each time
  the app detects a sign-in page. On desktop they run only when you press "Run
  diagnostics". The query uses your normal route or, on
  Android while a sign-in page is open, possibly the captive Wi-Fi.
- **Strict Private DNS can block portals** that are reached by hostname.
- **On desktop, having the helper does not guarantee isolation.** If it refuses, for
  example on a password-protected network or if you cancel the password prompt,
  Gatepath can still open the page on your normal route. It warns you only if it
  detects a VPN. The exception is the offer to sign in behind a VPN, which stops
  instead.
- **On desktop with the helper, your computer has no Wi-Fi during sign-in.** The
  radio belongs to the compartment until you finish. The helper asks for an
  administrator password to start, and may ask again to give the Wi-Fi back. The
  10-minute limit may not take effect until you answer.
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
