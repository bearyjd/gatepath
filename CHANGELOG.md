# Changelog

All notable changes to Gatepath are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project aims to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Gatepath is **two independent apps** — `android/` (Kotlin/Compose) and `desktop/`
(Python/GTK4 + a privileged Rust netns helper) — sharing a security model and an
audit-log schema; entries tag the platform where it isn't obvious. The living,
detailed status lives in [`docs/ROADMAP.md`](docs/ROADMAP.md).

## [Unreleased]

## [1.2.3] - 2026-12-24

### Changed

- **Android:** diagnostics, which can send one DNS query to Cloudflare, no longer run
  on every sign-in. They run when a page can't be opened or fails to load, or when
  you ask.
- **Android:** a network that looks captive but shows no sign-in page is checked less and
  less often instead of on every signal change.
- **Android:** when a VPN blocks sign-in, Gatepath now tells you to exclude it in
  your VPN app instead of pausing the VPN, and names the "Block connections
  without VPN" setting. Diagnostics now recheck the Wi-Fi when a VPN is up, and
  say the VPN "may be" the cause unless Android refused Gatepath's connection.
- **Desktop:** the waiting screen no longer suggests pausing your VPN. Diagnostics
  and the VPN warning mention pausing only as a last resort. The message after
  the helper refuses a VPN sign-in offer still says to pause the VPN.

### Fixed

- **Android:** a redacted diagnostics file could contain full sign-in page addresses,
  including your MAC address or a session token, after a redirect loop. MAC addresses
  in the usual formats are now hidden too, and full web addresses in error and
  console messages are cut to the site name.
- **Android:** Gatepath's own requests no longer name your phone model and Android build.
- **Android:** a sign-in page that asks "leave this page?" could keep itself open after
  its session ended, and use your VPN or mobile data from then on.
- **Android:** sign-in pages sized by the height of the screen could look squashed or
  blank, because the page was told that height was zero.
- **Android:** one bad certificate on an embedded image or script covered a working
  sign-in page with "Sign-in page blocked for safety".
- **Android:** cookies left by a sign-in page that Android killed in the background are
  now wiped before the next page loads.
- **Android:** closing the app with a sign-in page open is now normally recorded in the
  audit log. An entry can still be missing if Android kills the app, which swiping it
  away can cause.
- **Desktop:** the root helper could hang and leave the computer without Wi-Fi until
  a restart, if the app crashed or the second administrator prompt was cancelled or
  answered more than 30 seconds after the sign-in page closed.
- **Android:** sign-ins opened from the system's "Sign in to network"
  notification now close after 10 minutes and are recorded in the audit log, like
  sign-ins started inside the app. A page still in use at 10 minutes closes too,
  without a warning.
- **Desktop:** the VPN sign-in offer no longer appears when the host helper
  is missing or unreachable. Gatepath checks before each offer, without
  starting the helper.

### Security

- **Desktop:** the host helper's D-Bus libraries (zbus, zvariant) are updated past
  RUSTSEC-2026-0724, -0740 and -0741. Any local user can send the helper a
  message, and a crafted one could cut it off the bus or use much memory
  (from the advisories; not reproduced here).
- **Desktop:** the confined sign-in window can no longer write directly to the
  user's home directory, including Gatepath's own settings and state. Its caches
  go to a private, size-capped area that disappears when the window closes.
- **Desktop:** a sign-in page address can no longer make the host helper add
  your username or home directory path to it, which would have sent them to the
  portal.
- **Android:** the audit log no longer stores the full sign-in address when Gatepath
  cannot read a host name from it. Entries written by earlier versions may still
  contain one; check them before sharing diagnostics.

## [1.2.2] - 2026-12-07

### Added

- **Desktop:** when a VPN hides a portal from Gatepath's probe but NetworkManager
  reports captive Wi-Fi, Gatepath offers to open a confined sign-in window.
  The offer also works when only the Wi-Fi device's connectivity changes.
  Gatepath asks before moving the interface and limits these attempts to four
  per rolling hour. (#234, #238)

### Fixed

- **Android:** the app and its launch screen follow the system light or dark
  theme. The sign-in WebView continues to request light styling from portal
  pages. (#241)
- **Desktop tests:** the PolicyKit fixture no longer restarts the host's
  polkit service. (#235)

### Security

- **Desktop:** the host helper checks the Wi-Fi interface's MAC address before
  bringing up the interface in the namespace and again after DHCP. A mismatch
  aborts setup and tears down the namespace before the WebView opens. After
  sign-in, Gatepath warns if NetworkManager
  gives a random-MAC profile a different address when it reconnects. The helper
  records the check without logging the address. (#224)
- **Desktop:** routine portal detection and opening messages log the hostname.
  Debug logging can include the full portal URL, including its query string. (#238)
- **Desktop:** the source-tree diagnostics collector now masks SSID, gateway IP,
  and portal domain fields in audit records when run with `--redact`, including
  the JSON format written by the desktop app. Review the full bundle before
  sharing it.
- **Desktop:** the host helper updates `serde_json` to 1.0.157 to address
  RUSTSEC-2026-0649 and RUSTSEC-2026-0650.

## [1.2.1] - 2026-12-04

Metadata-only release: there are no code changes since 1.2.0. It corrects the
1.2.0 release notes and AppStream text, which wrongly said the desktop was
unchanged. Only version strings, release metadata and documentation differ
from 1.2.0; no application or helper source changed.

## [1.2.0] - 2026-12-04

> The AppStream metainfo shipped in the v1.2.0 tag said "Desktop is unchanged
> in this release", and the first published notes listed only the Android items.
> The desktop app and host helper did change, including the security fixes
> below. This section corrects the record on `main`; the corrected text ships
> in 1.2.1 (the v1.2.0 artifacts still carry the old metainfo text).

### Added

- **Desktop:** the native Fedora RPM (package name `gatepath-netns-helper`,
  kept so existing helper installs upgrade) now installs the whole desktop
  app: the `gatepath` launcher, the Python app, the application-menu entry,
  icon, metainfo and the portal runner, together with the helper. It requires
  GTK 4, libadwaita, WebKitGTK 6.0, `python3-dasbus`, `dhcp-client`,
  NetworkManager, polkit and `gobject-introspection` (for GTK's cairo
  typelib). The RPM now requires `dhcp-client` specifically (it previously
  accepted `dhcpcd` or `busybox` as alternatives), so a host with only `dhcpcd`
  must install `dhcp-client`. No separate pip install or Flatpak is needed on
  Fedora.
- **Android:** the system sign-in screen now detects a completed sign-in by
  itself. While the login page is showing (and the screen is in the foreground)
  it re-probes the network every ~2 s (every 5 s after the first minute; at most
  10 minutes of watching in total, and a sign-in that clears while the screen is
  stopped is still detected on return). Once a probe has been redirected to the portal, two 204
  answers in a row make it tell Android to re-check the network, show "Signed
  in" and close. Previously Android only re-checked after Dismiss, back or
  swipe-away, and otherwise took minutes to notice, leaving the network flagged
  captive until the user tapped Dismiss. A venue that answers the probe with 204
  before login never triggers this handoff, and neither does the "try signing in
  anyway" page; tap Dismiss there.
- **Android:** a sign-in log on the system sign-in screen. A "Log" button
  (between the title and Dismiss) and an "Export log" button on every status
  card export Gatepath's own step-by-step record of the sign-in: what Android
  handed over, the probe result, whether the Wi-Fi pin was granted, the
  classification, each page loaded, screen rebuilds, and what Gatepath told
  Android when the screen closed. URLs are reduced to hostnames and MAC
  addresses are masked before anything is recorded.

### Fixed

- **Android:** the Tailscale exit-node check (a connection to
  `100.100.100.100:80`) now runs only when a VPN interface carries a
  Tailscale-range address (100.64.0.0/10 or `fd7a:115c:a1e0::/48`) or is named
  `tailscale*`. With only another VPN up (e.g. TorGuard) it was sent into that
  VPN's tunnel, telling its provider that the user checks for Tailscale. Other
  VPNs that also use 100.64.0.0/10 (e.g. Cloudflare WARP) are still probed. One
  interface that cannot be read no longer stops the check for the others.
- **Android:** after a screen lock, a screen timeout or a switch to another
  app in the middle of a sign-in, the sign-in page no longer loads over the
  VPN or mobile data. Gatepath let go of the Wi-Fi when it went to the
  background and never took it back, so the page's next steps (the form you
  submit, the pages it opens) left over the wrong route, and a portal only
  reachable on the hotel Wi-Fi failed. Now Gatepath only pauses its hold on the
  Wi-Fi while in the background and puts it back when you return. It also asks
  the sign-in page to go blank as soon as the sign-in screen leaves view, before
  it pauses that hold (the blank itself finishes a moment later), and the page
  is reloaded from the portal's address when you come back and Gatepath holds
  the Wi-Fi again. Anything you had typed into the page is lost. While
  Gatepath does not hold the Wi-Fi, the page's loads and requests are refused
  instead of sent. If Android refuses the Wi-Fi when you return (a VPN came up,
  or the Wi-Fi is gone), the page stays blank and Gatepath says why. If
  Gatepath's own network check is briefly using another network while the page
  is open, the page is blanked (what you typed is lost) and Gatepath tries
  again a second later (for up to 30 seconds, then it stops and says why)
  instead of giving up; before, the page stayed but its requests failed for the
  few seconds the check ran. If Android refuses to put Gatepath back on the
  Wi-Fi while the page is open, Gatepath no longer lets go of the network it
  was on: the page is blanked at once and Gatepath says why. A screen that is
  not showing never takes the Wi-Fi or loads the page; that waits until it is
  shown again. Service workers' fetches now get the same check as the page's
  own requests. The same blank-first order now applies when the sign-in page
  closes or moves to a new network; if the old page has not gone blank within
  two seconds of the move, Gatepath stops and says why. Not fully covered:
  Android's web view opens connections after Gatepath's per-request check, so
  a connection the page's engine opens on its own, a redirect hop or a
  WebSocket that is already open is not checked one by one, and Gatepath's
  network check can still move the whole app to another network for the few
  seconds it runs. (issue #189)
- **Android:** the system sign-in screen no longer treats your mobile data, a
  VPN or an already signed-in Wi-Fi as the captive Wi-Fi: the network Android
  names, or the fallback when it names none, is used only if it is a Wi-Fi
  (not a VPN) that Android flags as captive; otherwise the screen closes.
- **Android:** folding, unfolding or rotating the phone on the system sign-in
  screen no longer rebuilds it. A rebuild ran the whole check again, so it
  could swap the sign-in page for the "could not work out what this network
  is doing" card (typically right after signing in) or reload the portal
  from its first page, losing what had been typed. The launcher sign-in screen
  also keeps the current session across rotation and folding. (#197)
- **Android:** a redacted diagnostics bundle now masks an IPv4 address
  glued to a letter or underscore (`SIP_172.20.9.99`), and an address or
  token right after a non-ASCII letter, which Android's regex engine read as
  part of the same word. A dotted run longer than an address, or a
  token with more than three dotted parts, is now masked whole instead of
  leaving its last part behind.
- **Desktop:** the off-domain navigation, tracker-request and TLS-certificate
  bypass counts that the sign-in WebView observes are now handed back to the
  app through one per-user file (`gatepath/portal-observations.json` under
  `XDG_RUNTIME_DIR`) instead of one named by a process ID. The helper reports
  the ID of its `systemd-run` controller, not the WebView runner's own, so the
  two sides never agreed on a file name. A file left by an earlier crashed
  session is discarded before launch and the file is read once.

### Security

- **Desktop (host helper):** `TeardownCaptive` now enforces session ownership,
  the same rule `LaunchPortal` already applied. Before, any D-Bus client that
  passed the PolicyKit check could tear down another client's active captive
  network namespace. A non-owner is refused with the existing D-Bus error and
  the session is kept; the audit log records `sender_mismatch`. (#200)
- **Desktop (host helper):** a PolicyKit denial on `TeardownCaptive` is now
  reported to the caller as `Unauthorised`, and recorded in the audit log as
  `unauthorised`, instead of being collapsed into `KernelError` /
  `kernel_error`, matching `SetupCaptive`. Backend authorisation errors still
  report `KernelError`.
- **Desktop:** the portal redirect `Location` returned to the connectivity
  probe is validated before it is loaded in the sign-in WebView: only an
  absolute or resolvable `http`/`https` URL with a host is accepted, and
  anything else is reported as an error ("Unsafe or invalid portal redirect
  Location"). The header is attacker-controlled on a hostile network.
- **Android:** a 3xx `Location` header seen by the connectivity probe is
  validated the same way as the 200-response redirect hints (`http`/`https`
  with a host only; relative targets resolved against the probe URL) before
  the portal WebView loads it; otherwise the probe reports an error. (#202)
- **Android:** the scan for `<meta http-equiv="refresh">` redirect hints in a
  gateway's response body now runs in linear time. The previous regular
  expression could rescan the whole body from every `<meta ` when no closing
  `>` followed, which was quadratic on a hostile body. (#203)
- **Desktop (host helper):** the `url` crate is updated to 2.5.9 for
  RUSTSEC-2026-0592 (`Cargo.lock`). (#225)
- **Build and supply chain:** Gradle dependency checksums (sha256) are now
  verified and the Gradle wrapper checksum is pinned and validated in the
  release build (#204, #205, #222); the desktop sysext build uses
  `cargo --locked` so the committed `Cargo.lock` is honoured; GitHub Actions
  and the Flatpak and Fedora RPM build container images are pinned to commit
  SHAs or digests; the kotlinc and test-jar downloads in CI are
  hash-verified (sha256 where the source publishes one, otherwise sha1).

## [1.1.0] - 2026-10-01

### Known limitations

- **Android:** opening Gatepath from the launcher (not from Android's
  "Sign in to Wi-Fi" notification) at a venue whose walled garden lets
  Google's connectivity check through still shows "Gatepath could not work
  out what this network is doing". Sign in from Android's notification
  instead; that path is fixed (see Fixed).
- **Android:** with Tailscale covering Gatepath, the sign-in screen can show
  the generic "could not work out" card (with an "Open VPN app" button)
  rather than the Tailscale-specific one when the Tailscale check times out.
- **Android:** verified on a real hotel captive portal (Pixel 10 Pro Fold,
  GrapheneOS) through the system sign-in screen. Not yet verified on a
  device: Gatepath excluded from Tailscale's split tunnelling, and TorGuard.

### Changed

- **Android:** captive incidents are classified into a confinement state
  (Confined / Tunnelled / Blocked / DnsStrict / Unknown). In-app sign-in is
  offered only when the Wi-Fi binding is verified; otherwise the app says
  exactly why and what to do. The `CaptivePending` troubleshooting list and
  the incorrect "restricted network" explanation are gone.
- **Android:** the system-handoff screen's `Unknown` carve-out now offers
  "Try signing in anyway" under a VPN only when the network's probe
  validated *and* the process-wide Wi-Fi bind was actually held — a
  validated probe alone doesn't prove the bind succeeded, and under a
  secure VPN the two can disagree.
- **Audit log schema v2:** `blocked_*` counters renamed to `observed_*`; new
  required `confinement` field on both platforms. Readers accept v1 lines.

### Added

- **Android:** incident evidence in the diagnostics bundle (probe path,
  resolver comparison, certificate summary, confinement).
- **Android:** Share Diagnostics includes a bounded, app-private capture of the
  portal page's console messages, with redaction enabled by default. (#160)
- **Android:** WebView console capture is now tagged with the incident id it
  was recorded during; the diagnostics bundle says so when the capture's
  incident differs from the one the evidence above it describes, or when the
  capture is untagged, instead of letting a reader assume they match.
- **e2e-android:** `covering` and `excluding` VPN modes with a separate
  test-VPN app, so the harness exercises a VPN Gatepath does not own.

### Fixed

- **Android:** the sign-in WebView reloads when the portal URL changes. Both
  portal activities resize when the on-screen keyboard opens. (#158, #159)
- **Android:** on venues whose walled garden lets Google's
  connectivity-check address through before sign-in (a Westin hotel portal,
  2026-10-01), the system sign-in screen said "Gatepath could not work out
  what this network is doing" instead of opening the portal: Gatepath's
  probe got 204 while Android had correctly detected the portal. The screen
  now trusts Android's verdict and opens Android's sign-in URL when the
  network is still flagged captive and Gatepath's Wi-Fi bind is held —
  never shipped; found on a real hotel portal.
- **Android:** leaving the system sign-in screen any way other than the
  Dismiss button (back gesture, swiping the task away, or a fold/rotation
  rebuild) answered Android with `ignoreNetwork()` — "the user rejects this
  network". Android then dropped the Wi-Fi, temporarily disabled auto-join for
  it and stopped offering sign-in, even right after a successful login; the
  phone stayed on mobile data (or offline). Every exit that closes the screen
  now asks Android to re-check the network instead (signed in: it validates;
  not yet: the sign-in notification comes back), and a rebuild answers
  nothing. Shipped in 1.0.0 and 1.0.1; reproduced and verified on a hotel
  captive portal (Pixel 10 Pro Fold, GrapheneOS).
- **Android:** a WebView console capture file whose every line was corrupt
  rendered in the diagnostics bundle exactly like no capture at all; the
  unreadable-line count is now reported regardless, and such a file reads
  "(no readable console messages)" — never shipped; found in review.
- **Android:** the audit log could record `unconfined` for a confined
  session — never shipped; found in review while adding the confinement
  field, not observed in the wild.
- **Android:** confinement classification matched `EPERM`/`EACCES` by
  substring in the probe's rendered error message rather than the errno, so
  a reworded platform message could turn a tunnelled or blocked bind into
  `Unknown`, the one state that offered "Try signing in anyway"; the reason
  is now typed from the errno, and the system-handoff screen offers the VPN
  app instead of the sign-in page when a VPN is up and the process-wide bind
  is not actually held — never shipped; found in review.
- **Android:** a rejected session re-entry from an already-detected state
  was read as accepted, latching the wrong network — never shipped; found in
  review.
- **Android:** the redacted diagnostics bundle rendered the gateway
  certificate's fingerprint and validity window, and scrubbed no
  resolver-answered hostname from incidents that never opened a session —
  never shipped; found in review.
- **e2e-android:** the host-side assertions now fail on absent evidence per
  mode (audit log, gateway log, VPN sink) instead of treating a missing
  artifact as an implicit pass.
- **Android:** `bindProcessToNetwork` had four independent unbind sites (the
  monitor's probe, the WebView's dispose, the system-handoff activity's
  `onDestroy`, the background watchdog) racing on one process-global slot, so
  one caller releasing could unbind a network another caller still needed; a
  single `ProcessBinding` owner/borrower now serializes every bind and unbind
  — never shipped; found in review.
- **Android:** the incident's confinement, evidence, and diagnosis were five
  unkeyed `MainViewModel` fields, so a stale diagnostic-engine run for a
  previous incident could overwrite the one on screen; `IncidentTracker` now
  owns this state behind id-versioned writes, and an adopted default-route
  probe capture relabels its `probePath` instead of misdescribing itself as
  bound Wi-Fi (the tri-state `defaultRouteBypassesCaptive` closes a related
  gap) — never shipped; found in review.
- **Android:** `portal_host` on the incident-evidence record closes a
  redaction gap for session-less incidents (Tunnelled, Blocked, DnsStrict,
  Unknown) — those never open a session and so never write an audit entry,
  which previously left the redaction pass's known-identifier set without
  the portal host to scrub — never shipped; found in review.
- **Android:** a WebView whose `ProcessBinding` lease was refused loaded the
  portal page anyway, over whichever route was currently bound (potentially
  a VPN's default route) instead of the captive Wi-Fi network — the leak
  this app exists to prevent. This is reachable from the system-handoff
  screen's `BOUND_VALIDATED` carve-out, where a validated probe does not by
  itself prove the process-wide bind succeeded. The WebView now fails
  closed: a refused lease skips every load and shows an error card instead
  — never shipped; found in review.

## [1.0.1] - 2026-08-06

### Fixed

- Android release builds are now signed with our release keystore.
  `v1.0.0`'s AAB/APK were published unsigned (no keystore was configured yet);
  no functional changes from `1.0.0` otherwise.

## [1.0.0] - 2026-08-05

### Added

- **Captive-portal routing.** Android requests a process bind to the captive
  Wi-Fi for sign-in without root. Version 1.1.0 added per-incident bind
  verification. On Linux, the privileged, PolicyKit-gated Rust D-Bus helper
  (`gatepath-netns-helper`) moves the Wi-Fi interface into a dedicated network
  namespace and runs the sign-in WebView there. The helper automatically tears
  down the namespace when the app disconnects or the portal process exits. (#23, #28)
- **Android:** Gatepath can handle Android's “Sign in to Wi-Fi” notification.
  It detects portals that return an HTTP 200 sign-in page and recognises
  redirect hints in the page, including scripted location changes. (#5, #145)
- **On-device audit log** of portal sessions (never page contents or credentials),
  with a single cross-platform schema (`docs/audit_log_schema.json`) enforced on
  both platforms; redaction of SSID / gateway IP / portal domain.
- **Diagnostics battery** on both platforms — a shared ~12-cause set (DNS hijack,
  HTTPS-only portal, redirect loop, clock skew, HTTP proxy, VPN full-tunnel, and
  strict private DNS / DNS-over-TLS) with recommended fixes. Android shows results
  automatically; the desktop app has a "Run diagnostics" panel.
- **Desktop live portal detection** — event-driven NetworkManager `StateChanged`
  signal monitoring drives detection → confined portal launch (polling fallback).
- **Android "Share Diagnostics"** — a redaction-by-default support bundle
  (`ACTION_SEND`) via a non-exported `FileProvider`. The bundle reports the
  captive probe's HTTP status, normalized content type and redirect signal.
  A malformed audit record no longer prevents the rest from being read. (#146, #153)
- **Packaging for the desktop helper:** a `systemd-sysext` image for
  immutable/atomic distros, **and an RPM `.spec`** (`packaging/gatepath-netns-helper.spec`)
  for traditional Fedora/RHEL — same canonical `/usr` layout, built and layout-checked
  in CI (Fedora container). (#107)
- **Supply-chain provenance:** every release artifact — the Android AAB/APK, the
  SBOM, and the desktop sysext `.raw` + Flatpak bundle — is signed with **keyless
  cosign** (Sigstore OIDC → Fulcio → Rekor, no long-lived keys); verify recipe in
  `docs/RELEASING.md §4`. (#97, #101)
- **Trust-boundary test coverage:** property tests (`proptest`) *and* coverage-guided
  **`cargo-fuzz`** targets for the five privileged-boundary validators, plus a
  **scheduled nightly fuzz soak** with a persisted corpus. (#103, #108)
- **Cross-language drift guards** (machine-checked, not commented): audit-log
  schema parity, the D-Bus method/signal contract (`docs/netns_helper_dbus_contract.json`),
  D-Bus refusal-reason names + error prefix, and diagnosis cause parity. (#96, #99)
- **`CHANGELOG.md`** (this file).

### Changed

- The tag-triggered release workflow now builds, signs, and attaches the **desktop**
  artifacts alongside the Android ones, with `id-token`/`contents` permissions
  scoped per-job (least privilege) and a build-only, token-free Flatpak container. (#101)
- Documentation refreshed to the two-app + Rust-helper reality: `CONTRIBUTING.md`
  rewritten, `docs/CODEMAPS/` re-synced, and `docs/ROADMAP.md` / `docs/BLOCKERS.md`
  kept current. (#104, #105, #106)

### Fixed

- `release.yml` flatpak-release job could not `gh release upload` (no repo
  context in an artifact-only job); pass `GH_REPO`. Caught by a live test-tag run. (#102)
- `nightly-fuzz` pinned to a known-good nightly after the always-latest nightly
  `rustc` hit an internal compiler error under cargo-fuzz's sanitizer flags. (#109)
- **Android:** captive portals served over HTTPS with a self-signed, expired, or
  IP-CN certificate rendered as a blank white screen. The WebView had no
  `onReceivedSslError` override, so the Android default (`handler.cancel()`)
  aborted the load with no error callback and nothing logged. (#111)
- **Android:** a failed portal load no longer renders as a blank white screen.
  Main-frame load failures and refused certificates now show what went wrong
  and offer a retry, instead of only writing a `Log.w` line the user can't see.
  This covers the whole class — DNS failure, unreachable gateway, redirect
  loop, TLS handshake failure, sandboxed-WebView `EPERM` — not just the
  certificate case fixed in #111. (#113)

- **Desktop:** off-domain navigations were refused outright, which cancels the
  cross-host sign-in POST that Meraki, Cisco ISE and UniFi portals rely on —
  the user presses Continue and nothing happens. They are now observed and
  counted but allowed to load, matching Android and the behaviour the shared
  docs already described. Host matching is also subdomain-aware and no longer
  compares ports, so a sub-host of the portal is no longer treated as
  off-domain. (#115)
- **Desktop:** a failed captive-portal load fell through to WebKit's generic
  browser error page, with no captive-portal context, no retry, and no route
  into the diagnostics battery. The portal window now explains the failure in
  Gatepath's own terms and offers a retry where one makes sense. Loads that
  WebKit itself cancels are correctly not reported as failures. (#114)

- **Desktop:** captive portals served over HTTPS with a self-signed, expired or
  IP-CN certificate could not be signed into at all — WebKitGTK's default policy
  fails the load and nothing handled `load-failed-with-tls-errors`. The portal
  host's certificate errors are now proceeded past, scoped to that host and its
  subdomains; every other host keeps normal enforcement and a refusal is shown
  as a warning rather than a blank page. (#114)

- **Desktop:** the audit log's counters were always `0`. The portal WebView runs
  in a subprocess and its observation counts died with it —
  `blocked_navigation_attempts` and `blocked_resource_requests` were never
  populated despite the schema documenting them as real counts, and neither was
  the new `tls_cert_errors_bypassed`. This release added a PID-keyed file
  under `XDG_RUNTIME_DIR` for returning the counts. The helper and WebView
  used different PIDs, so helper-launched sessions still recorded zeros
  until the fix in 1.2.0. (#123, #209)

- **Desktop:** the app never rendered a captive portal unless the privileged
  netns helper was reachable. `window.open_portal` armed the 10-minute session
  timer and left the monitoring page up, because the "in-process WebView"
  fallback its comments described was never implemented —
  `portal_webview_runner` was the only caller of `make_webview` in the tree.
  Without a reachable helper, the window now renders the portal in-process
  with reduced isolation and reports a failure if WebKit cannot start. (#125)
- **Desktop:** the Flatpak can contact the host helper over D-Bus for a
  confined sign-in. The confined WebView uses the namespace's DNS configuration
  so sign-in pages and form submissions can reach portal hostnames. (#137, #143)

### Security

- Confinement (netns on desktop, Wi-Fi process binding on Android) is the product's core
  security property; the threat model is documented in `docs/SECURITY_MODEL.md`.
- The Rust helper is `unsafe`-free (`unsafe_code = "deny"`) and PolicyKit-authorizes
  every privileged D-Bus call; its input validators are proptest- and fuzz-covered.
- Release artifacts carry cosign provenance independent of the (optional) Android
  keystore app signature.
- **Android:** the captive-portal TLS-error bypass is scoped to the portal host
  and its subdomains (`SslErrorPolicy`); certificate errors on any other host are
  cancelled, so a hostile gateway cannot redirect the session to an arbitrary
  host and MITM it with an untrusted certificate. Fails closed when either host
  cannot be parsed. (#111)
- Bypassed certificate errors are recorded in the audit log as
  `tls_cert_errors_bypassed`, so a session that rendered a page with an invalid
  certificate leaves evidence. Added as an `optional_fields` entry in the shared
  schema — no `schema_version` bump, and pre-existing log lines stay valid.

### Known limitations

- The desktop namespace helper supports open SSIDs only. Secured captive networks
  (WPA2-PSK / EAP) are outside its scope.
- Desktop DoH-forwarder detection is intentionally not implemented (no D-Bus/portal
  signal exists). See `docs/BLOCKERS.md`.

[Unreleased]: https://github.com/bearyjd/gatepath/compare/v1.2.3...main
[1.2.3]: https://github.com/bearyjd/gatepath/compare/v1.2.2...v1.2.3
[1.2.2]: https://github.com/bearyjd/gatepath/compare/v1.2.1...v1.2.2
[1.2.1]: https://github.com/bearyjd/gatepath/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/bearyjd/gatepath/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/bearyjd/gatepath/releases/tag/v1.1.0
[1.0.1]: https://github.com/bearyjd/gatepath/releases/tag/v1.0.1
[1.0.0]: https://github.com/bearyjd/gatepath/releases/tag/v1.0.0
