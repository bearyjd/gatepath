# Gatepath — Build Blockers

This file tracks issues that block parts of the MVP from being verified end-to-end in
the build environment. Each entry should name the file, the symptom, the diagnosis, and
the workaround (if any).

## Status

The two code-level blockers that gated the desktop **netns isolation** path
(the Android-parity "bind portal traffic to the Wi-Fi interface" capability)
are now **implemented** — see RESOLVED entries below. The privileged exec paths
are now **validated end-to-end on a `mac80211_hwsim` virtual radio** by
`tests/e2e-hwsim/` — see BLOCKER-DESK-003 (RESOLVED) below. Remaining:
physical-card confirmation (#45), the documented open-networks-only
limitation, and the open items below. See [`DESKTOP_NETNS_DEPLOYMENT.md`](DESKTOP_NETNS_DEPLOYMENT.md)
for the full findings and deployment analysis. The complete native RPM now
includes the desktop app, helper, runner and required GUI dependencies; Fedora
CI covers build/install/runtime smoke tests. The sysext still requires the
host Python app/runtime separately.

The 2026-12-06 to 2026-12-07 desktop pytest run on a Wayland host passed
1,410 tests with 3 skips. Wi-Fi was the host's only uplink. The physical helper
and MAC checks are still pending, as is H1, whether real NetworkManager reports
`PORTAL` for the Wi-Fi device under a full-tunnel VPN. See the
[security model](SECURITY_MODEL.md) and the
[physical-card checklist](PHYSICAL_CARD_TEST.md).

---

## Open

### Open — closing an isolated desktop session needs a second administrator check

`TeardownCaptive` has its own polkit action with `auth_admin_keep`, separate from
`SetupCaptive`. At the 10-minute limit the app asks the helper to tear down. If
nobody answers the prompt, the page stays open and the computer stays without Wi-Fi.
If it is refused, the app does not ask again, and closing the window then gives the
Wi-Fi back after 30 s. Found by
reading the code and with a stub helper; the real prompt has not been observed.

### Open — a failed automatic teardown is retried at most once or twice

If the kernel refuses to delete the namespace after the app has gone, or at the 30 s
backstop, the helper logs the failure and keeps the session. The Wi-Fi then
stays in the namespace, and a new session is refused with `already_active`. What tries
again: the 30 s backstop, if the sign-in window was still open when the app went; quitting
the app, if it is still running; or restarting the helper. If that fails too, follow
[If the session wedges](PHYSICAL_CARD_TEST.md#if-the-session-wedges). Found by reading
the code; no such failure has been observed.

### Open — some desktop sessions are missing from the audit log or logged with zero counts

Found by reading the code:

- Closing the main window while a page is open without the helper skips the audit
  write. Only Dismiss, the time limit and errors reach `SessionController.close`.
- The isolated window writes its counts only when it exits. At the 10-minute limit
  it is still running, so the entry is written with zeros.
- With the Flatpak, the helper's window and the app probably use different
  `XDG_RUNTIME_DIR` paths, which would also give zeros. This is untested.
- With the helper, closing the window normally is logged as `portal_completed` even if
  sign-in did not succeed. Without the helper, `portal_completed` is never written.
- `portal_domain` can include a user name and password embedded in the portal's URL.

### Open — the desktop VPN warning appears only after the sign-in page closes

When the page opens without isolation and a VPN is detected, `show_vpn_warning` reveals
a banner on the main window, and the same call replaces that window's content with the
page. The user sees the warning only afterwards. Found by reading `window.py`.

### Open — Android sign-ins started inside the app can be lost if the app is closed

In version 1.2.2 and earlier, closing the app while a page is open writes no audit entry.
`MainViewModel.onCleared` now ends the session and writes one, but this has not been
checked on a device. An entry is still lost if Android kills the process, which swiping
the app away can cause; keeping the open session on disk would close that gap.

The 10-minute timer of these sign-ins is a coroutine delay, which stops while the phone
sleeps. Sign-ins opened from the notification count that time.

### Open — the desktop helper exposes the portal URL on the local machine

The helper passes the portal URL to the sign-in window as a command-line
argument, and portal URLs can contain a session token or the client's MAC
address. The URL therefore reaches the system journal, both in systemd's start
message and in the `_CMDLINE` field of every line the runner logs. Other local
users can also read it with `systemctl show` while the window is open.

A fixed `systemd-run --description=` cleans only the start message. A full fix
has to stop passing the URL as an argument. A test for it needs a runner that
logs a line, and has to search `journalctl -o json`, because `-o cat` hides
`_CMDLINE`. (#257)

### Open — desktop MAC privacy Stage 2 (in-memory NM MAC pin) is built but unwired

The safe half of Stage 2 exists in `desktop/gatepath/`: `mac_pin_policy`,
`mac_pin_journal`, `nm_profile_pin` and `nm_gio_transport`, `mac_pin_recovery`,
`mac_pin_session`, and `app_settings` (`mac_pin_enabled` defaults to False).
`tests/test_mac_pin_unreachable.py` makes sure nothing in the app or UI can
reach it. The only evidence is fake-NM unit tests and a GLib-variant
round-trip. **It is unverified on real NetworkManager and on real hardware.**
Design: `docs/superpowers/plans/2026-12-04-desktop-mac-privacy.md`, Stage 2.

Gates before any code path may call it:

1. An unprivileged hwsim crash matrix: kill the app at each step (after the
   journal write, after the pin, after launch, during the handoff). Recovery
   on the next start must leave no pin behind, and the on-disk profile file
   must stay byte-identical.
2. Physical cards: iwlwifi, one Atheros and one MediaTek or Realtek, on the
   oldest supported NetworkManager, with zero leftover pins after each run.
3. One real portal that binds sign-in to the MAC must survive the handoff with
   a `random` profile.
4. Confirm on a real NetworkManager the semantics we are relying on but have
   NOT seen documented:
   - whether an in-memory `Update2` (`IN_MEMORY | NO_REAPPLY`) on the active
     profile causes a reassociation;
   - what happens to an in-memory change when NetworkManager restarts;
   - whether the revert procedure (re-send the full settings with
     `assigned-mac-address` restored or removed) is accepted for every open
     profile shape;
   - the polkit action and default that apply to a user session calling
     `Update2` on a system profile;
   - whether the `NO_REAPPLY` flag (which only stops zone and metered reapply)
     keeps the live link untouched when the MAC setting changes in memory;
   - the in-flight `Update2` race: whether, and for how long, an `Update2`
     whose client call timed out (5 s) can still be applied later. The design
     treats such a pin as **possibly pinned**, never "never pinned", and keeps
     reverting it (bounded retries, then startup recovery); real NM timing
     decides whether the retries are enough;
   - that an in-memory `Update2` sets the profile's `Unsaved` flag (`Flags`
     bit `0x1`). Disk-save detection rests on this assumption. If NM does not
     set it, every revert would look like "saved to disk". The code no longer
     claims that: `pin()` records whether the flag was seen after our own
     pin, and without that a revert returns `UNSAVED_FLAG_UNRELIABLE`
     (no write, entry kept) instead of `PIN_PERSISTED`. `pin()` compares
     Unsaved before and after its own write, and re-reads once after a short
     pause. **This is the verification gate.** If real NM never sets Unsaved
     on an `IN_MEMORY` update, EVERY pin ends the same way: each revert
     reports `UNSAVED_FLAG_UNRELIABLE`, the session stops after two in a row
     and emits `WARN_PIN_MAY_PERSIST` ("pin possibly still active until
     reboot"), recovery keeps the entry (`FLAG_UNRELIABLE`) until the next
     boot, and the profile cannot be pinned again until then. Stage 2 must
     stay unwired until this is confirmed.
5. Before wiring, the portal's transient unit must not be able to write
   `~/.config/gatepath` or `~/.local/state/gatepath`: a compromised portal
   process could turn the setting on or plant journal entries. **Partly done:**
   the unit's filesystem is read-only apart from a few exceptions
   (`portal_confinement.rs`), so it cannot write them directly. Still open,
   because it runs as the user: it can get them written through the session
   bus (`systemd --user`), another process's `/proc/<pid>/root`, or a unit
   drop-in left in `/run/user/<uid>/systemd/user`. It can also hold the
   journal's locks (gate 6), since `flock` needs only a readable file.
6. **Built, unwired (#249):** `flock`s guard every journal read-modify-write and
   each pin's lifetime, and recovery skips entries whose lock is held. Tested
   between processes, not in the running app. Without them two Gatepath instances of the same
   user (two logins on separate session buses) share the journal, and one
   instance's startup recovery would revert the other's live pin.
7. The NM calls block (5 s timeout each, about ten per read); the wiring must
   run them in a worker thread with an overall time bound, never on the GTK
   main loop.

How long a leftover pin lasts: an in-memory pin lasts until the next
successful revert, the next app start (journal recovery runs only then), or a
reboot. A pin that another tool SAVED TO DISK during the pin window survives
reboots until the user resets the profile; Gatepath reports it
(`PIN_PERSISTED` / `WARN_SAVED_TO_DISK`) and never edits disk. Turning the
setting off does NOT remove a pin that is already in place.

BEFORE-WIRING checklist (all required before any code path may call Stage 2):

- Never save a partial journal after a read problem: use `record_pin`
  before a pin (anything but `OK` means no pin) and `recover_from_file` for
  recovery (it writes back only a clean read).
- Refuse to pin a profile that already has a journal entry: feed
  `profile_journaled` into `decide_pin` (it has no default) and map
  `record_pin` through `journal_event`. `Journal.with_entry` also refuses,
  so an older pin that may still land is never left unrecorded.
- Show "journal unreadable" and "journal full" (`WARN_JOURNAL`, and
  `record_pin`'s path) to the user, with the reset: `reset_journal` moves
  the file aside to `<name>.bad-<stamp>` and never deletes it. The pin path
  keeps refusing until the reset.
- Show `WARN_DIRECTORY_NOT_PRIVATE` (the directory and its mode, from
  `record_pin` or `recover_from_file`'s `blocked`) WITHOUT the reset advice:
  the fix is the directory mode. Group write is accepted only for the
  user's own private group (Debian/Ubuntu umask 002); a shared group or
  world write is refused.
- Show `WARN_PROFILE_HAS_ENTRY` and `WARN_PIN_MAY_PERSIST` to the user;
  neither is silent.
- Re-run recovery after the 10-minute `KEPT_PENDING` window and for
  entries the session ABANDONED, not only at app start. Today recovery runs
  only at app start; until this is wired, a pending or abandoned entry waits
  for the next start (or is dropped at the next boot).
- Pass the same `PinClock` (`SYSTEM_CLOCK`, `CLOCK_BOOTTIME`) to the
  session (`step_at`) and to recovery.
- Keep `Gio.DBusCallFlags.NONE` on every NM call; never
  `ALLOW_INTERACTIVE_AUTHORIZATION` (no polkit prompts from a background
  pin).
- Never put an exception object itself in a log line: log its type and the
  D-Bus error name only (`log_nm_error`); messages can echo profile contents.
- Run all NM work in one serial worker thread with an overall time
  limit, never on the GTK main loop.
- Re-check the opt-in setting immediately before each pin, and revert live
  pins when the setting is turned off.
- Confirm on real NetworkManager that an `Update2` sent without secrets
  keeps the stored secrets (only open profiles are pinned today, but a
  profile can gain secrets between the read and the write).
- The portal's transient unit must not be able to write the app's config or
  state directories (gate 5).
- Never log a `PinSource`, journal entry or recovery result beyond the
  status enums (their reprs already hide the MAC, UUID and boot id).
- Confirm the D-Bus error names treated as definite rejections
  (`NMRejected`) against a real polkit denial.

### Known limitation — the desktop helper supports open captive networks

`connectivity.rs` re-associates **open** SSIDs only (`key_mgmt=NONE`), which is
the overwhelming captive-portal case. Secured captive networks (WPA2-PSK or
enterprise EAP) need the PSK/credentials lifted out of NetworkManager's secret
store before `wpa_supplicant` can re-associate inside the netns — a separate,
security-sensitive piece of work. `WifiSecurity::Psk` is modelled but
`bring_up` returns `ConnectivityError::Unsupported` rather than silently
producing a session that can never associate.

### Known limitation — desktop DoH-forwarder detection is intentionally not implemented

Desktop diagnostics detect strict systemd-resolved **DNS-over-TLS**
(`PrivateDnsBlocking`) by reading the `org.freedesktop.resolve1`
`Manager.DNSOverTLS` D-Bus property — cheap and reliable, and reachable inside
the Flatpak sandbox. The **DNS-over-HTTPS** analogue has **no equivalent signal**
and is deliberately left undetected on desktop:

- **systemd-resolved is DoT-only.** There is no `DNSOverHTTPS` property or method
  on the `resolve1` interface; native DoH in resolved is an open, unimplemented
  request (systemd #8639 / #42399). A DoH user runs a *separate* local forwarder
  (cloudflared, dnscrypt-proxy, AdGuardHome, …) that resolved isn't even aware of.
- **Local DoH forwarders expose no standard D-Bus interface** to query, and there
  is **no xdg-desktop-portal for DNS/resolver config** (ProxyResolver is
  HTTP/SOCKS only; NetworkMonitor exposes connectivity booleans, not resolver
  config).
- The only host-access paths that would surface a DoH signal are
  **sandbox-escape-tier** (`--talk-name=org.freedesktop.Flatpak` host-spawn, i.e.
  arbitrary host command execution) or brittle, proxy-specific config-file reads
  that reveal *config presence*, not active DoH use. Both are disproportionate
  sandbox-weakening for a best-effort, false-positive-prone heuristic, and
  directly contradict this app's minimal-host-access security posture.

So the cross-platform cause vocabulary keeps `PrivateDnsBlocking` shared (desktop
covers the DoT case), and the DoH case is a **documented desktop gap** rather
than a fuzzy probe. (Investigated 2026-07-22; conclusion: defer.) A possible
future, in-sandbox angle unrelated to DoH: the NetworkMonitor portal's
`captive-portal` connectivity enum value.

---

## Resolved

### Resolved 2026-12-23 — The helper's automatic cleanup hung and left the computer without Wi-Fi

In version 1.2.2 and earlier, the 30 s backstop (`backstop.rs`) and the watch for the
app leaving the bus (`name_watch.rs`) ran their cleanup while holding a lock that the
cleanup also takes. The helper hung with the Wi-Fi still in the namespace: after a
crash of the app, or when the second administrator prompt was cancelled or answered
more than 30 s after the window closed. The unit tests used fakes that hid it.
`teardown_tests.rs` now covers these paths with the real timer and the real watcher on a
private bus. They still use fake kernel operations; not confirmed on a real card.

### Resolved 2026-12-23 — Desktop VPN offers appeared before helper reachability was verified

The offer now appears only if the bus daemon says the helper is running or can be
started. Covered by unit tests, not by a run against a real VPN client. (#250)

### Resolved — Desktop diagnostics did not redact desktop app audit fields

The collector's `--redact` mode parses each audit record as JSON, covering
both the desktop app and helper formats. Review the bundle's system captures
and hostname before sharing. [Support bundle privacy](TROUBLESHOOTING.md#privacy)

### BLOCKER-DESK-004 (RESOLVED 2026-07-07) — NM `Ip4Connectivity` wire-contract now covered outside the privileged harness

**Files:** `desktop/gatepath/portal_monitor.py`,
`desktop/tests/test_nm_property_contract.py` (new),
`desktop/tests/test_nm_dbusmock_connectivity.py` (new),
`.github/workflows/desktop.yml`.

**What this closed:** `network_manager.rs` (the Rust helper) has always read
the correct `Ip4Connectivity` property, but `portal_monitor.py` (the Python
desktop client) was reading the bare `Connectivity` property, which does not
exist on NetworkManager >=1.16 (`org.freedesktop.DBus.Error.InvalidArgs` on a
real bus). This is exactly the class of regression this entry used to warn
about — it shipped because the only two things that read this property were
the privileged `tests/e2e-hwsim/` harness (can't run in CI) and
`test_captive_interface_lookup.py`, which only pinned a hand-rolled fake and
never touched the real property name. Fixed: `portal_monitor.py` now reads
`Ip4Connectivity`, matching the Rust side.

**Resolution:** two new test layers, neither needing netns/kernel-module
privilege:
- `test_nm_property_contract.py` — dependency-free (`sys.modules`-injected
  fake `dasbus.connection`), runs everywhere pytest does; verified to fail
  (RED) against the pre-fix `device.Connectivity` read and pass (GREEN)
  against `device.Ip4Connectivity`.
- `test_nm_dbusmock_connectivity.py` — `python-dbusmock`-backed integration
  test per the original fix plan: stands up a fake NetworkManager on a
  private system bus (`DBusTestCase.start_system_bus()`, no root) and
  exercises `NMCaptiveInterfaceLookup` against it directly. Skips (not
  fails) when `python-dbusmock`/`dasbus`/`dbus-daemon` aren't present;
  `.github/workflows/desktop.yml`'s `pytest` job now installs all three so
  it runs for real in CI.

The Rust helper's NetworkManager reads have a nonprivileged wire test too
(`tests/nm_wire/`, python-dbusmock, run in CI, #252). The manual
`desktop-hwsim.yml` workflow also runs live D-Bus checks for device lookup
and the active AP security properties (#217).

### BLOCKER-DESK-003 (RESOLVED 2026-06-06) — Privileged exec paths validated on `mac80211_hwsim`

**Files:** `desktop/gatepath-netns-helper/src/netns.rs`
(`LinuxNetnsOps::move_interface` → `iw`), `src/connectivity.rs`
(`LinuxNetnsConnectivity` → `wpa_supplicant` + DHCP client).

**Resolution:** The `tests/e2e-hwsim/` harness drives the **real** privileged
helper against a `mac80211_hwsim` virtual radio — the real kernel Wi-Fi stack
(nl80211/cfg80211): PHY move into a throwaway `gatepath` netns → in-netns
`wpa_supplicant` re-association → DHCP → portal WebView runner → teardown.
The no-leak invariant is asserted: a trusted-net sentinel is **UNREACHABLE**
from inside the netns while the captive portal IS reachable. Green and
reproducible (3/3) on real hardware (Bazzite). See `tests/e2e-hwsim/README.md`.

**Remaining confirmation items** (not blockers; de-risked, not eliminated):

Physical-card run checklist (#45): [`PHYSICAL_CARD_TEST.md`](PHYSICAL_CARD_TEST.md).

- [ ] `iw phy <phyN> set netns name gatepath` accepted by physical-card `iw`
      version (older `iw` may only support `set netns <pid>`).
- [ ] Wireless netdev keeps its name after PHY move on real firmware (no udev
      rename inside the bare netns).
- [ ] DHCP completes on a real open captive AP (one-shot client exits 0).
- [ ] systemd hardening compatible with in-netns children on physical hardware
      (`AF_PACKET` present, `IPAddressDeny` not blocking DHCP).
- [ ] **DESK-003 C4 transient WebView unit**: `systemd-run` joins the netns via
      `NetworkNamespacePath=`, drops to caller via `--uid`, WebKit JIT runs under
      `MemoryDenyWriteExecute=no` on that unit while the helper keeps W^X.
- [ ] **DESK-004 display-env plumbing**: WebView connects to Wayland/X socket
      and renders from inside the netns on real hardware.
- [ ] Teardown leaves no stray privileged processes on physical hardware.
- [ ] **MAC carry-through on physical hardware.** The `tests/e2e-hwsim/`
      `--mac-policy` matrix was run on 2026-12-04 at commit `1da3d14` on a
      bare-metal Bazzite host (kernel 7.3.5, NetworkManager 1.58.1,
      `mac80211_hwsim` virtual radios, static DHCP shim). All five profiles
      (`default`, `preserve`, `stable`, `permanent`, `random`) passed with
      rc=0: the netns MAC and the post-handoff MAC equalled the pre-move MAC
      for the first four, the AP saw one identity for the whole session, and NM
      re-activated the device without the harness's `nmcli connection up`
      assist. In every profile `recorded_policy_matches_profile` held. Its exact
      scope: `record_policy.py` called `NMDeviceMacSource.cloned_mac_policy`
      once, BEFORE SetupCaptive, with the device activated, as root on the
      system bus, and it returned exactly the configured policy
      (unset/`preserve`/`stable`/`permanent`/`random`). It does not prove the
      app's post-teardown read, nor that the policy was unchanged at that later
      point. For `random` the post-handoff reconnect picked a new MAC, and the
      app's `evaluate_handoff` decision function returned `should_warn=True`
      only for `random` (`handoff_warning`; the other four showed
      `no_handoff_warning`), fed MACs the HARNESS read (sysfs / `nm_hwaddr`)
      plus the recorded policy. The GTK banner, the `window.py` wiring, and the
      app's own `hw_address` read / `take_snapshot` timing were not exercised.
      **Limits of that evidence:** virtual radios only, one NM version (1.58.1,
      not the oldest supported), and the harness reads NM as root whereas the
      app is expected to read as the user session (not exercised by the
      harness), so `connection.permissions`-restricted profiles are not
      covered. **Still
      open:** no physical Wi-Fi card has been checked. hwsim is a virtual
      driver, so it cannot show real drivers that refuse or rewrite an address
      around a PHY move (iwlwifi, Atheros, MediaTek/Realtek). That physical-card
      run is the Stage 2 gate.
- [ ] **`mac_addr=0` in the in-netns supplicant config** is explicit
      documentation of wpa_supplicant's default ("0 = use permanent MAC
      address"; confirmed only from the shipped sample config) and probably
      inert; no behaviour is claimed for it. In the 2026-12-04 hwsim runs with
      `stable` and `random` profiles the post-DHCP re-read found no rewrite,
      which is the expected result on a virtual driver and says nothing about
      real drivers. Confirm on physical hardware.
- [x] `cargo audit` runs in CI — done.
- [x] Detect captive network's security from NetworkManager — done.
- [x] Move connectivity teardown out from under the `active` lock — done.
- [x] Restore `MemoryDenyWriteExecute` on the helper proper — implemented
      (DESK-003 C4); exec-path confirmed by hwsim harness.

**Known limitation — non-UTF-8 SSIDs:** `active_ssid` returns a lossy UTF-8
`String`; plumb raw `Vec<u8>` end-to-end if a real captive network with a
non-UTF-8 SSID is encountered (rare).

### BLOCKER-DESK-001 (RESOLVED 2026-06-01) — Wi-Fi PHY now moved with `iw`

**File:** `desktop/gatepath-netns-helper/src/netns.rs` (`LinuxNetnsOps::move_interface`)

`move_interface` no longer uses the netdev-only `ip link set dev <iface> netns`
form the wireless stack rejects with `-EOPNOTSUPP`. It now resolves the owning
PHY for the validated interface from sysfs
(`/sys/class/net/<iface>/phy80211/name`) and moves the **whole PHY** with
`iw phy <phyN> set netns name <name>` (the `nl80211`
`NL80211_CMD_SET_WIPHY_NETNS` operation). The interface name's restricted
charset (`[A-Za-z0-9_-]`, enforced by `validation`) keeps the sysfs lookup
injection-safe. The exact `iw` argv is pinned by `phy_move_uses_iw_whole_phy_form_not_ip_link`
so it can't regress. End-to-end exec is tracked by BLOCKER-DESK-003.

### BLOCKER-DESK-002 (RESOLVED 2026-06-01) — connectivity re-established in the netns

**Files:** `desktop/gatepath-netns-helper/src/connectivity.rs` (new),
`src/service.rs` (setup/teardown wiring), `src/network_manager.rs`
(`active_ssid`).

The new `connectivity` module brings the link up, runs `wpa_supplicant` to
re-associate to the captive SSID, and runs a DHCP client — all inside the
gatepath netns, behind the `NetnsConnectivity` trait. The SSID is captured from
NetworkManager **before** the PHY moves (after the move NM can't see the
device). The live session is stored by the orchestrator and dropped — which
stops `wpa_supplicant`/DHCP — **before** `destroy_netns` on every teardown path
(explicit, sender-disconnect, backstop). This adds `iw`, `wpa_supplicant`, and a
DHCP client to the helper's runtime dependency set (see
[`DESKTOP_NETNS_DEPLOYMENT.md`](DESKTOP_NETNS_DEPLOYMENT.md)). Open-networks-only
and on-hardware validation remain (see Open, above).

---

## Resolved (earlier)

### KNOWN-AND-001 (RESOLVED 2026-05-17) — `BindWatchdog` lifecycle delivery is JVM-tested

`BindWatchdog` was extracted from `GatepathApplication.kt` into its own
file (`android/app/src/main/java/com/ventouxlabs/gatepath/BindWatchdog.kt`) so
the JVM runner can compile it without the Android `Application` + Hilt
deps. `run-jvm-tests.sh` now downloads
`androidx.lifecycle:lifecycle-common-jvm:2.8.7`,
`lifecycle-runtime-jvm:2.8.7`, and the transitive
`androidx.arch.core:core-common:2.2.0` from
`https://dl.google.com/dl/android/maven2/`.

`BindWatchdogTest.kt` walks a `LifecycleRegistry` (constructed via
`createUnsafe` to skip the main-thread assertion) through the documented
scenarios:

- `ON_RESUME → ON_PAUSE → ON_RESUME` (no `ON_STOP`) — lambda must NOT fire.
- Full cycle ending in `ON_STOP` — lambda must fire exactly once.
- Three back-to-back foreground/background cycles — lambda fires once per
  `ON_STOP`.

All three pass via `./gradlew :app:testDebugUnitTest`.

---

### BLOCKER-AND-001 (RESOLVED 2026-05-05) — `kotlinc` was not on PATH

The Android JVM unit tests are written against pure-Kotlin business logic and require
`kotlinc` (not the Android SDK) to compile. They are now executed by
`android/run-jvm-tests.sh`. The current driver requires `kotlinc` on `PATH`
(it does not download the compiler), downloads its pinned dependency JARs and
wires the bundled `kotlinx-serialization-compiler-plugin.jar` so `@Serializable`
data classes generate their serializers at compile time. Its standalone pins
are separate from the Gradle version catalog; use Gradle for the full current suite.

**Result:** 35/35 JVM unit tests pass locally
(`PortalProbeTest`, `SessionStateTest`, `AuditLogTest`, `BlockedDomainsTest`).

**Still requires the Android SDK:** `./gradlew :app:assembleDebug` produces the APK.
That step is run in CI (`.github/workflows/android.yml`), not locally.
