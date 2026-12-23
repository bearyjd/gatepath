# Gatepath — Roadmap

This roadmap captures the gaps between **what the project claims** and **what is
actually proven / shippable**, prioritised through an AI-first-engineering lens
(eval coverage over anecdotal confidence; stable, typed contracts that can't
silently drift; deterministic tests; rollout safety).

It is a living planning doc. Items are grouped by leverage toward the product's
core intent, not by effort.

## The intent (the thing every item is measured against)

Gatepath confines captive-portal traffic so it **cannot leak** onto the user's
other connections (VPN, encrypted DNS, normal browsing):

- **Android** — `ConnectivityManager.bindProcessToNetwork()` binds the portal
  WebView to the captive `Network`.
- **Desktop** — a privileged helper moves the Wi-Fi PHY into a throwaway network
  namespace, runs the portal WebView there, and tears it down.

Confinement now has automated traffic-boundary evidence: Android emulator tests
exercise covering/excluding VPN modes, and desktop `mac80211_hwsim` tests execute
the real privileged namespace path and trusted-network no-leak check. Physical
Wi-Fi adapter/open captive AP validation remains pending (#45). Off-domain and
tracker traffic is observed and counted, allowed to load for portal compatibility.

---

## P0 — Evals that test the actual intent

### P0.1 — No-leak sentinel test (both platforms)
**Status:** **proven on both platforms (2026-09: Android re-proven with a
separate VPN owner; see below).** Desktop — see P0.2. Android — a
debug-only `VpnService` leak detector + harness + the D1-liveness/D2-confinement
assertion run green end-to-end on the CI emulator (`android-e2e`): an unbound
liveness probe reaches the default route (D1) while the WiFi-bound portal session's
own attempt to reach the sentinel egresses WiFi and never hits the VPN sink (D2),
non-vacuously — a positive control confirms the WebView actually attempted the
sentinel. The VPN-as-default leak-detector mechanism is also confirmed on a
physical Pixel. Release builds provably exclude the apparatus (`release-vpn-guard`).

Stand up a sentinel the confined client **must not** reach, and fail the test if
it does:
- **Desktop** (`tests/e2e-docker` + `tests/e2e-hwsim`): the no-leak invariant is
  **proven end-to-end** — the `tests/e2e-hwsim/` harness drives the **real**
  privileged helper against a `mac80211_hwsim` virtual radio (the real kernel
  Wi-Fi stack: nl80211/cfg80211, `wpa_supplicant`, DHCP, `iw phy set netns`) and
  asserts the trusted-net sentinel is **unreachable** from inside the netns while
  the captive portal IS reachable. The virtual-radio run passed three times on
  a Bazzite host. The Docker harness exercises the portal flow and checks that
  off-domain requests are allowed and counted within the confined path (with
  faked PHY). It runs in CI (`desktop-e2e.yml`).
- **Android** (`tests/e2e-android`): **proven (2026-09: re-proven with a
  separate VPN owner; see below)** — a debug-only `VpnService`
  becomes the default network; the assertion verifies an unbound probe reaches the
  sentinel (D1) and the WiFi-bound portal session's sentinel attempt never reaches
  the VPN sink (D2), with a positive control that the WebView actually attempted
  it. Green on the CI emulator; release builds provably exclude the apparatus
  (`release-vpn-guard`). (The literal claim in `SECURITY_MODEL.md`.)

  The original proof ran with Gatepath owning the test VPN, which grants
  protect rights; `covering` mode (2026-09) reruns it with a separate VPN
  owner and asserts fail-closed `Tunnelled`; `excluding` mode proves the
  product contract end-to-end.

  The [physical Android run](TESTING_ANDROID.md#physical-results-2026-12-06-to-2026-12-07)
  records classification and sign-in results for Tailscale and TorGuard on a
  captive WPA guest network, along with the remaining Private DNS cases.

### P0.2 — Virtual-radio integration harness (`mac80211_hwsim` + `hostapd`)
**Status:** **done — validated end-to-end on a `mac80211_hwsim` virtual radio.**
The `tests/e2e-hwsim/` harness proves the full privileged path and the no-leak
invariant: PHY move into a throwaway `gatepath` netns → in-netns `wpa_supplicant`
re-association → DHCP → portal WebView runner → teardown. The trusted-net
sentinel is UNREACHABLE from inside the netns; the captive portal IS reachable.
All three virtual-radio runs passed on a Bazzite host. `mac80211_hwsim` exercises
the kernel Wi-Fi stack (nl80211/cfg80211). This resolves BLOCKER-DESK-003's
software-validation gate. The physical Wi-Fi card check remains open.

---

## P1 — Stable contracts (no hidden drift)

### P1.1 — `UnsupportedSecurity` contract drift + drift guard
**Status:** core fix landed (#51). Wire-error guards and a shared schema for
the D-Bus method and signal signatures are in CI. Nonprivileged wire coverage
for NetworkManager's AP security flags is in CI too (`tests/nm_wire/`, #252).

The Rust helper could emit `RefusalReason::UnsupportedSecurity` (secured captive
network refused pre-setup), but the Python `RefusalReason` enum and
`from_dbus_error_name` mapping (`desktop/gatepath/netns_client.py`) omitted it,
so the UI saw `UNKNOWN`. #51 fixed the mapping and added a cross-language drift
guard (`test_python_refusal_reasons_cover_every_rust_variant`) that parses
`RefusalReason::as_str()` out of the Rust `lib.rs`.

**Guard refinements — DONE (2026-06-30, `test_netns_client.py`):** the guard now
parses the real wire-error enum (`HelperError` in `dbus_service.rs`, excluding the
`#[zbus(error)]` `ZBus` passthrough) and **round-trips every wire name through
`from_dbus_error_name`**, asserting non-`UNKNOWN` *and* the correct member — so it
catches the exact #51 failure (value present, mapping entry absent) AND
wrong-mappings, which the old enum-value-membership check could catch neither of.
Added: a non-vacuity/teeth test (synthetic name → `UNKNOWN`; parser must yield the
exact expected variant count); a lockstep test pinning `HelperError` ↔
`RefusalReason::as_str()` 1:1 (modulo teardown-only `NotActive`, which the old
`as_str`-based guard structurally could not cover) so `from_refusal` totality is a
tested invariant; the `PascalCase↔snake` 1:1 convention documented; parse-failure
messages name the likely cause; and `schema-parity.yml` cross-referenced as the
heavier alternative. Mutation-tested (missing + swapped mapping both fail the
guard) and independently code-reviewed (APPROVE; 5 LOW hardening notes applied).

**Bigger drift guard — DONE (2026-07-21) for the interface surface.** The
`schema-parity.yml` pattern now covers the **D-Bus method/signal signatures**: a
shared artifact `docs/netns_helper_dbus_contract.json` that both sides validate
against in CI (`dbus-contract-parity.yml`). The Rust side introspects the real
zbus interface **without a bus** (`src/dbus_contract_test.rs` calls the
macro-generated `Interface::introspect_to_writer` on the interface built over
the backend fakes, then asserts every method's in/out signature + the
`PortalSubprocessExited` signal args match the artifact, both directions). The
Python side (`test_dbus_contract.py`) pins the client's bus/path/interface
constants, method arities, and the `SubprocessExit` payload against the same
artifact. This moves the `LaunchPortal` arity + `PortalSubprocessExited`
signal-shape drift-detection into CI **without needing a live bus** — the
mechanism the old `#[ignore]`d integration tests couldn't. Error *names* stay
guarded by `test_netns_client.py`. The error-name *prefix* is now pinned on
BOTH sides against the artifact: Python checks its `ERROR_PREFIX` const, and
`dbus_error_prefix_matches_contract` (Rust) source-parses the
`#[zbus(prefix = …)]` literal from `dbus_service.rs` and asserts it (+ the
trailing `.`) equals the contract — so a lone edit of the Rust prefix now fails
in CI. The `#[ignore]`d `tests/dbus_integration.rs` live-wire
round-trip checks (real bus/polkit/NM, incl. `active_ap_state`'s open/secured
read) now run via `--ignored` in the manual-dispatch `desktop-hwsim.yml`
(self-hosted; unverified until its next dispatch). `tests/nm_wire/` covers the AP
Flags/WpaFlags/RsnFlags read without the self-hosted runner (python-dbusmock, #252).

### P1.2 — Property/fuzz the privileged boundary validators
**Status:** **DONE — `proptest` (2026-06-30) + `cargo-fuzz` (2026-07-23).** In-CI
property tests and an out-of-CI coverage-guided fuzzer now both cover the five
validators. **Why it matters:** these validators *are* the trust boundary;
example-only tests can miss what an agent-introduced refactor breaks.

`proptest` properties now cover `validate_interface_name` (validation.rs) and
`validate_portal_url` + the DESK-004 display validators
(`validate_wayland_display` / `validate_display` / `validate_xauthority`,
spawn.rs). Over arbitrary input, each validator is asserted to **never panic** and
to **uphold its security invariant on every accepted value** — no forbidden
(VPN/tunnel/bridge/loopback) interface ever accepted, http(s)-only URLs, no
control bytes, and the per-value charset/shape (DISPLAY needs `:`; XAUTHORITY
absolute + no `..` segment). Generators union wild bytes with structured forms so
the accept paths actually fire (a pure-random generator would pass vacuously), and
the suite is **mutation-tested** (default-allow iface, accept-all-schemes URL, and
a dropped `..` check each make a property fail). Runs under the existing
`cargo test` CI (`cargo fmt`/`clippy -D warnings`/`test` all green); no production
code changed.

**`cargo-fuzz` — DONE (2026-07-23):** `desktop/gatepath-netns-helper/fuzz/`
adds a libFuzzer target per validator (`validate_interface_name`,
`validate_portal_url`, `validate_wayland_display`, `validate_display`,
`validate_xauthority`). Each asserts the same two properties as the proptest
suite over coverage-guided input — *never panics* (libFuzzer catches any
panic/abort) and *anything accepted is provably safe* (a drift-free acceptance
oracle, re-checked through public APIs only, so no private allowlist/const is
duplicated). It complements, not replaces, the in-CI proptests: fuzzing reaches
`url::Url::parse`'s state space far more deeply (a 25 s smoke run hit ~2.8 k
edges / 12.5 k features on the portal-URL target vs. the regex generators). Per
this item's original note it needs **nightly + an out-of-CI run**, so it is not a
PR gate; the crate is its own workspace so the parent `cargo
build`/`test`/`clippy`/`fmt` never descend into it. It *does* run as a
**scheduled nightly soak** (`.github/workflows/fuzz.yml`): each target time-boxed
on nightly Rust, corpus persisted across nights so coverage compounds, a crash
fails the run + uploads a reproducer (`workflow_dispatch` for on-demand runs).
Run + replay recipes in `fuzz/README.md`. Smoke-run clean on all five targets.

---

## P2 — Rollout safety (the intent isn't met if users can't run it)

### P2.1 — Native desktop and helper packages
**Status:** **sysext done (2026-06-30); complete native RPM done (2026-10-04)** — both
packaging paths now ship. `DESKTOP_NETNS_DEPLOYMENT.md` analysed sysext vs RPM but shipped no
artifact; now `desktop/gatepath-netns-helper/packaging/build-sysext.sh` produces a
`systemd-sysext` squashfs image (binary + runner + unit + D-Bus policy/activation +
polkit action + tmpfiles.d + `extension-release` `ID=_any`), `validate-sysext.sh`
structurally checks it, and a `build-sysext` CI job (`desktop.yml`) builds,
validates, and uploads it. Every file installs under `/usr`, so it overlays a
read-only `/usr` with **no source edits**; build + install steps are in
`DESKTOP_NETNS_DEPLOYMENT.md` §6. **The RPM alternative (Option A) now ships too:**
`packaging/build-rpm.sh` builds `gatepath-netns-helper.spec`, which installs the
Python desktop app, launcher/assets, portal runner and helper to canonical
`/usr` paths (so `PORTAL_RUNNER_PATH` etc. work with no source edits) plus the
logrotate config natively into `/etc` (`%config(noreplace)`), with
runtime `Requires` (`iproute`/`iw`/`wpa_supplicant`/a DHCP client) plus required
Python GObject/Cairo, D-Bus, GTK4, libadwaita and WebKitGTK dependencies, and
systemd/tmpfiles scriptlets for the D-Bus-activated unit. Fedora CI builds and
installs with optional dependencies disabled, then imports the installed app,
UI/runner outside the source checkout and checks malformed-URL rejection. The sysext
still needs the host Python app/runtime installed separately. **Follow-ups:** a real
`systemd-sysext merge` + helper-start smoke test on a privileged host (the
self-hosted runner is the natural place); a full Fedora
dist-git submission (regenerate crate BuildRequires with `rust2rpm`, switch to the
`%cargo_*` macros — the shipped spec builds straight from the vendored `Cargo.lock`).

### P2.2 — Android release pipeline
**Status:** **pipeline done (2026-06-30)**; needs your keystore to sign.
`app/build.gradle.kts` has an env-based release `signingConfig` (unsigned
fallback so PR CI stays green); `.github/workflows/release.yml` is tag-triggered
(`v*`) and builds the AAB + APK + SBOM and publishes a GitHub Release (signed
when the `ANDROID_*` secrets are set, else labelled unsigned);
`fastlane/metadata/android/en-US/` (repo root — where F-Droid's importer
scans) carries the store listing
(title/descriptions/changelog) for F-Droid + Play; `docs/RELEASING.md` documents
keystore generation, the secrets, cutting a release, and F-Droid submission.
**Your action:** generate a release keystore + set the four `ANDROID_*` GitHub
secrets (RELEASING.md §1–2). F-Droid signs with its own key, so it needs the
metadata + an fdroiddata recipe, not your keystore.

### P2.3 — Supply-chain hardening
**Status:** **core done (2026-06-30); keyless release signing done (2026-07-22),
extended to the desktop artifacts (2026-07-23) — all release artifacts now
covered.**
`cargo-audit` already scanned Rust advisories; `.github/dependabot.yml` opens
weekly grouped update PRs across all four ecosystems (cargo, pip, gradle,
github-actions); `.github/workflows/supply-chain.yml` adds a `pip-audit` job
(Python deps) and a `syft` SBOM job (CycloneDX, all ecosystems). **Signed
releases — DONE for the Android release artifacts:** `release.yml` now signs
every published artifact (AAB, APK, SBOM) with **keyless cosign** (Sigstore:
GitHub OIDC → Fulcio → Rekor, `id-token: write`, no long-lived keys), emitting a
`<artifact>.cosign.bundle` per artifact; verification recipe in
`docs/RELEASING.md §4`. This is provenance, independent of the optional Android
keystore signature (P2.2). Only exercised on a real `v*` tag (OIDC needs a live
Actions run) — not by PR CI. **Desktop artifacts now covered too:** the
netns-helper sysext (`gatepath-netns-helper.raw`) and the Flatpak bundle
(`gatepath.flatpak`) are built by `release.yml` (`sysext-release` /
`flatpak-build` + `flatpak-release`), keyless-cosign signed, and attached to the
same Release — verifiable with the same `docs/RELEASING.md §4` recipe (the
identity is the workflow file, not the artifact).

---

## P3 — Operability

### P3.1 — Field diagnostics / troubleshooting
**Status:** **desktop done (2026-06-30); Android in-app share done (2026-07-01).**
`docs/TROUBLESHOOTING.md` documents the desktop preconditions, the 14
`RefusalReason` causes/fixes, the 12 diagnosis findings, how to
read the audit logs, and common scenarios; and
`desktop/gatepath-netns-helper/packaging/collect-diagnostics.sh` produces a
support bundle with unit status, journal, sysext/netns/NM state, tool versions,
and helper and user audit logs. Review and manually redact the bundle before
sharing. [Support bundle privacy](TROUBLESHOOTING.md#privacy)

**Android in-app "Share Diagnostics" — DONE (2026-07-01):** an always-reachable
"Share diagnostics" button on `MainScreen` opens a redaction-choice dialog, then
fires `Intent.ACTION_SEND` of a text bundle carrying an app/platform header, the
latest `DiagnosisResult` (top finding + recommended action + all findings), and
the `audit.jsonl` lines. The file is handed out through a **non-exported**
`FileProvider` (only the `diagnostics/` cache subdir is exposed) with a per-share
`FLAG_GRANT_READ_URI_PERMISSION`. Android redaction covers SSID, gateway IP, and
portal domain and is **on by default**. Null identifiers stay null. It
scrubs in two passes so an identifier can't slip through a free-text field: audit
entries object-level, plus the diagnosis render (known identifiers replaced + bare
IP literals masked, so a probe error like `UnknownHostException: portal.example.com`
can't leak). The bundle-assembly + redaction logic lives in the pure, Android-free
`diag/DiagnosticsBundle.kt` and is covered by the no-Android-SDK JVM suite
(`run-jvm-tests.sh`, 10 new tests incl. non-vacuity "SSID/portal-domain/IP must not
leak" checks); the platform I/O + share sheet live in `share/DiagnosticsSharer.kt`
+ `MainActivity`, verified by the Android CI build.

**Diagnostics expansion — DONE (2026-07-19):** the diagnosis vocabulary grew to a
shared **12-cause** set (network probes — DNS hijack, HTTPS-only, portal redirect
loop, clock skew — on top of the original context probes) and the in-app diagnosis
panel now ships on **both** platforms: Android (`MainScreen`, automatic; after 1.2.2 only when the page can't be opened or fails to load) and
desktop (the "Run diagnostics" button in the monitoring window, manual-run today).
Sequence: #79/#80 (Android context + network probes), #82/#83 (desktop engine
package + panel), and a cross-platform **cause-parity drift guard**
(`desktop/tests/test_cause_parity.py`) that parses the Kotlin `DiagnosticReport`
sealed interface and asserts desktop `Cause` == Kotlin − the Android-only causes
(now just `SandboxedWebView`, `CellularFallback`). This uses source parsing, like
the refusal-reasons guard in P1.1. **`PrivateDnsBlocking` is now
shared:** desktop detects strict systemd-resolved DNS-over-TLS
(`private_dns_probe` + `_detect_private_dns` reading resolved's `DNSOverTLS`
property over the `org.freedesktop.resolve1` D-Bus interface, so it works
inside the Flatpak sandbox); DoH-forwarder detection is intentionally **not**
implemented — no D-Bus/portal signal exists and the only host paths are
sandbox-escape-tier, so it's a documented desktop gap (see `docs/BLOCKERS.md`),
not a fuzzy probe.

---

## Known limitations (intentional, tracked elsewhere)

- **The desktop helper re-associates only with open captive networks.** Secured
  (WPA2-PSK/EAP) re-association requires access to NetworkManager's secret
  store. The helper models PSK as `WifiSecurity::Psk` and returns
  `ConnectivityError::Unsupported` for secured networks.
- **Physical desktop Wi-Fi confirmation is pending.** The privileged path and
  no-leak invariant have been validated on `mac80211_hwsim` virtual radios.
  The [physical-card checklist](PHYSICAL_CARD_TEST.md) covers real firmware,
  helper operation, and MAC carry-through.
- **Desktop VPN-trigger coverage uses mocked NetworkManager.** The GTK app
  opens a portal detected by the HTTP probe through
  `portal_launcher.PortalLauncher`. When the probe fails behind a VPN and
  NetworkManager reports `PORTAL` for the Wi-Fi device, the app shows a consent
  banner and requests the helper only after the user clicks Open (#234).
  Since #250 the offer appears only if the bus says the helper is running or can be
  started. Version 1.2.2 and earlier can show it without a reachable helper.
  Detection prefers the **event-driven NetworkManager D-Bus-signal path**
  (`portal_monitor.NMSignalMonitor` +
  `DbusNMConnectivitySignals`, subscribing to NM's manager `StateChanged` and to
  per-device `Ip4Connectivity` changes, with a bounded 20 s re-read (5 min per
  activation, hourly tick cap, Wi-Fi only), one check at start, and
  re-probing to confirm), falling back to the 30-second polling `Monitor` when
  dasbus/NM is unavailable. The [Docker `vpn-trigger` scenario](../tests/e2e-docker/README.md#scenario-vpn-trigger-nm-portal-behind-a-vpn-234-238)
  exercises the real GTK app against mocked NetworkManager: a device-only
  `PORTAL` signal wakes the app even while the manager is silent (#238/#239).
  The helper refuses on the veth after the scripted click, and the app shows
  a refusal banner without an in-process fallback. Whether real NetworkManager
  reports `PORTAL` on Wi-Fi under a real full-tunnel VPN (H1) remains unverified.
  See [the security model](SECURITY_MODEL.md).

---

## What's already solid (so this roadmap is calibrated, not alarmist)

- Strong unit coverage (Rust + pytest + Android JVM) with pinned privileged argv.
- Android emulator and desktop Docker portal-flow tests, plus privileged
  `mac80211_hwsim` coverage of the desktop namespace/no-leak path. Off-domain
  requests are observed and counted rather than blocked.
- Three cross-language drift guards: `schema-parity.yml` (audit-log schema,
  desktop/Android), `test_netns_client.py` (Rust helper refusal/wire-error names),
  and `test_cause_parity.py` (diagnostic cause vocabulary, Android/desktop).
- `cargo-audit` in CI; an `unsafe`-free privileged crate (`unsafe_code = "deny"`).
- Unusually honest docs and blocker tracking (`BLOCKERS.md`, `SECURITY_MODEL.md`).

The gaps above are about **proving the core invariant** and **shipping** — not
cleanup.
