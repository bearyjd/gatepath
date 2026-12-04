# Make Gatepath your default sign-in app (Android)

**Goal:** when a Wi-Fi network needs sign-in, Android opens Gatepath straight
away, with no chooser.

**Why it isn't a normal setting:** Android shows a chooser listing the system's
**Captive Portal Login** and Gatepath. The "Just once / Always" buttons apply to
the system handler on top. Gatepath sits under "Use a different app" and only
opens once per tap. There is no Android setting for a default captive-portal
app, and an app can't set itself as one. The way around it is to turn the stock
handler off, so Gatepath is the only app that can handle sign-in. It is
reversible.

## Before you start

- Install Gatepath and, if you use a VPN, **exclude Gatepath in the VPN app's
  split-tunnelling** (see [`SECURITY_MODEL.md`](../SECURITY_MODEL.md)). With the
  stock handler off, a covering VPN (Gatepath reports **Tunnelled**) or strict
  Private DNS (**DnsStrict**) gets Gatepath's "can't open this safely" card and
  nothing else.
- Know how to turn it back on (step 4). If Gatepath is ever uninstalled, nothing
  handles the "Sign in to network" notification until you do.

## Steps (Settings)

1. Open **Settings → Apps → See all apps**.
2. Show system apps (the ⋮ menu or the filter at the top).
3. Open **Captive Portal Login** and tap **Disable**, then confirm.

   ![App info for Captive Portal Login, with the Disable button](images/android-captive-portal-login-enabled.png)

4. **To undo it,** open the same screen and tap **Enable**.

   ![The same screen after disabling, now showing Enable](images/android-captive-portal-login-disabled.png)

The next time a network needs sign-in, Gatepath opens directly.

## Steps (adb, no menus)

```sh
adb shell pm disable-user --user 0 com.android.captiveportallogin
adb shell pm enable com.android.captiveportallogin      # undo
```

Check it:

```sh
adb shell cmd package query-activities --brief -a android.net.conn.CAPTIVE_PORTAL
```

After disabling, only `com.ventouxlabs.gatepath/.CaptivePortalActivity` should
be listed; after enabling, `com.android.captiveportallogin` is listed too.
`adb shell pm list packages -d` shows disabled packages. No root is needed.

## What was tested

- Pixel 10 Pro Fold, Android 17: Captive Portal Login is a plain system app
  (`/system/app/CaptivePortalLogin`). Both the Settings route and the adb
  commands worked, and the two screenshots above are from that device.
- Other devices and Android versions: the Disable button may be greyed out if
  the app is a protected or updatable module. Use the adb command, or keep
  choosing Gatepath in the chooser each time.
- Not tested: a live portal sign-in in the adb-disabled state. Its package state
  is identical to the Settings route.
