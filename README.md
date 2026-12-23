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

Gatepath opens the sign-in page, and only the sign-in page, in a temporary
compartment on the captive Wi-Fi. It wipes cookies, cache and storage when you
close it. Your VPN app and its settings are left alone.

<p align="center"><img src="docs/assets/how-it-works.svg" alt="The sign-in page goes through a temporary Gatepath compartment to the captive Wi-Fi. Every other app stays with your VPN." width="880"></p>

If you don't run an always-on VPN, you probably don't need Gatepath. Your
system's own sign-in window is fine.

## Where it stands

| | Android | Linux desktop |
|---|---|---|
| **Maturity** | The more complete app | Preview |
| **How it isolates** | Binds its own traffic to the captive Wi-Fi, and checks the binding each time | A host helper moves the Wi-Fi radio into its own network namespace |
| **What you must set up** | Exclude Gatepath in your VPN app | Install the host helper. Without it there is **no isolation** |
| **Tested on** | A physical Pixel with Tailscale and TorGuard ([results](docs/TESTING_ANDROID.md#physical-results-2026-12-06-to-2026-12-07)), plus an emulator leak test in CI | Virtual Wi-Fi radios only. A physical card test is [still pending](https://github.com/bearyjd/gatepath/issues/45) |
| **Networks** | Captive Wi-Fi | Open captive Wi-Fi only, not password-protected |

Both apps close the session after 10 minutes and keep a local audit log of what
happened. Neither has an account, and neither blocks trackers on the portal page:
they are counted and logged, because blocking them breaks real sign-in pages.

## Install

Gatepath is not in an app store yet. Downloads are on the
[latest release](https://github.com/bearyjd/gatepath/releases/latest).

**Android 10 or later**

1. Install `app-release.apk`.
2. In your VPN app, exclude Gatepath (often called split tunnelling).
3. Optional: [make Gatepath your sign-in app](docs/howto/android-default-sign-in-app.md).

**Linux desktop**

- `gatepath.flatpak` is the app. On its own it uses your normal network route.
- `gatepath-netns-helper.raw` is the host helper as a systemd sysext, which adds
  the isolation. It needs the app and its GTK/WebKit runtime on the host.
- On Fedora, you can build one RPM with the app and helper together using
  `desktop/gatepath-netns-helper/packaging/build-rpm.sh`.

The [desktop deployment guide](docs/DESKTOP_NETNS_DEPLOYMENT.md) covers each route.
Every release file is signed with cosign:
[how to verify a download](docs/RELEASING.md#4-verify-release-provenance-cosign).

## What it does not do

- **It does not contain a browser exploit.** The compartment separates network
  traffic. It is not a virtual machine.
- **On Android, excluding Gatepath from the VPN is permanent.** Gatepath's own
  connectivity check always travels outside the VPN. Only Gatepath is excluded,
  not your local network.
- **Android's "Block connections without VPN" may stop it.** That setting can
  also block excluded apps
  ([Mullvad says so for its app](https://mullvad.net/en/help/split-tunneling-with-the-mullvad-app)).
  We have not tested it. When Gatepath is blocked it tells you, and does not load
  the page.
- **Strict Private DNS can block portals** that are reached by hostname.
- **On desktop, your computer has no Wi-Fi during sign-in.** The radio belongs to
  the compartment until you finish.
- **On desktop without the helper,** the page uses the normal route. An active
  VPN can stop it loading or hide the portal from Gatepath.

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
