# Gatepath Android

Captive-portal handler for Android. Isolates portal sign-in traffic to the
captive-portal network interface, **observes** tracker/analytics requests in
the portal WebView (counted in the audit log; allowed to load so captive
vendors' GA/GTM embeds don't break the Continue button), wipes cookies +
DOM storage + cache on session close, and writes an append-only audit log.

## Build prerequisites

| Dependency | Version | Notes |
|---|---|---|
| JDK | 21+ | Set `JAVA_HOME` |
| Android SDK | API 37.1 (compileSdk), target API 35 | Set `ANDROID_HOME` |
| Android Build Tools | Selected by AGP | Installed via SDK Manager |
| Gradle | 9.8.0 | Managed by the wrapper (`./gradlew`) |
| Kotlin compiler plugins | 2.4.20 | AGP 9.4.1 provides built-in Kotlin |

You do **not** need to install Gradle or Kotlin separately — the Gradle wrapper
downloads them on first run.

## Quick start

```bash
# Build debug APK
./gradlew assembleDebug

# Run unit tests (on JVM, no emulator)
./gradlew test

# Run instrumented tests (requires connected device or emulator)
./gradlew connectedAndroidTest
```

## JVM-only tests (no Android SDK)

A subset of tests covering pure-Kotlin business logic can run without the
Android SDK using `kotlinc` + JUnit:

```bash
./run-jvm-tests.sh
```

The script will:
1. Check for `kotlinc` on `PATH` (exits with a clear message if missing).
2. Download required JARs from Maven Central into `~/.cache/gatepath-test-jars/`.
3. Compile the JVM-compatible source subset + test sources.
4. Run tests via the JUnit Platform Console Launcher.

**Requires:** JDK 21, `kotlinc` 2.0.x, `python3` (for `PortalProbeTest`),
and internet access (first run only, to download JARs).

## Module layout

```
android/
├── build.gradle.kts          Top-level plugins block
├── settings.gradle.kts       Module graph + version catalog source
├── gradle.properties         JVM args, AndroidX flags
├── gradle/
│   ├── libs.versions.toml    Version catalog (Kotlin, AGP, Compose, Hilt)
│   └── wrapper/              Gradle 9.8.0 wrapper
├── gradlew / gradlew.bat     Wrapper scripts
├── run-jvm-tests.sh          JVM-only test driver
└── app/
    ├── build.gradle.kts      App 1.2.0: minSdk 29, targetSdk 35, compileSdk 37.1, R8 on release
    ├── proguard-rules.pro
    └── src/
        ├── main/
        │   ├── AndroidManifest.xml
        │   └── java/com/ventouxlabs/gatepath/
        │       ├── GatepathApplication.kt      @HiltAndroidApp, AuditLog.init()
        │       ├── MainActivity.kt             @AndroidEntryPoint, Compose root
        │       ├── MainViewModel.kt            Session orchestration, audit writes
        │       ├── CaptivePortalActivity.kt    System sign-in handoff; preserves fold/rotation page
        │       ├── di/AppModule.kt             Hilt bindings
        │       ├── network/
        │       │   ├── CaptivePortalMonitor.kt NetworkCallback → Flow<NetworkEvent>
        │       │   ├── PortalProbe.kt          HTTP probe (Network.openConnection)
        │       │   ├── VpnDetector.kt          Best-effort VPN/Tailscale detection
        │       │   └── BlockedDomains.kt       Tracker domain list (pure Kotlin)
        │       ├── session/
        │       │   ├── PortalSession.kt        Sealed state hierarchy
        │       │   ├── SessionIncidentState.kt Accepted attribution + terminal reset paths
        │       │   └── PortalSessionManager.kt Immutable state transitions
        │       ├── ui/
        │       │   ├── MainScreen.kt           Status / idle Composable
        │       │   ├── PortalScreen.kt         Full-screen portal Composable
        │       │   ├── GatepathWebView.kt      Hardened WebView Composable
        │       │   └── theme/Theme.kt          Material3 colour scheme
        │       ├── audit/
        │       │   ├── AuditEntry.kt           Serializable data class (schema v2)
        │       │   └── AuditLog.kt             Mutex-safe JSONL writer + singleton
        │       └── service/
        │           └── PortalMonitorService.kt Foreground service (connectedDevice)
        └── test/
            └── java/com/ventouxlabs/gatepath/
                ├── PortalProbeTest.kt      Integration test vs. real mockportal server
                ├── SessionStateTest.kt     State machine transition tests
                ├── AuditLogTest.kt         Schema round-trip + concurrent writes
                └── BlockedDomainsTest.kt   Tracker-domain matching tests
```

## Permissions

Exactly these permissions are declared, per the security model:

- `ACCESS_NETWORK_STATE`
- `CHANGE_NETWORK_STATE`
- `INTERNET`
- `FOREGROUND_SERVICE`
- `FOREGROUND_SERVICE_CONNECTED_DEVICE`
- `POST_NOTIFICATIONS`
- `ACCESS_WIFI_STATE`

## Making Gatepath your sign-in app

When a Wi-Fi network needs sign-in, Android shows a chooser listing the system's
**Captive Portal Login** and Gatepath. The "Just once / Always" buttons on that
sheet apply to the system handler at the top; Gatepath is listed under "Use a
different app" and is opened once per tap, with no "Always" option. Android has
no setting for choosing a default captive-portal app, and an app cannot set
itself as one.

To skip the chooser and always get Gatepath, turn off the stock handler, which
leaves Gatepath as the only app that can handle sign-in:

1. **Settings → Apps → See all apps**, then show system apps (menu ⋮ or filter).
2. Open **Captive Portal Login** and tap **Disable**.
3. To undo it, open the same screen and tap **Enable**.

Or from a computer with adb (no menus; works the same, and needs no root):

```sh
adb shell pm disable-user --user 0 com.android.captiveportallogin
adb shell pm enable com.android.captiveportallogin      # undo
```

Check the result: `adb shell cmd package query-activities --brief -a
android.net.conn.CAPTIVE_PORTAL` lists the apps that can handle sign-in. After
disabling it should list only `com.ventouxlabs.gatepath/.CaptivePortalActivity`;
after enabling, Captive Portal Login appears again too. `adb shell pm list
packages -d` shows disabled packages.

Things to know before you do this:

- Every captive network then goes to Gatepath, including the ones it will not
  open: a VPN that covers Gatepath (it reports **Tunnelled**) or strict Private
  DNS (**DnsStrict**). It shows its fail-closed card there. Exclude Gatepath in
  your VPN client's split-tunnelling first (see `docs/SECURITY_MODEL.md`).
- If Gatepath is uninstalled or removed, nothing handles the "Sign in to
  network" notification until you re-enable Captive Portal Login.
- Tested on a Pixel 10 Pro Fold (Android 17), where Captive Portal Login is a
  plain system app (`/system/app/CaptivePortalLogin`); both the Settings route
  and the adb commands above worked there. On other devices or Android versions the app may be a protected
  or updatable module and the button may be greyed out; use the adb command, or
  keep choosing Gatepath in the chooser each time.

## Security model

See [`docs/SECURITY_MODEL.md`](../docs/SECURITY_MODEL.md) for the full threat
model. Key Android guarantees:

- Captive `Network` probes and shared process-binding leases support portal
  isolation. Normal sign-in requires a classified `Confined` state; failed or
  unknown confinement presents recovery actions. A successful binding call
  alone is not treated as proof that portal traffic bypasses a VPN.
- System sign-in preserves its classification and WebView during
  fold/rotation changes. The sign-in page is asked to blank when its screen leaves
  view (requested before the background watchdog releases the Wi-Fi pin, not
  guaranteed committed: the navigation is asynchronous) and reloaded
  from the portal URL once the pin is held again on return (form state is
  lost); a stopped screen never acquires the pin or loads; a refused re-pin
  fails closed, and a probe briefly borrowing another network blanks the page
  (form state lost) and retries, at most 30 times. Service-worker fetches get
  the same pin check as page requests. The WebView client refreshes with the current portal
  host, including its host-specific TLS error policy.
- WebView: JS enabled (required for most portals), file/content access disabled,
  `databaseEnabled` off, form-data save off, cache mode `LOAD_NO_CACHE`. Cookies
  and DOM storage (`sessionStorage` / `localStorage`) are **enabled during
  sign-in** (captive vendors stash session nonces in them) and **wiped on
  session close** via `CookieManager.removeAllCookies` + `WebStorage.deleteAllData`
  + `clearCache` + `clearFormData` + `clearHistory`.
- Off-domain navigations: **observed and counted, allowed to load** — captive
  vendors POST sign-in forms to backend hosts different from the splash page;
  hard-refusing them broke real-world sign-ins.
- Tracker/analytics sub-requests: matched against `BlockedDomains` for the
  audit-log counter, **allowed to load** — captive splash pages embed GA/GTM
  whose `ReferenceError` on intercept breaks the Continue button.
- Session auto-closes after 10 minutes.
- Every session written to `filesDir/audit.jsonl` (app-private, not world-readable).

## Audit log

See [`docs/AUDIT_LOG_SCHEMA.md`](../docs/AUDIT_LOG_SCHEMA.md).
Written to `<filesDir>/audit.jsonl` — one JSON object per line, append-only.
