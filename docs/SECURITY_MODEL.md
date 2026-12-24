# Gatepath Security Model

Gatepath is a **captive portal handler**. Its job is to give you a controlled, isolated
window for completing a hotel/airport/cafe portal sign-in *without* exposing the rest of
your device's traffic, your VPN tunnel, or your encrypted DNS to the portal operator.

This document is normative. If the code disagrees with this document, the code is wrong.

## What Gatepath protects during a portal session

Gatepath's posture is **isolation by lifecycle**, not **isolation by capability**.
Real captive portals from Meraki, Aruba, Cisco ISE, UniFi, Sky Admin and others
actively rely on cross-host form POSTs, `sessionStorage` / `localStorage` nonces,
and embedded analytics scripts during sign-in — disabling those things makes
the Continue button silently do nothing. Gatepath lets the captive page function
as the operator built it, and instead ensures **nothing it touches survives the
session**.

- The WebView runs with cookies, `sessionStorage`, and `localStorage` **enabled
  during the session** and **wiped on session close**
  (`DisposableEffect.onDispose`):
  `CookieManager.removeAllCookies` + `CookieManager.flush` +
  `WebStorage.deleteAllData` + `clearCache(true)` + `clearFormData` +
  `clearHistory`. On Android the closing page's requests are refused until its blank
  replacement has loaded (2 s at most); the WebView is then destroyed, and 1 s later the
  shared stores are wiped again unless another sign-in page is open. If the page takes
  longer than that to go, a last request could follow the phone's default route.
  The same wipe runs before each session's first load, because a process
  killed with the page open never reaches the first one; until then, what it left
  stays in the app's private storage. That load waits for the cookies to be gone, for
  2 s at most; it does not wait for DOM storage, whose deletion Android does not report.
- On Android a page cannot stop itself being closed: "leave this page?" is answered yes
  without asking.
- Off-domain navigations and tracker subresource requests are **observed and
  counted** (audit log) but **allowed to load**. Captive vendors POST sign-in
  forms to backend hosts (e.g. `n143.network-auth.com`) different from the splash
  page, and embed GA/GTM scripts whose `ReferenceError` on `gtag(...)` breaks
  the Continue button. Hard-refusing these caused real-world sign-in failures.
- Cleartext HTTP is permitted **for the captive flow** — portal sign-in pages
  live on local-gateway IPs (RFC1918 / link-local) or on vendor cloud domains
  the captive intercept redirects to; both are unreachable over HTTPS in
  practice. Application code that touches sensitive endpoints stays HTTPS at
  the call site; it does not fall back to cleartext silently.
- TLS certificate errors are **proceeded past on the portal host (and its
  subdomains) only** — `WebViewClient.onReceivedSslError` calls
  `handler.proceed()` there and `handler.cancel()` for every other host, gated
  by `SslErrorPolicy.shouldProceed` (unit-tested; fails closed when either host
  can't be parsed). Gateway login pages routinely present self-signed certs,
  expired certs, or certs whose CN is the gateway's RFC1918 IP — none of which
  chain to a trusted root — and the unoverridden WebView default
  (`handler.cancel()`) aborts the load with no visible error, silently
  white-screening the portal instead of showing it.

  The scope matters: because off-domain navigation is deliberately allowed
  (bullet above), an unconditional `proceed()` would disable certificate
  validation for **any** host the gateway redirects to, on precisely the
  network where an on-path attacker is assumed. Restricting the bypass to the
  portal host keeps the trust grant on the party the captive session already
  has to trust — the gateway's own login page — and nothing else. Certificate
  validation elsewhere in the app is unaffected.

  Each bypass is counted into the audit log as `tls_cert_errors_bypassed`, so a
  session that rendered a page with an invalid certificate leaves a record
  rather than only a logcat line. Refusals (cert errors on non-portal hosts)
  are logged but not counted — the field records trust granted, not trust
  withheld.
- Session is time-bounded: auto-closes after 10 minutes. For sign-ins started inside
  the Android app, time the phone spends asleep does not count.
- Every session is written to an append-only audit log
  (see [AUDIT_LOG_SCHEMA.md](AUDIT_LOG_SCHEMA.md)).
- On Android both also hold for sign-ins opened from the system's "Sign in to
  network" notification (`HandoffSession`). The limit starts when the page is first
  ready to be shown and counts time the phone sleeps, though a sleeping phone closes the
  page only when it wakes. A language or font change does not restart it. At the
  limit the screen closes and Android is asked to re-check the network. A session
  is logged as `confined` only if every page it showed was; "try signing in anyway"
  makes it `unconfined`. If the process is killed before the entry is written, that
  session has none. If Android destroys the screen in the background, the session is
  logged as `user_dismissed`; restoring it starts a new session with a new limit. Losing the Wi-Fi does
  not end these sessions; the page stops loading and the limit still applies.
- Another app on the phone can start this sign-in screen while the Wi-Fi is
  captive, and chooses the address it opens. An entry therefore shows which host
  was opened, not that Android asked for it, and such an app can add entries.
- **Known gaps:** on desktop, closing an isolated session can wait for an
  administrator prompt, and some sessions are missed by the audit log or logged
  with zero counts. On Android, no session has an entry if the process is killed while the page is open, which swiping the app away can cause. In version 1.2.2 and earlier, a sign-in started inside the app also had none if
  the app was closed with the page open. In version 1.2.2 and earlier, sign-ins opened from
  the notification have no time limit and no entry. See [BLOCKERS.md](BLOCKERS.md).

### Certificate errors during the captive session (both platforms)

TLS certificate errors are **proceeded past on the portal host (and its
subdomains) only**; every other host keeps normal enforcement. Gateway login
pages routinely present self-signed certificates, expired certificates, or
certificates whose CN is the gateway's RFC1918 IP, and refusing those makes the
portal unusable — but the WebView is not confined to the portal host, since
off-domain navigation is deliberately allowed for captive-vendor compatibility.
An unconditional bypass would therefore disable certificate validation for
anywhere the gateway chooses to send the session, on precisely the network
where an on-path attacker is assumed.

- **Android** — `WebViewClient.onReceivedSslError` gated by `SslErrorPolicy`.
- **Desktop** — `load-failed-with-tls-errors` gated by `ssl_error_policy`; the
  grant is made with `allow_tls_certificate_for_host`, so it is scoped to that
  host and lasts only for the ephemeral session.

Both fail closed: if either host cannot be parsed, the certificate is enforced,
never bypassed. When the page itself is refused, the user sees a
warning rather than a blank page. On Android, refused embedded content (an image, a script,
a form in a frame) is only logged, and so is a refused redirect that no WebView callback
reported while another page was showing.

**Audit recording.** Both platforms record each bypass in
`tls_cert_errors_bypassed`. Android counts it in-process. On desktop the portal
WebView runs in a subprocess spawned by the netns helper, so its counters travel
back through a fixed-path file under `XDG_RUNTIME_DIR` (`portal_observations`),
which the app folds into the session immediately before writing the audit entry.
That directory is `0700` and user-owned, and the helper derives it from the
authenticated caller UID rather than accepting it from the client; if it is
absent, Gatepath declines to write the file rather than falling back to a
world-writable location where the counts could be forged. A missing or
unreadable file leaves the counters at 0 — losing a count must not cost the
session record. The same channel carries `observed_navigation_attempts` and
`observed_resource_requests` (schema v2; `blocked_*` in v1), which were
previously always 0 on desktop.

### Off-device diagnostics: WebView console capture

The portal WebView's `console.log`/`warn`/`error` output is captured into a
bounded, session-scoped, app-private file (`files/webview-console.jsonl`,
last 200 messages, ~500 characters each) and included in the "Share
Diagnostics" bundle. This exists so a UI-level portal bug (not a network
failure `DiagnosisResult` would catch) leaves a trail that can be debugged
off-device — the file never leaves the device on its own; it is only read
when the user explicitly shares a diagnostics bundle.

Redaction (default on, same toggle as the rest of the bundle) applies three
passes to console text: the same known-identifier substitution (SSID,
gateway IP, portal domain) and IPv4 masking already applied to the diagnosis
text, a generic heuristic that masks long alphanumeric/base64/hex runs (≥20 characters) and
JWT-shaped strings, and last the sign-in log's own pass (`LogRedaction.redact`), which masks
MAC addresses in the usual formats and cuts any URL to its scheme and host. A web address
written without `http://` keeps its path. The patterns use explicit classes
(ASCII token characters, `\p{Nd}` digits) rather than `\b`/`\d`, so
Android's regex engine (ICU, where those are Unicode-aware) masks the same
text the JVM tests check, including an address or token right after a
non-ASCII letter. **This is best-effort, not a
guarantee** — an unusual secret shape could still slip through, and the
heuristic can occasionally over-redact an ordinary long identifier. Unlike
logcat (which still drops message bodies in release builds — a broader
exposure surface, readable by any app holding `READ_LOGS`), the console
capture file is app-private and only reaches anyone else if the user
explicitly shares it.

A capture recorded during a classified incident is tagged with that
incident's id; a capture from a session with no incident (the system-handoff
activity, the debug force-active path) or from a file written before tagging
existed is labelled "incident unknown". The shared bundle never pairs one
incident's evidence with a console capture from another session by
assumption: when the two ids differ it says so, and when the capture is
untagged while an incident is current it says the pairing cannot be decided.

The known-identifier set that backs this substitution is harvested from two
places, not the audit log alone: the audit entries for the network, and the
current incident's `IncidentEvidence` (its Wi-Fi and DoH resolver answers).
The second source is defence in depth rather than a live leak fix. A
Tunnelled, Blocked, DnsStrict, or Unknown incident never opens a session and
so never writes an audit entry, which leaves the audit half of the set empty
for exactly those incidents. The resolver fields hold IP literals today, and
the unconditional IP-literal pass already masks those; harvesting them means
any non-literal value they ever carry (and its echo in the same incident's
bind/fallback error text) is scrubbed by substitution as well, instead of
depending on that pass. A session-less incident's portal host also reaches
this set via `IncidentEvidence.portalHost` (from `DnsStrict`, or a `Confined`
state's portal URL), scrubbed under `--redact` like the rest of it.

A redirect loop in the diagnosis is written as origins only, never full URLs, and with
redaction on as `host1`, `host2` and so on. In version 1.2.2 and earlier a redacted bundle
could contain those full URLs, including a MAC address or session token.

The incident-evidence section of the bundle carries one more identifier class
the passes above don't cover by substitution: a captured TLS certificate's
SHA-256 fingerprint (`cert_sha256`) and its validity window
(`cert_not_before_epoch_ms`/`cert_not_after_epoch_ms`) identify the venue
about as precisely as its SSID, so `--redact` replaces all three outright
rather than relying on text matching to catch them. The certificate's primary
error code (`cert_primary_error`) and whether it is self-signed
(`cert_self_signed`) are low-cardinality and diagnostically essential, so both
are kept in both modes.

If the app process dies mid-session before the buffer flushes (dispose never
runs), that session's capture is lost silently — no partial flush. Accepted
for v1: this is best-effort off-device diagnostics, not a guarantee.

A flush with nothing captured (the page logged no console output) does not
overwrite the file, so it holds the most recent *non-empty* capture rather
than strictly the last session — a quiet page can't erase a previous page's
trail. Each entry carries its own `sourceHost`, so provenance stays visible
even when the capture predates the session that's currently active.

### Off-device diagnostics: the sign-in log (Android)

The system sign-in screen (`CaptivePortalActivity`) keeps a per-sign-in
timeline (`SignInTimeline`) that the user can export from its **Log** button
or a status card's **Export log** button, through the share sheet. Nothing
is written to disk or sent until the user exports.

- **Recorded:** the screen opening or rebuilding, Android's portal URL
  (origin only), whether the Wi-Fi bind was granted, the probe endpoint and
  outcome (HTTP status, or the error reason and message), Android's captive
  flag, VPN interface names, whether Private DNS is strict, the
  classification, what was shown, card taps, page loads and failures,
  refused certificates, off-domain hops, when the sign-in watcher detected a
  completed sign-in or gave up (probe counts only, no URLs or headers), and what
  Gatepath told Android when the screen closed.
- **Stripped:** every known URL is reduced structurally to scheme + host
  (+ port) (`LogRedaction.origin`). Relative or unparseable URLs become a
  placeholder. Every line also passes a backstop (`LogRedaction.redact`). It
  turns Unicode whitespace (line breaks, tabs, every space) into plain
  spaces and every other control character into U+FFFD, so one recorded
  line cannot forge another and a control cannot end a query early. It
  decodes percent-escapes of
  delimiters, nested ones included (`%253A`), but never of letters, digits,
  `-._~`, quotes, parentheses or angle brackets, so a decoded character
  cannot split a URL or join an identifier. It then drops query and fragment
  runs (a URL nested in one goes with it), masks MAC addresses (colon,
  hyphen, dotted, and bare 12-hex after a mac-like key) anywhere in the line,
  reduces the URLs left through `LogRedaction.origin` (a URL whose scheme was
  a MAC prints as `[mac]://` and its host), and masks IPv4/IPv6 addresses
  outside URL hosts. Every pattern runs in linear time, because a gateway
  controls the probe's error text and it is recorded on the main thread.
  Each line is capped at 2,048 characters, cut only after redaction.
- **Kept:** hostnames, including an IP that *is* a URL's host. A
  per-venue or per-session gateway hostname can itself identify where the
  device was. This is looser than the diagnostics bundle, which omits portal
  URLs entirely and can redact the portal domain; it is the maintainer's
  choice for field reports, and the export's header states it. There is no
  redaction toggle.

Like the console capture, this is best-effort: the redaction is pattern-
and parser-based, and the timeline lives in memory only (one per network,
continued while active within 30 minutes, lost if the process dies).

Known gaps in the backstop, which in this log only the probe's error text reaches
unreduced (every URL at a call site goes through `origin` first): a MAC written with
spaces; a MAC or IP whose own characters are percent-encoded, or that directly follows
an escape left encoded (`%20`); a bare 12-hex MAC after other key names (`client_mac=`);
lookalike separators (fullwidth colons, `%u003A`); an IPv4 address directly after
another digit, in any script (`1172.20.9.99`); a bare 12-hex MAC used as a URL's scheme
(`a1b2c3d4e5f6://`), printed like any other scheme; a path outside a recognised URL (a
relative one, or one after something that is not a scheme, such as an IP address) or in
a URL with no host (`file:///…`), kept as it is; and a query value holding a space of
any kind, which ends the run that is dropped.

A redacted diagnostics bundle sends its console, diagnosis and evidence text through the
same backstop, after passes of its own. `cutUrls` decodes escapes and drops the rest of
each URL up to a space or a double quote, and `MAC_LOOSE` also masks a MAC in groups of
four or six, with underscores, without separators, or after an escape. The other gaps
above apply to the bundle too.

## What Gatepath itself sends

Everything above describes traffic Gatepath *prevents*. This section is the converse:
requests Gatepath originates on your behalf. Neither kind is the portal page.

**1. The connectivity probe.** One HTTP GET to a connectivity-check endpoint
(`connectivitycheck.gstatic.com` on Android, `connectivity-check.ubuntu.com` on desktop)
to decide whether a network is captive. Debug builds may retarget it so the e2e harness
can aim at a mock (`AppModule.resolveProbeUrl`); release builds never do.

On Android a second GET to the same address goes out on the default route when the one over
the Wi-Fi neither found a portal nor validated, to record whether another path has
internet. If a portal was found, its host name is also looked up over the Wi-Fi. While a network keeps looking captive with no portal found, the check repeats when Android reports the network again: at once if something relevant changed (Android's own captive verdict, your default network, Private DNS), otherwise after a wait that doubles from 5 s to 1 minute
(`ReprobePolicy`). Version 1.2.2 and earlier had no such limit.

On Android's system sign-in screen (`CaptivePortalActivity`) the probe is also repeated
while the screen is STARTED and its sign-in watcher is armed, which happens only when the
login page is shown for a network that was classified Confined because the initial probe
was a portal redirect (not on the Unknown "try signing in anyway" page). The watcher sends
repeated GETs to the same probe URL over the Wi-Fi network, every 2 s and every 5 s after
the first minute, for at most 10 minutes of watching in total (the budget survives the
screen stopping and returning; it is never restarted). The requests carry no extra headers
or cookies, and the watcher itself holds no Wi-Fi pin. After at least one portal answer, two
204 answers in a row make the screen call `CaptivePortal.reportCaptivePortalDismissed()`,
which only asks Android to re-check the network, exactly like Dismiss, back or swipe-away.
Gatepath never sends `ignoreNetwork` or use-as-is. A venue that answers 204 before login
never triggers it.

**The Tailscale check.** When a VPN interface looks like Tailscale, Android also sends one GET
to Tailscale's local status address, `100.100.100.100`. Another VPN that uses the same address
range can trigger it. See
[Tailscale full-tunnel detection](#tailscale-full-tunnel-exit-node-detection).

**2. The diagnostic battery.** Both platforms ship a battery now; each declares its probe
membership in one place (Android `DiagnosticModule`, desktop `diag_context.default_engine()`).
Some probes only read cached or context state; the rest issue network requests.

*Android* (ten probes; four read cached state and send nothing). Runs when
the app flags a network as captive but cannot open its sign-in page, when a page opened
inside the app fails to load, or when you press "Run diagnostics"; never on a healthy
network. Version 1.2.2 and earlier also ran it each time a sign-in page opened normally. The other six
issue, at most:

- one GET re-running the connectivity check over the captive Wi-Fi, only when a VPN is up,
  to tell whether the VPN is in Gatepath's way (`VpnProbe`)
- one GET re-running the connectivity check on the default route, shared by the probes that
  need to know whether that route bypasses the captive network, only when the monitor has
  not already measured it
- one GET re-running the connectivity check (`HttpProbe`)
- up to 5 GETs following the portal's own redirect chain (`RedirectLoopProbe`)
- one GET re-running the connectivity check, and — only if that one validates — a second
  GET to the HTTPS variant of the probe URL (`HttpsOnlyProbe`)
- one GET whose `Date` response header is compared against the device clock
  (`ClockSkewProbe`)
- one system-resolver lookup of the connectivity-check host, plus **one DNS-over-HTTPS
  query to `1.1.1.1`** naming that same host (`DnsHijackProbe`); the two answers are
  compared to detect a gateway hijacking DNS beyond the probe endpoints

*Desktop* (eight probes; four read cached/context state and send nothing — `VpnProbe`,
`NoDnsProbe`, `HttpProxyProbe`, `HttpProbe`). The desktop mirror ships as of this release
and is reachable by a real user: a **"Run diagnostics" button** in the monitoring window
runs the battery manually, so on desktop it can be triggered at any time, not only while a
portal is suspected. Assembling the battery's context runs the connectivity probe (§1) once
up front — that request's result is what the cached `HttpProbe`/`HttpsOnlyProbe` replay
without re-fetching. Beyond that connectivity GET, the four network probes issue, at most:

- one GET of the connectivity-check URL (`connectivity-check.ubuntu.com`) whose `Date`
  response header is compared against the device clock (`ClockSkewProbe`)
- up to 5 no-follow GETs walking that URL's own redirect chain, one hop at a time
  (`RedirectLoopProbe`)
- one GET to the HTTPS variant of the connectivity-check URL — issued only if the cached
  HTTP connectivity result already validated (`HttpsOnlyProbe`)
- one system-resolver lookup of the connectivity-check host, plus **one DNS-over-HTTPS
  query to `1.1.1.1`** naming that same host (`DnsHijackProbe`); the two answers are
  compared to detect a gateway hijacking DNS beyond the probe endpoints

> **The DoH query is the one disclosure to a party that captive-portal detection does not
> already require.** Cloudflare learns your current IP and that you resolved the
> connectivity-check hostname: in practice, that a device at that address is behind a
> captive portal right now. No device, user, SSID, or portal identifier is attached.
> On Android that holds only after version 1.2.2: until then every request Gatepath made
> itself carried Android's default `User-Agent`, which names the phone model and OS build.
> They now send the fixed one AOSP's own captive check uses (`GENERIC_USER_AGENT`).
>
> It is not Gatepath's only third-party contact — the connectivity probe in §1 above
> reaches Google's `connectivitycheck.gstatic.com`, as the operating system's own captive
> check does. The difference is that the probe is inherent to detecting a portal at all,
> while the DoH query is an additional party contacted for one specific diagnosis. It is
> the price of detecting DNS hijack: the comparison is only meaningful against a resolver
> the captive gateway does not control.
>
> The IP literal (`1.1.1.1`, not `cloudflare-dns.com`) is deliberate: a hostname would be
> resolved by the very resolver under suspicion, and a fully-hijacking gateway would
> answer it with itself, silently blinding the check.

**Routing — diagnostic requests are not bound to the captive network, with one
exception.** `VpnProbe`'s GET is bound to the captive Wi-Fi, so it travels outside the VPN
when Gatepath is excluded from it. When it is not, Android normally refuses the connection,
though the name lookup before it can go to the VPN's DNS servers instead. Unlike the portal
WebView and the connectivity probe, the rest of the battery issues its requests on the
device's **default route**. This is deliberate: part of the battery's job is to test
whether the *unbound* path works now (for example, because you just paused your VPN). When
a sign-in page has opened normally, though, it pins the whole process to the captive Wi-Fi,
so requests made while it is open can travel that way instead. The consequence is that when
your default route is a VPN tunnel or cellular, these requests — including the DoH query —
travel that path rather than the captive Wi-Fi.

Where that would make a probe's answer meaningless, the probe declines rather than
guessing: if the fallback probe proves the default route reaches the internet without
passing through the captive gateway, `RedirectLoopProbe`, `HttpsOnlyProbe`, and
`DnsHijackProbe` report *inconclusive* and send nothing at all, instead of reporting a
clean result for a network they never touched.

On **desktop**, diagnostics always use the app's default route. The desktop
probes issue plain `urllib` requests and use the system resolver. A reachable
host helper can isolate the portal WebView for native and Flatpak installs.
That isolation applies only to the WebView in the network namespace, including
in the hwsim test. [Desktop limitations](#desktop-specific-limitations-be-explicit)

## Android-specific guarantees

- Portal-session traffic is bound to the captive `Network` via
  `bindProcessToNetwork()`, **and the app verifies on every incident that the
  binding is honoured.** netd refuses explicit network selection for a UID
  covered by a secure (non-bypassable) VPN unless the UID can protect sockets
  (`NetworkController::checkUserNetworkAccessLocked`), so under Tailscale,
  TorGuard or WireGuard the bound probe fails with `EPERM`. Gatepath then
  reports **Tunnelled** and does not open a sign-in WebView. The product
  contract is therefore: **exclude Gatepath in your VPN client's app
  split-tunnelling.** Only then does the Wi-Fi-bound probe reach the gateway
  (**Confined**) and in-app sign-in is offered. If Android's "Block connections
  without VPN" is on, we expect it to block Gatepath even when excluded (not
  tested), so sign-in also means turning that setting off. Until the VPN
  reconnects, your other apps are then protected only by the VPN app's own kill
  switch, if it has one. Turn the setting back on afterwards. The state is classified by
  `ConfinementState.classify` and recorded in the evidence bundle; every
  audit entry carries `confinement`.

  A 204 on Gatepath's probe endpoint is not proof that there is no portal:
  venue walled gardens let `connectivitycheck.gstatic.com` through before
  sign-in (observed on a hotel portal, 2026-10-01, 10/10 pre-auth probes).
  In the **system handoff** only, Gatepath then defers to Android's own
  verdict: if Android launched the handoff with a sign-in URL, still flags
  the network `NET_CAPABILITY_CAPTIVE_PORTAL`, the bound probe got its 204
  over the Wi-Fi, and the process-wide bind was granted, the state is
  **Confined** on Android's URL. The capability check matters because the
  handoff activity is exported: another app can launch it with any URL, but
  cannot make Android flag a network captive. The handoff therefore only ever
  loads an intent URL (an http(s) URL with a host) while Android flags the
  network captive (`androidPortalVerdict`), so a forged intent cannot pick the
  page on a normal network; on a genuinely captive one it can still supply its
  own URL, as it could before. Protecting the exported activity is a separate
  follow-up. Without all four conditions a bound 204 stays **Unknown**
  (`BOUND_VALIDATED`); the in-app monitor path, which never has Android's URL,
  is unchanged.

  Costs, stated plainly: an excluded Gatepath is outside the VPN permanently,
  so its connectivity probe and the diagnostic DoH query leave in the clear
  over the default network at all times. Gatepath cannot bypass strict
  Private DNS (that needs `NETWORK_BYPASS_PRIVATE_DNS`), so a hostname portal
  under strict mode is reported as **DnsStrict** with the instruction to use
  the system handler or set Private DNS to Automatic for the sign-in.

  Gatepath's *diagnostic* requests are deliberately unbound and are not
  portal-session traffic; see
  [What Gatepath itself sends](#what-gatepath-itself-sends) for what they are and why.

> This is proven by an eval, not just asserted: the `tests/e2e-android` no-leak
> sentinel runs a debug-only `VpnService` as the system default network and fails
> the build if the bound portal session's traffic escapes onto it. It passes green
> on the CI emulator (`android-e2e`) and is non-vacuous — a positive control
> confirms the bound WebView actually attempted the sentinel, and the build
> separately proves the apparatus is absent from release builds (ROADMAP P0.1).

- VPN tunnel (Tailscale, TorGuard, WireGuard, OpenVPN) remains active and unmodified
  on all other connections — Gatepath never touches the VPN service.
- Encrypted DNS (Private DNS / NextDNS / DoT / DoH) remains active on all other
  connections — Gatepath does not change system DNS settings.
- Socket binding is enforced in the Android framework's socket-creation path: every
  socket opened by the process while bound is created against the captive `Network`'s
  underlying kernel interface, which the kernel then routes accordingly. The decision
  to bind is user-space (Gatepath calls `bindProcessToNetwork`); the binding cannot
  be bypassed by user-space code in the same process without explicitly using
  `Network.getSocketFactory()` or unbinding via `bindProcessToNetwork(null)`.

### VPN-interface prefixes

When detecting active VPNs to warn about, both platforms enumerate network interfaces
and match these name prefixes. **This list is the source of truth — both platforms
must match it.**

**Common (Android + desktop):** `tun`, `tap`, `wg`, `ipsec`, `ppp`, `tailscale`, `torguard`

**Desktop-only (Linux interface naming for vendor clients):** `proton`, `nordvpn`

**Android-only:** none currently — Android VPN clients use `tun*` exclusively.

If you add a vendor here, update `android/app/src/main/java/com/ventouxlabs/gatepath/network/VpnDetector.kt`
and `desktop/gatepath/vpn_detector.py` together.

### Tailscale full-tunnel (exit-node) detection

Beyond interface-name matching, Gatepath queries the Tailscale localapi
`/localapi/v0/status` to distinguish a **full-tunnel** exit node from a plain
split-tunnel Tailscale session. An exit node is active when the status response
carries a nested `ExitNodeStatus` object with a non-empty `ID` (a
`StableNodeID`); that object is omitted when no exit node is selected.

There is **no** top-level `ExitNodeID` field on the `/status` response — that
name belongs to `/localapi/v0/prefs` (the *configured* preference), not the
live status. Reading a top-level `ExitNodeID` from `/status` silently never
matches. Both platforms — `VpnHeuristics.tailscaleBodyIndicatesFullTunnel`
(Android) and `vpn_detector._is_tailscale_full_tunnel` (desktop) — must read
`ExitNodeStatus.ID`, and must fail safe to split-tunnel on any parse error.

On Android the localapi probe (a TCP connection to `100.100.100.100:80`) only runs
when some VPN interface carries a Tailscale-range address (100.64.0.0/10 or
`fd7a:115c:a1e0::/48`) or is named `tailscale*` (`VpnHeuristics.resolveTailscaleFullTunnel`).
Android names Tailscale's interface `tun*`, so the name alone cannot identify it. With
only other VPNs up (e.g. TorGuard) the probe is skipped and reports no full tunnel,
because the connection would otherwise be routed into that provider's tunnel and
reveal that the user checks for Tailscale. This is an address-range test, not an
identification: another VPN that assigns from 100.64.0.0/10 (for example Cloudflare
WARP's 100.96.0.0/12) still triggers the probe. Each interface is read on its own, so
one whose state or addresses cannot be read is skipped (or counted by name only) without
aborting the decision for the others.

### Caveat — `bindProcessToNetwork` is process-wide, not WebView-scoped

The Android API only allows process-wide rebinding. For the duration of an active
portal session, **every socket opened by the Gatepath process** is routed over the
captive WiFi network — including any future feature that issues HTTP. During a
session Gatepath also sends its own connectivity checks and diagnostics (see "What
Gatepath itself sends"), and these can travel over the captive Wi-Fi. New features that issue HTTP from the same process
during a session **must** re-evaluate this guarantee.

A single `ProcessBinding` (`network/ProcessBinding.kt`, one `@Singleton`, backed by
`AndroidNetworkBinder` over `ConnectivityManager`) is now the only thing that calls
`bindProcessToNetwork`. Every writer is one of two roles instead of running its own
save/bind/restore:

- **Owners** hold a `Lease` from `acquire(network)`, which returns null instead of a
  lease when the bind is refused (e.g. EPERM under a secure VPN), so a refused bind never
  claims the slot. Leases form a stack; the bound network always follows the top, and
  `release(lease)` removes a lease wherever it sits — not just the top — so releasing one
  owner never disturbs another still-live owner's binding. There are two owners:
  1. `GatepathWebView`'s `DisposableEffect.onDispose` (graceful close of a WebView). This
     is reached from more than the ordinary in-app flow: `CaptivePortalActivity`, the
     system-handoff entry point, composes the same `GatepathWebView` via `PortalScreen`,
     including from `ConfinementState.Unknown`'s `BOUND_VALIDATED` carve-out — a case
     where a refused lease is a real possibility, not a theoretical one (see below).
  2. `CaptivePortalActivity.onCreate`/`onDestroy` (the system-handoff entry point) —
     acquires its own lease and releases exactly that lease, which is safe even while
     `MainActivity`'s WebView holds a lease of its own, because releases are tracked per
     lease rather than by comparing the process-wide slot's current value.

  `GatepathApplication` is not an owner — it holds no lease of its own. On whole-app
  background it calls `suspendBinding()`: bind null immediately (even with a borrow, below,
  in flight, because it cannot wait for one) while keeping the owner stack, so the leases of
  a WebView that outlives the background stay live. While suspended no lease counts as
  bound (`isBound` is false), an `acquire` is deferred rather than bound, a release never
  re-binds, and a borrow that ends restores null. On foreground it calls `resumeBinding()`,
  which re-applies the top lease's network; a resume Android refuses follows the refused
  re-bind rule below (that network's leases are dropped and their holders told, and the
  process stays at null). `onTerminate` calls `releaseAll()`, the last-resort variant that
  clears every lease and binds null.

  Before this, the watchdog called `releaseAll()` on background and told no one: a live
  sign-in WebView kept its `Lease` object and went on loading, so in-page navigation, form
  POSTs and XHR followed the default route (a covering VPN, or cellular) after any screen
  lock or app switch mid-sign-in, and nothing re-applied the bind on return (issue #189).
  Suspending and resuming puts the bind back, but the owners are still not told when it is
  suspended, and device evidence showed that is not enough on its own: with the bind gone
  and the page still alive, Chromium opened about 21 new TCP sockets over cellular to the page's
  third-party hosts within about 4 s of a VPN coming up, even though
  `shouldInterceptRequest` refused every new request it saw. A live document, and the
  network stack under it, reconnect on their own once the bind is gone, so refusing
  requests is not enough on its own. The WebView now relies on three things, in order:

  1. **Blank requested before the suspend.** The sign-in screen's own ON_STOP navigates
     the page to a blank page. That is the last point before the suspend:
     `ProcessLifecycleOwner` dispatches its ON_PAUSE and the ON_STOP that suspends in the
     same main-thread message, about 700 ms after the last activity pauses, so an
     observer on the app-wide ON_PAUSE would run in the same message as the suspend. The
     gap can also be zero: when the last activity has already stopped by the time that
     delayed message runs, the screen's ON_STOP and the suspend follow each other with
     nothing in between. `loadUrl` is asynchronous, so the blank is **requested** before
     the suspend, not guaranteed committed; the per-request check below is what refuses
     the rest. Because it is the screen's ON_STOP, the page is
     also blanked when the screen leaves view inside the app (for example the sign-in log's
     share sheet). The app-wide ON_PAUSE still pauses the page's timers
     (`WebView.pauseTimers`, process-global, not undone on dispose; the next portal load, or a
     held ON_RESUME, resumes them) and stops the current
     load unless a blank is already in flight. **Form state is lost**: when the screen
     comes back with the pin held, the portal URL Gatepath opened is reloaded, not the
     page the user had reached.
  2. **The pin, checked per request while pinned.** The WebView holds its lease through a
     `PortalLeaseGate`, and "held" means the lease is still on the owner stack, the
     binding is not suspended, **and** the process is bound to its network right now
     (`ProcessBinding.isBound`), not that one was granted once. That check gates every `loadUrl` call site, and every request that
     reaches `WebViewClient.shouldInterceptRequest` (main frame, sub-resources,
     fetch/XHR, form POSTs): while the pin is not held it is answered with an empty 503
     (`PinnedRequestPolicy`). The only URLs allowed while unpinned are blank pages:
     exactly `about:blank`, or Gatepath's own tagged blank `about:blank#gatepath-<n>`;
     `data:`, `blob:` and `javascript:` URLs carry page-supplied content and pass only
     while the pin is held. Service-worker fetches never reach the page's interceptor;
     they go through one process-wide `ServiceWorkerClient` (`PinServiceWorkerClient`),
     which applies the same policy: a fetch passes only while some live sign-in screen's
     pin is held (`ServiceWorkerPin`), and with no screen registered every fetch but a
     blank is refused. A main-frame load that starts on a stopped screen, or without a
     held pin, is stopped and blanked in `onPageStarted` (the error panel is left as it
     is), and a main-frame request refused by the interceptor is remembered so the
     following re-check blanks its synthetic 503 before reloading.
  3. **Fail closed.** The sequencing lives in `PinLifecycle` (pure Kotlin, unit-tested).
     Every load and every acquire passes one rule: the screen is at least STARTED, the
     pin has not failed closed, and the gate is the one currently published for the
     current network; a load also needs the pin held right now. So a network attached
     while the screen is stopped is not acquired until ON_START, and a URL change or
     reload while stopped is loaded at the ON_START re-check. The screen's ON_START and
     ON_RESUME, a refused request, a dropped lease, and a retry after contention (only
     while the screen is started, so a WebView in a stopped activity below never
     re-binds itself on top) re-check the pin through `PortalLeaseGate.restoreIfLost`:
     - still held, or re-acquired and confirmed bound: the portal URL is reloaded if the
       page was blanked (always, after a re-acquire);
     - **another network borrowed** (`UNAVAILABLE`: the lease is live but the process is
       on the probe's network, or a new lease landed during a borrow and could not be
       tested): not a refusal. The page is blanked if it is not already (so a visible
       page loses its form state when a probe borrows another network; before this
       change it stayed and its requests got 503s for the probe's duration), its
       requests stay refused, and the check is retried every second, at most 30 times
       (`PinRecovery.MAX_CONTENTION_RETRIES`), and on the next ON_START or ON_RESUME;
       contention that outlasts that is treated like a refusal (blank, gate closed,
       `BIND_REFUSED`). A **suspended** binding is treated the same way: on return the
       screen's ON_START re-check may run before or after the app-level resume (the
       design does not rely on either order; both are unit-tested), so a re-check
       while still suspended keeps the live lease without acquiring another and waits
       blank, and the next re-check (ON_RESUME, or the retry) finds it bound and reloads.
       If the resume runs first, the ON_START re-check finds the pin held and reloads at
       once. Either order binds the Wi-Fi once and loads nothing while unbound. A screen
       that first opens while still suspended keeps its deferred lease (not a refusal)
       and waits blank the same way. A lease that is live but not bound while **no**
       borrow is in flight and the binding is not suspended is not contention (a higher owner's re-bind was refused; see below): the
       replacement lease is acquired first and the stale one is then released below it
       (no bind call);
     - a lease that is gone (evicted because a resume, a borrow's deferred re-bind or an
       owner's re-bind of it was refused, or cleared by `releaseAll()`) is re-acquired; if that
       is confirmed bound the page is reloaded, and if it is **refused** (a VPN that came
       up meanwhile, the Wi-Fi gone) the page is blanked first and then `BIND_REFUSED`
       is shown. A refusal is final for that network's gate.

     When a refused re-bind drops the lease, `ProcessBinding` calls the holder back (the
     lease's `onDropped`, possibly from the borrow's background thread); the screen posts
     to the main thread, blanks the page at once, and re-checks if it is started.

  Disposal and a network replacement follow the same order: the gate is unpublished
  (requests refused), the page is blanked, the timers are paused, and only then is the
  lease closed, even if blanking throws. Each network gets its own `PortalLeaseGate`; because
  the WebView is reused, the replacement gate is not consulted by the request check until
  the latest blank has finished loading (`GateSlot`), so a late request from the old
  document sees no held pin. Each blank carries a generation in its URL
  (`about:blank#gatepath-<n>`, `BlankUrl`), and only the latest one's `onPageFinished`
  counts: an older or duplicate completion, or one that arrives after a later page
  started, publishes nothing. A completion that arrives while the screen is stopped
  publishes at the next ON_START. If a started screen's replacement blank has not
  committed within 2 s, the replacement gate is closed (its lease released) and the
  screen fails closed with `BIND_REFUSED`. The handoff activity's own lease is not
  re-acquired; it only feeds classification, which reads it as bound
  (`ProcessBinding.isBound`) rather than non-null or merely live. The handoff adopts a
  network only if it is a Wi-Fi, not a VPN, that Android flags captive
  (`NET_CAPABILITY_CAPTIVE_PORTAL`): the network in Android's `EXTRA_NETWORK` is checked
  too, and one that fails is rejected (never swapped for a fallback); without the extra,
  the bound or default network is checked the same way (`handoffNetwork`). Otherwise the
  activity finishes rather than treating cellular, a VPN or a validated Wi-Fi as the
  captive Wi-Fi.

  `ProcessBinding.release` re-binds only when the released lease was actually removed
  and was the top of the stack, and the binding is not suspended. A stale release (after
  `releaseAll()` or a drop) or the release of a lease below the top leaves the binder
  alone, so it can no longer re-bind a fresh owner's network, have that redundant bind
  refused, and drop the fresh owner. A bind
  that throws is treated as refused, so `release` never throws out of a teardown path, and
  `suspendBinding()` and `releaseAll()` return whether the unbind was accepted, which the
  application logs.
  `isBound` treats a binder whose `current()` throws as not bound, and `PortalLeaseGate`
  releases any acquisition it cannot confirm.

  A refused re-bind never moves the process. When the top of the stack is re-bound (a
  release, a borrow ending, or `resumeBinding()`) and Android refuses it, every lease on that network is
  dropped and its holder told, and nothing else is bound: not the next owner down, and
  not null. Unbinding would send a still-visible page's sockets down the default route (a
  covering VPN); leaving the previous binding in place keeps them off the default route.
  For a refused resume the previous binding is the null the suspend left, so the process
  stays unbound, but every lease on the refused network is gone and lower owners are not
  bound, so no sign-in page loads or sends requests until its holder re-acquires (and,
  if that is refused too, fails closed).
  After a borrow the previous network is the probe's Wi-Fi or Ethernet, which netd does
  not refuse unless an always-on lockdown VPN is active, so this limits where the
  traffic goes rather than refusing it (see the residual below). The stack is only bound
  to null when a release leaves it genuinely empty.

  Residuals, stated plainly:
  - **Check-then-connect.** `shouldInterceptRequest` (and the service-worker client's)
    decides; Chromium opens the socket after it returns. The pin can be lost between the
    two, and connections Chromium opens on its own (pool reconnects, preconnects) never
    pass the check. **Redirect hops** and **WebSockets** already open are not
    individually checked. A WebSocket opened while the pin was held keeps its connection
    until the page is navigated away (the blank).
  - Confinement of a live document therefore rests on the blank being requested before
    the suspend, on the process bind while the pin is held, and on failing closed. The
    blank's navigation is asynchronous: a document can still issue traffic between the
    request and the commit.
  - **A process-wide borrow can still move the bind.** `CaptivePortalMonitor`'s probe
    borrows the process bind for its duration. While it borrows a *different* network the
    pin reads as not held and requests get 503s, but connections Chromium opens outside
    the interceptor during that window follow the probe's network.
  - A connection already in flight when the pin is lost completes on the route it opened
    on.
  - A gate that is opened while a probe borrows another network cannot confirm its bind
    and shows `BIND_REFUSED` (no retry for a first open).
  - The blank correlation relies on the WebView reporting the blank's URL fragment
    (`#gatepath-<n>`) to `onPageFinished`. That is not covered by unit tests; if a WebView
    build dropped the fragment, a network replacement would fail closed with
    `BIND_REFUSED` after the 2 s deadline instead of loading.
    A same-document blank-to-blank navigation (for example blank `#4` to `#6` after a
    cancelled load) may not fire `onPageFinished`; it fails closed after the 2 s deadline
    and costs availability only.
  - After a refused re-bind the process stays bound to its previous network, possibly
    with no owner left, until the next release, acquire, or the background
    `suspendBinding()`; owners below the refused one stay on the stack but not bound until
    their holder re-checks.
- **Borrowers** pin the slot for the duration of a block and restore it to the *current*
  top of the owner stack afterward — never to a value saved before the block ran, which is
  what let a stale restore happen under the old per-caller design.
  `CaptivePortalMonitor`'s per-network probe is the one borrower, via
  `processBinding.borrow(network) { probe.probe(...) }`.

An `acquire` made while a borrow is in flight cannot test the real bind without disturbing
the borrow's pinned network, so it pushes a lease without binding. Two rules keep that
from failing open. `ProcessBinding.isBound` is false for such a lease until the process is
actually bound to its network, and `PortalLeaseGate` releases a new lease it cannot confirm
that way: a first `open()` reports it as a refusal, while `restoreIfLost()` reports
`UNAVAILABLE` and tries again later. When the monitor's probe borrows the portal's own
network (the production case) the process is already bound to it and the lease confirms.
And when a borrow ends, or the top owner releases, a re-bind of the new top that is
refused drops every lease on that network from the stack, so the stack never claims a
network the process is not on, calls each holder back, and binds nothing else (see above).
A refused `acquire` outside a borrow is reachable in production too: the
`BOUND_VALIDATED` carve-out above proves a validated probe, not a successful process-wide
bind. In `GatepathWebView`, a lease that was refused, is no longer live, or is not bound
skips every load (`PinLifecycle.loadPortal`) and refuses the page's requests, and a
refusal surfaces `PortalLoadErrorKind.BIND_REFUSED` instead of silently loading over
whatever route is currently bound; the residuals above are what this does not cover.

If the process is killed by the OS without lifecycle callbacks firing, the binding
ends with the process — Android does not persist it across launches.

A debug-only intent (`gatepath.debug.sentinel_probe`) sends one bound-network
sentinel probe on demand for the `tests/e2e-android` no-leak proof; it exists
only in debug builds and is stripped from release, like every other
`gatepath.debug.*` extra.

## Desktop-specific limitations (be explicit)

- Linux's `SO_BINDTODEVICE` requires `CAP_NET_RAW`, which is unavailable in the Flatpak
  sandbox by design.
- Without a reachable host helper, the in-process WebView uses the host's
  routing. A full-tunnel VPN may send its traffic through the tunnel, where
  the VPN endpoint may be unable to reach the captive gateway.
- **Mitigation:** Gatepath detects active VPN interfaces. When the portal opens in the
  in-process WebView it sets a warning banner on its main window. The sign-in page covers
  that window, so you see the banner only after the page closes. On the netns-helper path
  the portal window is route-confined and no banner is shown.
- **Detection with a VPN up:** Gatepath's own HTTP probe follows the host routes, so
  behind a full-tunnel VPN or kill switch it can find no portal. NetworkManager's
  per-device connectivity verdict (`Ip4Connectivity == PORTAL` on the Wi-Fi device) is
  therefore also used, but only to **offer** a window, and only when all of these
  hold: the netns helper is reachable, a VPN interface is detected (no widening for
  non-VPN users; with no VPN no NM lookup is made at all), no session is active, and
  the gate allows it. The offer is an
  in-window banner with fixed text ("Sign-in page
  detected behind your VPN. Open it in the isolated window?") and an explicit "Open"
  button; **nothing engages the helper until the user clicks**. An unanswered prompt
  expires after 120 s and counts as a decline. An NM-triggered open never falls back
  to an in-process WebView: if the helper is unavailable or refuses it shows the VPN
  banner and stops.
- **Helper reachability** (`helper_reachability.py`) is asked of the bus daemon, not
  the helper: the name has an owner (`NameHasOwner`) or a service file
  (`ListActivatableNames`). Neither call starts the helper or prompts. No bus, an error
  or a call that times out means unreachable, so no offer (connecting to the bus has no
  timeout of its own). It runs on the monitor's worker thread
  before each offer and is never cached. A helper that appears after start-up is
  therefore offered at the next check (an NM signal or a bounded re-read; installing it
  does not itself wake a check), and the checks it missed spend no budget and start no
  cooldown. If the helper goes away, no further offer is made; an offer already on
  screen stays, and clicking it is refused with the VPN banner. "Activatable" does not
  prove the helper will start: that failure also appears only after the click. A portal
  found by the HTTP probe does not depend on this check. In the Flatpak, both calls pass
  the bus proxy with the existing helper grant; without that grant (the draft Flathub
  manifest) the helper is always unreachable and no NM offer is made.
- **NM trigger bounds (exact):** one offer in flight at a time; every outcome is
  bound to its own offer id, so a late report cannot clear a newer offer. After a
  window opens the interface is spent. A spent interface is released when any of:
  NM reads that device `FULL` (connectivity 4) on two consecutive checks (UNKNOWN,
  NONE, LIMITED, an unreachable NM or an absent device, e.g. the Wi-Fi device moved
  into the helper's netns, never count and reset the streak); its active connection
  changes (a hash of the connection UUID is compared; neither the UUID nor the SSID
  is logged); the device goes `DISCONNECTED` then `ACTIVATED`; the VPN goes away
  (so a later captive network B on the same interface is offered); or 30 minutes
  pass, so event-driven mode, which only checks when NM signals a change (or on the
  bounded re-read below), cannot latch an interface forever. None of this bypasses the limits below. No offer within
  60 s after a session was last seen active or an open; a dismissed or refused offer
  starts a 300 s cooldown (global, because a refusal is usually systemic: helper or
  policy); 3 declines for one interface within the rolling hour stop that interface
  (one WARNING), and re-arming does **not** reset that count, so a network cannot
  clear it by faking `FULL`. A probe-path session racing an offer, or an offer whose
  VPN or NM `PORTAL` verdict is gone when the user clicks, is skipped: not a decline,
  no budget spent, and a neutral notice ("The sign-in page is no longer detected.")
  is shown instead of the VPN warning. The check made at click time (VPN still up,
  NM still naming the *offered* interface, which is the one engaged) does blocking
  D-Bus and VPN work, so it runs on a worker thread with a 5 s timeout; a timeout
  counts as skipped. **Hard cap: at most 4 NM-triggered attempts (opened or
  declined) per rolling hour**, however often NM flaps; at the cap the trigger is
  suppressed with one WARNING until an attempt ages out. Each attempt that engages
  the helper needed a user click.
- **Exact bookkeeping:**
  - A successful open (`consume`) resets the strike count of that interface and
    connection and starts the 60 s cooldown. Strikes are keyed by (interface,
    hashed connection), so declines on network A do not block network B on the same
    interface; the hourly cap still bounds the total.
  - The post-teardown cooldown starts when the session ends: the window reports the
    close, which matters in event-driven mode where nothing observes the gate during
    a session.
  - Skipped offers (a session raced the offer, the offer was no longer valid when
    clicked, or the click-time check failed or timed out) spend no budget and are not
    strikes, but they need a click and start a 30 s skip cooldown so the banner
    cannot be offered again instantly. A timed-out or failed check shows "Could not
    confirm the sign-in page; try again.", distinct from "The sign-in page is no
    longer detected.". Closing the window while a check is running resolves the offer
    once and a late result engages nothing.
  - Strikes are keyed by (interface, hashed connection). When the connection token is
    unreadable the strike matches every connection of that interface (and an
    unreadable reading counts all of the interface's strikes), so flipping the
    token's readability cannot evade them.
  - The session-end hook runs after the helper has been disengaged, so the 60 s
    cooldown starts when the radio is back.
  - Re-arming needs two `FULL` readings at least 5 s apart, so a burst of manager
    `StateChanged` or device `Ip4Connectivity` signals cannot re-arm instantly.
    Device signals raise the number of checks, not the number of offers: every
    limit above still applies to every check, and flood tests (a device signal
    burst every 2 s for two simulated hours) assert the hourly cap, the cooldowns
    and the re-arm spacing still hold.
  - Every outcome is reported against its own offer id. Any exception on the click
    path is logged, reported as a decline and shown as the VPN warning. The
    in-flight mark is cleared by the offer's report; only if no report ever arrives
    (for example the offer is dropped before the window sees it) does it fall back
    to its 5-minute safety expiry.
- **Audit field `vpn_warning_shown`:** `AUDIT_LOG_SCHEMA.md` defines it on desktop as
  `true` if the VPN warning was set on the main window, which the user sees after the
  page closes, and not on the netns-helper path. The NM consent prompt mentions the VPN but is not that warning,
  so a session opened from an accepted NM prompt on the helper path records
  `vpn_warning_shown=false`, consistent with every other helper-path session. The
  fact that the session was NM-triggered is not recorded in the audit entry.
  **Without the helper (including Flatpak-only installs) a full-tunnel VPN or kill
  switch can still hide the portal from detection entirely.**
- **What wakes the check:** the manager's `StateChanged` **and** `PropertiesChanged`
  on any NM Device object (`/org/freedesktop/NetworkManager/Devices/<n>` only;
  `Ip4Connectivity`, `State` becoming `ACTIVATED`, or `ActiveConnection`),
  coalesced into one check per main-loop idle. A passive capture of real
  NetworkManager showed why the manager signal alone is not enough: the Wi-Fi
  device's `Ip4Connectivity` changed to `LIMITED` while the manager state stayed at
  `CONNECTED_SITE` (60) and **no** manager `StateChanged` was emitted. Manager state
  60 covers both `LIMITED` and `PORTAL`, so a device going `NONE` → `PORTAL` very
  likely emits no manager `StateChanged` either; that is inferred from the capture,
  not observed. One check also runs right after the monitor subscribes, so a network
  that is already captive when the app starts (no signal will come) is evaluated
  once; it goes through the same gate. If the device subscription cannot be made,
  one WARNING is logged and only the manager signal is used.
- **Bounded safety re-read:** as a backstop for a missed signal, the check re-runs
  every 20 s while a **Wi-Fi** device (`DeviceType` 2, read once per device; an
  unknown type never arms) is `ACTIVATED` and its last reported `Ip4Connectivity`
  is not `FULL`, within **a 5-minute window per activation, with an hourly tick
  cap**. The window opens only when the device goes from not activated to
  `ACTIVATED` or moves to a different active connection; connectivity changes, a
  repeated `ACTIVATED`, the same connection or `/` never extend it. Re-association
  or VPN flapping does reopen it, so re-reads are capped at 30 per device and 60 in
  total per rolling hour (measured on `CLOCK_BOOTTIME` where available, so time spent
  suspended counts toward both the window and the caps). VPN and other non-Wi-Fi devices still wake a check but
  never open a re-read window. At most 64 devices are tracked and a device at
  `State` <= 30 (disconnected, unavailable, unmanaged) is dropped. A re-read can
  only lead to an NM offer through the gate: if the HTTP probe finds a portal during
  a re-read (no VPN), it is **not** opened, so a sign-in window the user closed
  without signing in is not reopened every 20 s; only a real NM signal re-opens it.
  A re-read with no offer spends no budget.
- **Signal spoofing and the GLib floor:** the device subscription is pinned to
  sender `org.freedesktop.NetworkManager` and arg0
  `org.freedesktop.NetworkManager.Device`. GLib only enforces a well-known-name
  sender pin against other local processes from **GLib 2.80.1**
  (CVE-2024-34397) or a distro backport. With an older GLib any local process can
  emit a matching signal and wake a check or a re-read; that is noise only: the
  coalescing, the re-read caps above and the gate still bound every offer, each
  check re-reads NM itself rather than trusting the signal's values, and an offer
  still needs a click. The pin and arg0 match are tested against a private
  `dbus-daemon` spawned by the test, not against a live NetworkManager.
- **Unvalidated hypothesis H1:** this trigger works only if NM keeps reporting
  `PORTAL` on the Wi-Fi device while a full-tunnel VPN is up. That is **still
  unvalidated**: the capture above contained no `PORTAL` reading at all, and
  nothing has been verified on real hardware with a VPN client. If NetworkManager
  reports `LIMITED` or `NONE` under the VPN, Gatepath only has its usual HTTP
  probe for detection. The Docker test delivers a device-only `PORTAL` signal
  from mock NetworkManager to the desktop app, selects **Open**, and verifies
  that a helper refusal ends the attempt.
  [Docker VPN trigger scenario](../tests/e2e-docker/README.md#scenario-vpn-trigger-nm-portal-behind-a-vpn-234-238)
- If a full-tunnel VPN still blocks sign-in, Gatepath can recommend pausing
  the VPN and reconnecting to the Wi-Fi network.

### Host netns helper — status

The privileged host helper (`desktop/gatepath-netns-helper/`) moves the
captive Wi-Fi radio into a dedicated network namespace and runs the portal
WebView there. Both the native app and Flatpak can use it. The kernel confines
the WebView's network traffic to that namespace, including when the host
has a full-tunnel VPN configured.

The WebView's filesystem is read-only too, apart from `/tmp`,
`/run/user/<uid>`, `/dev` (such as `/dev/shm`) and a private, size-capped cache
that disappears when it exits (`src/portal_confinement.rs`). Page content that
compromises the WebView therefore cannot directly write
`~/.config/gatepath`, `~/.local/state/gatepath` or anything else in the home
directory, wherever that is and whether or not the directories exist yet.
This is **not** a full sandbox: the WebView runs under your UID with your
session bus, so code running in it can still ask another of your processes to
write a file (for example `systemd --user`), or go through that process's
`/proc/<pid>/root`. Removing the session bus alone would not stop this: code in
the WebView can also leave a unit drop-in in `/run/user/<uid>/systemd/user`,
which your own systemd later runs outside the sandbox. Your own cgroups under
`/sys/fs/cgroup` stay writable too. Two kinds of path stay directly writable: a filesystem
mounted under your home while the window is open, and files other apps share
through the document portal (`/run/user/<uid>/doc`, not tested). It can also
still read what you can read, and hold a lock on any file it can read.

**It is implemented and validated end-to-end on a `mac80211_hwsim` virtual
radio** (the real kernel Wi-Fi stack: nl80211/cfg80211, `wpa_supplicant`, DHCP,
`iw phy … set netns name`). The `tests/e2e-hwsim/` harness proves the full
privileged path and the no-leak invariant: a trusted-net sentinel is
unreachable from inside the netns while the captive portal is reachable —
green and reproducible on real hardware (Bazzite). One caveat remains: only
**open** captive networks are supported (WPA2-PSK/EAP would need credential
capture from NetworkManager); physical-card confirmation (real Wi-Fi
firmware/RF quirks) is pending but is no longer the core unproven risk. See
[`BLOCKERS.md`](BLOCKERS.md) for the remaining confirmation checklist. Until
confirmed on a physical card, treat the isolation guarantee as
hwsim-validated, not production-validated. Deployment of the helper on atomic
distros (e.g. Bazzite) is analysed in
[`DESKTOP_NETNS_DEPLOYMENT.md`](DESKTOP_NETNS_DEPLOYMENT.md).

### Native netns helper: the client MAC across the handoff

What the code does, and nothing more:

- **The helper never sets or changes a MAC address.** Before the PHY move it
  reads the netdev's address from the kernel (`/sys/class/net/<if>/address`).
  Inside the netns, before the link is brought up, it reads the address again
  (`ip -n gatepath -o link show`, read-only). If the two differ it refuses the
  session with `mac_mismatch` and tears the half-built netns down (fail
  closed); an unreadable address is also a refusal.
- It writes `mac_addr=0` as a global option in the in-netns `wpa_supplicant`
  config. That is explicit documentation of wpa_supplicant's default ("use
  permanent MAC address", per its sample config) and is probably inert; no
  behaviour is claimed for it, and the unit test pins only the rendered line.
  Seeing no rewrite on the hwsim virtual radios is the expected result and says
  nothing about real drivers. The check before link-up does not cover the later
  association, so the helper reads the address a second time after DHCP
  succeeds and refuses (`mac_mismatch`, full teardown) if it changed. That is
  a detector for a rewrite, not a guarantee against one.
- The helper's own audit log (not the shared audit schema) records two
  booleans on `setup_captive`: `mac_preserved` and `mac_locally_administered`
  (the `0x02` bit of the first octet). The address itself is never logged.
- After teardown the desktop app reads the Wi-Fi device's `HwAddress` and the
  active profile's `802-11-wireless.assigned-mac-address` keyword from
  NetworkManager (read-only), once NetworkManager has re-activated the device,
  and compares the address with the value read before setup. If the profile's
  keyword is `random` and the address changed it shows a warning banner that
  the portal may no longer recognise the client. The debug log gets the
  changed/unchanged result and the policy keyword (a literal MAC in the
  profile is reported only as `explicit`); no MAC address is logged.
- **Not covered:** the app reads only the profile's own setting. A global
  NetworkManager default (`wifi.cloned-mac-address` in `NetworkManager.conf`)
  is not read, so a profile that leaves the policy unset gives no warning even
  if the global default randomises. Interface names such as `wlx<mac>` embed
  the MAC, and the interface name is already recorded in the existing audit
  fields; the "never logged" rule covers the address Gatepath reads, not that.

What this does **not** do: it does not hide or randomise the address (the MAC
NetworkManager chose is already visible to the network through association and
DHCP before Gatepath is involved), it does not write NetworkManager state, and
it does not fix a `random` profile; set `stable` instead (see
[`DESKTOP_NETNS_DEPLOYMENT.md`](DESKTOP_NETNS_DEPLOYMENT.md)). Forward note:
Stage 2 of the MAC-privacy plan (an opt-in in-memory pin of the current MAC on
`random` profiles) exists in the source tree, but no app code path can reach
it and its setting defaults to off, so the statement above stays true. If
Stage 2 is ever enabled, the **app** will write in-memory NetworkManager state
(`Update2` with `IN_MEMORY | NO_REAPPLY`, never to disk), using the user's own
polkit rights. An in-memory pin lasts until a successful revert, the next app
start (journal recovery runs only then) or a reboot. If another tool (for
example GNOME Settings) saves the profile while it is pinned, the pin is on
disk: it then survives reboots until the user resets the profile's MAC
policy, and Gatepath only warns (it never edits disk). Detecting that
assumes NetworkManager marks an in-memory change `Unsaved` (unverified).
The unwired pin code checks for this flag after its own pin. If a matching
pin had an unverified initial flag and the current flags still lack
`Unsaved`, it retains the journal entry and skips that revert because the
pin's persistence is uncertain. A later positive read can allow a revert.
The state machine emits `WARN_PIN_MAY_PERSIST` after two consecutive unreliable
results or when the retry limit is reached.
Turning the setting off leaves an existing pin in place. While a pin lasts the profile
presents one fixed MAC that venues sharing an SSID can link across sites. The helper's authority bound ([`RATIONALE.md`](RATIONALE.md),
sections 3 and 5) does not change. Stage 2 is unverified on real
NetworkManager and on real hardware ([`BLOCKERS.md`](BLOCKERS.md)). Verification
status: unit tests with fakes, plus one `tests/e2e-hwsim/` matrix run on
2026-12-04 (bare-metal Bazzite, NetworkManager 1.58.1, `mac80211_hwsim` virtual
radios) that showed the MAC carried through for all five policies. The app's
`NMDeviceMacSource` policy read, called once before setup as root, returned
exactly the configured policy in each, and the app's `evaluate_handoff`
decision function returned `should_warn=True` only for `random`; the GTK
banner, the `window.py` wiring, and the app's own `hw_address` read and
`take_snapshot` timing were not exercised. That evidence is from virtual radios
only, one NetworkManager version (1.58.1) and a harness that reads NetworkManager
as root while the app is expected to read as the user session, which the
harness does not exercise (`connection.permissions`-restricted profiles are not
covered); no physical card has been checked ([`BLOCKERS.md`](BLOCKERS.md)). The
harness's `nmcli connection up` reconnect assist is harness-only help, flagged
in the artifacts.

### Decision: the Flatpak MAY reach the netns helper (#126)

The GitHub release Flatpak manifest grants
`--system-talk-name=com.ventouxlabs.Gatepath.NetNsHelper`. On a host where the
helper and host portal runtime are **also** installed, the sandboxed app therefore
can use the confined netns path. The draft Flathub submission manifest keeps
that permission commented out.

The native `gatepath-netns-helper` RPM supplies the desktop Python app, fixed
portal runner, helper and required GTK/WebKit dependencies together. The sysext
contains the helper/runner wrapper but requires the host Python app/runtime
separately. If a helper attempt fails on the ordinary HTTP-probe path, Gatepath
can fall back to explicitly unconfined browsing. An attempt started from the
NetworkManager consent offer ends when the helper fails. Desktop diagnostic
fetches use the caller's normal route. The helper namespace confines the WebView.

Before this, the sandbox's bus proxy hid the helper's name, so every helper call
failed (`NetnsClient.connect()` itself contacts nothing and can still succeed), and a user who had installed both components silently received the
*weakest* configuration Gatepath ships. The helper never excluded the Flatpak —
its bus policy allows any caller, and authorisation is polkit, not bus policy —
so the missing grant was the only thing in the way.

**This is a real trade, not a pure upgrade.** `LaunchPortal` spawns the portal
runner on the host as the calling user, so the portal page renders **outside**
Flatpak confinement, inside a netns instead:

| | Flatpak sandbox | netns (helper) |
|---|---|---|
| Network isolation | none beyond `--share=network` | kernel-enforced no-leak |
| Filesystem / syscall isolation | strong | filesystem mostly read-only (not in version 1.2.2 and earlier, where the window can write to your home directory), no syscall filter; runs as your user with your session bus |

We take the netns side deliberately, because this document is explicit that the
product's core claim is *network* isolation — preventing captive-portal traffic
from leaking onto the trusted network or a VPN. A user who installs the helper
has opted into exactly that.

**Residual risk, stated plainly.** The Flatpak renders attacker-controlled
HTML/JS from a captive gateway in WebKit, which is a realistic RCE surface. With
this grant, a sandbox escape also inherits a line to the helper. What that
actually buys an attacker is bounded:

- `SetupCaptive` / `TeardownCaptive` are polkit `auth_admin_keep` — an admin
  password, which polkit remembers briefly (about five minutes) for each of the two.
- `LaunchPortal` is **not** polkit-gated. It is gated on an active session
  already existing, on the caller being the same D-Bus sender that created it,
  and on a **compile-time-fixed** exec path (`PORTAL_RUNNER_PATH`) with
  validated URL and display-environment arguments. It is not arbitrary process
  spawn.

So the escalation requires the app to already hold an authorised session, and
yields a re-spawn of the fixed runner rather than arbitrary code execution as
the user. Narrowing it further — a distinct polkit action for `LaunchPortal` —
was considered and deferred: the helper's throttle exists specifically to avoid
a prompt per call, and adding one would regress that UX for a bounded gain.

**Untested at the time of writing:** whether a polkit `auth_admin_keep` prompt
reaches the user cleanly from a Flatpak-confined caller, and what subject
`polkitd` attributes to it. If it does not, dual-install users fall back to the
unconfined path exactly as before — the grant cannot make things worse than the
status quo it replaces.

### Caveat — tracker-resource requests are logged, not blocked, on both platforms

Neither platform cancels tracker-domain subresource requests. Since PR #33 both
observe them, increment a counter, and let the request complete. The difference
is only in the API, not the outcome: Android's
`WebViewClient.shouldInterceptRequest` *could* cancel, but Gatepath's
implementation counts and returns `null`, which hands the request back to the
WebView unchanged; desktop's WebKitGTK `resource-load-started` signal is purely
informational and could not cancel even if we wanted it to.

The counters are therefore `observed_resource_requests` and
`observed_navigation_attempts` (schema v2, both platforms) — read them as
*"observed"*, never *"blocked"*. They were named `blocked_*` in v1, which is
exactly the misreading the rename exists to stop. See
[AUDIT_LOG_SCHEMA.md](AUDIT_LOG_SCHEMA.md) for the field semantics.

Why not block: on desktop the API cannot. On Android it could, but returning an
empty response for an embedded analytics script made the portal page's own
inline init throw on the first `gtag(...)` call, killing every later statement
in that `<script>` — including the Continue button's click handler. The captive
session is short-lived and cookies and web storage are cleared on dispose, so
the exposure is bounded to the sign-in flow. See `GatepathWebView`'s
`shouldInterceptRequest` for the full note.

## What neither platform protects against

- The portal operator can see your device's traffic during the portal session. This is
  unavoidable — it's the mechanism. Authenticating to a portal means revealing yourself
  to it.
- Portal pages may fingerprint your device via browser APIs (canvas, WebGL where
  available, navigator properties). We disable some, but the surface is large.
- Gatepath does not verify the portal operator's identity. A malicious actor on the
  same network can impersonate the portal.
- Gatepath does not protect against vulnerabilities in WebKitGTK or the Android
  System WebView. Keep your platform up to date.

## Threat model summary

| Adversary | In scope? |
|---|---|
| Portal operator capturing portal-window traffic | **Out** (unavoidable) |
| Portal operator capturing your VPN/DNS traffic on Android | In — prevented |
| Secure VPN covering Gatepath (not excluded) | **Fail-closed**: bound sockets get `EPERM`, no sign-in, no leak; user is told to exclude Gatepath |
| Portal operator capturing your VPN/DNS traffic on desktop | **Partial** — warned, not prevented |
| Portal page running tracking scripts | **Partial** — allowed (captive vendors embed GA/GTM in splash pages and break on `gtag is not defined`); observed + counted; persistent state wiped on session close |
| Portal page persisting cookies / `sessionStorage` / `localStorage` / cache after session | In — wiped via `CookieManager.removeAllCookies` + `WebStorage.deleteAllData` + `clearCache` |
| Portal page navigating to off-domain phishing pages | **Partial** — allowed (captive vendors POST sign-in forms cross-host); observed + counted; 10-minute session window caps the exposure |
| Operator-network attacker exploiting WebView vulns | Out (mitigated by platform updates) |
| Bug in Gatepath's own state machine leaving session open | In — a 10-minute limit; see "Known gaps" for desktop with the helper |
| Connectivity-check host (Google/Canonical) learning a device is probing | Out (inherent — the OS's own captive check contacts the same endpoint) |
| Third party (Cloudflare) learning a device is behind a captive portal | **Out — accepted cost**: one DoH query per diagnostic run, no identifiers attached; see [What Gatepath itself sends](#what-gatepath-itself-sends) |
| Portal operator observing Gatepath's own diagnostic requests | Out (unavoidable — diagnosing a portal means talking to it) |
| Diagnostic requests travelling the VPN/cellular default route (Android) | **In scope — accepted and bounded**: documented above; probes whose answer would be meaningless on that route decline and send nothing. Not covered by the no-leak sentinel, which proves confinement of the *portal session*, not the diagnostic battery |
| Desktop diagnostic requests travelling the default route (no confinement) | **In scope — accepted**: the diagnostic battery sends its `urllib` GETs and DoH query on the app's default route in both the native and Flatpak builds. The helper's virtual-radio no-leak test covers the WebView in the namespace. |
