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
| **Networks** | Captive Wi-Fi | Open captive Wi-Fi only, not password-protected |

Sessions on desktop, and those you start inside the Android app, close after 10
minutes and are recorded in a local audit log. **Sign-ins opened from Android's
own "Sign in to network" notification are not covered by either yet.** They stay
open until sign-in is detected or you close them.

Neither app has an account.

## Install

Gatepath is not in an app store yet. Downloads are on the
[latest release](https://github.com/bearyjd/gatepath/releases/latest).

**Android 10 or later**

1. Install `app-release.apk`.
2. In your VPN app, exclude Gatepath (often called split tunnelling).
3. Optional: [make Gatepath your sign-in app](docs/howto/android-default-sign-in-app.md).

**Linux desktop**

- **With isolation, on Fedora:** build and install the RPM with
  `desktop/gatepath-netns-helper/packaging/build-rpm.sh`. It includes the app, the
  helper and what they need, so you don't need the Flatpak.
- **With isolation, on image-based systems such as Bazzite:**
  `gatepath-netns-helper.raw` is the helper as a systemd sysext. It also needs the
  `gatepath` Python package, GTK 4 and WebKitGTK installed on the host itself.
- **Without isolation:** `gatepath.flatpak` is the app alone. It uses your normal
  network route.

The [desktop deployment guide](docs/DESKTOP_NETNS_DEPLOYMENT.md) covers each route.
Every release file is signed with cosign:
[how to verify a download](docs/RELEASING.md#4-verify-release-provenance-cosign).

## What it does not do

- **It does not contain a browser exploit.** The compartment mainly separates
  network traffic. It is not a virtual machine.
- **It does not judge the page.** Gatepath can't tell a real portal from a fake
  one. The page can send you to other sites and load trackers. Gatepath counts
  both but blocks neither, because blocking breaks real sign-in pages.
- **It accepts invalid certificates from the portal's own host,** because many
  gateways use them. Other sites are checked as usual.
- **Expect it not to work with Android's "Block connections without VPN" on.**
  [Mullvad says](https://mullvad.net/en/help/split-tunneling-with-the-mullvad-app)
  that setting blocks excluded apps too. We have not tested it. You would have to
  turn it off to sign in.
- **On Android, Gatepath stays outside your VPN until you undo the exclusion.** Its
  own connectivity check then never uses the VPN. When it diagnoses a problem it
  also sends one DNS query to Cloudflare. Only Gatepath is excluded, not your
  local network.
- **Strict Private DNS can block portals** that are reached by hostname.
- **On desktop with the helper, your computer has no Wi-Fi during sign-in.** The
  radio belongs to the compartment until you finish.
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
