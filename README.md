# Gatepath

A security-focused captive portal handler for **Android** and **Linux desktop**.

When you connect to a hotel, airport, or cafe WiFi, the network typically intercepts
HTTP traffic until you authenticate through their portal page. Gatepath gives you a
controlled, isolated window for completing that sign-in *without* exposing your VPN
tunnel, encrypted DNS, or normal browsing traffic to the portal operator.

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
- **Use a second device or a separate OS:** safe, but heavy.

**The approach: a compartment, the way Qubes does it.** Qubes doesn't ask you
to make your trusted VMs safer around a hostile network. It puts the hostile
thing in its own throwaway compartment and leaves everything else alone.
Gatepath does the same for the sign-in page: your VPN and kill switch stay
armed, and the portal is handled in a single-purpose compartment that is wiped
when you close it (cookies, cache and storage), with a local audit log of what
happened. Nothing else is asked to loosen up.

**What "compartment" means here, and what it does not.** It is not a Qubes VM.
There is no hypervisor boundary, so a portal page that escapes the WebView
would not meet a VM wall.

- **Android:** a dedicated app whose portal traffic is bound to the Wi-Fi
  network, checked per incident. If your VPN covers Gatepath, the system
  won't let it bind, so Gatepath refuses to load the portal and tells you why.
  The fix is to exclude Gatepath in your VPN app's split-tunnelling. That
  puts Gatepath's own connectivity probe outside the VPN, and strict Private
  DNS can still block portals reached by hostname.
- **Linux desktop, native helper:** the Wi-Fi radio is moved into its own
  network namespace and the sign-in window runs inside it. This is proven on
  virtual radios only; a run on a physical Wi-Fi card is still pending.
- **Linux desktop, Flatpak:** it cannot bind portal traffic to the Wi-Fi
  interface. It warns you when a VPN is active and, under a full-tunnel VPN,
  the portal may not load. Use the native helper if you need the guarantee.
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
├── android/      Kotlin / Jetpack Compose / Hilt — APK, F-Droid target
├── desktop/      Python 3.11+ / GTK4 / libadwaita / WebKit2GTK — Flatpak, Flathub target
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
| Keep VPN tunnel active during portal session           | Yes            | Best-effort, **user warned** |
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

## Distribution

| App      | Target store    | Notes |
|----------|-----------------|-------|
| Android  | F-Droid         | Reproducible builds, no proprietary deps. Play Store as a stretch goal. |
| Desktop  | Flathub         | `com.ventouxlabs.Gatepath.yml` is the manifest. |

## License

TBD (likely Apache-2.0 or GPL-3.0). Both apps will be open source.

## Status

**MVP — not yet released.** See [`docs/BLOCKERS.md`](docs/BLOCKERS.md) for outstanding
build-environment caveats.
