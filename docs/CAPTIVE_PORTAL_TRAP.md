# Android captive-portal three-authority trap

Moved verbatim from CLAUDE.md.

## The Android captive-portal three-authority trap

If you are touching `tests/e2e-android/`, `CaptivePortalMonitor`,
`PortalProbe`, or `mockportal/server.py`, read
`tests/e2e-android/HARNESS_NOTES.md` in full before changing anything — it
took roughly a dozen CI rounds to pin down and is easy to accidentally undo.
Condensed:

1. **The system "Sign in to network" notification cannot be driven on a
   headless emulator.** It's auto-grouped/collapsed, UIAutomator reports the
   row `clickable=false`, and brute-forcing taps **ANRs SystemUI**. The
   harness dispatches via a `BuildConfig.DEBUG`-only intent instead
   (`am start -n com.ventouxlabs.gatepath/.MainActivity --es
   gatepath.debug.portal_url <url>`), which is release-stripped and only
   available because CI builds `assembleDebug`.
2. **Three independent components must all agree the mock is captive, or the
   flow silently short-circuits:** the OS's
   `Settings.Global.captive_portal_http_url`, Gatepath's **own** probe
   (`PortalProbe.CONNECTIVITY_CHECK_URL` is hardcoded to gstatic in release —
   debug builds resolve the system setting instead so the emulator's real NAT
   internet doesn't make Gatepath's own probe declare "validated, no portal"
   before the WebView loads), and the mock's login-gated
   `/generate_204` (must flip to 204 on `POST /login`, not on a probe
   counter alone, or a network held captive via `PORTAL_COMPLETE_AFTER=1000`
   has no path to validation).
3. **logcat gets buried by boot spam.** Run `logcat -G 8M; logcat -c` before
   looking for app log lines — a `-t N` tail window can contain zero app
   lines even seconds after boot.
4. **The audit file is `files/audit.jsonl`**, not `audit_log.jsonl` (that's
   only the host-side artifact name after `adb run-as cat`).
5. **Never `svc wifi` cycle to force validation** — a fresh network validates
   as "never captive" and the `NetworkValidated` → `portal_completed` audit
   never fires. Use `cmd connectivity reevaluate <wifi-netid>` on the same
   network instead.
