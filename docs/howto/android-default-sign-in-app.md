# Make Gatepath your default sign-in app (Android)

**Goal:** when a Wi-Fi network needs sign-in, Android opens Gatepath straight
away, with no chooser. It is reversible, but read the warning below first.

**Why it isn't a normal setting:** Android shows a chooser listing the system's
**Captive Portal Login** and Gatepath. The "Just once / Always" buttons apply to
the system handler on top. Gatepath sits under "Use a different app" and only
opens once per tap. There is no Android setting for a default captive-portal
app, and an app can't set itself as one. The way around it is to turn the stock
handler off, so Gatepath is the only app that can handle sign-in.

> **Warning: read this first.** With the stock handler off, Gatepath is the
> *only* thing that can handle sign-in, and it deliberately refuses some
> networks. On those networks you cannot sign in at all until you turn the
> stock handler back on (the undo steps are below, and they work even if Gatepath
> is gone). Keep a way to run them: Settings, or a computer with adb.

## Before you start

- Install Gatepath and, if you use a VPN, **exclude Gatepath in the VPN app's
  split-tunnelling** (see [`SECURITY_MODEL.md`](../SECURITY_MODEL.md)).
- **What happens on the networks Gatepath refuses.** If a VPN covers Gatepath,
  its card says it can't sign in safely and offers **Open VPN app**. If strict
  Private DNS blocks the portal's hostname, the card offers **Open network
  settings**. Both cards also say "or use the system notification", **which no
  longer works once the stock handler is disabled.** Neither card can re-enable
  it. Fix the VPN or DNS setting the card names, or re-enable Captive Portal
  Login (step 4) and sign in with the system handler for that network.
- **You end up with no handler at all if** Gatepath is uninstalled, crashes on
  start, fails an update, or its signing key changes, until you re-enable the
  stock handler. `--user 0` (adb) affects the main user only; a work profile or
  another user keeps its own handler.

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
`adb shell pm list packages -d` shows disabled packages. **Always run this check:**
on some builds `pm disable-user` can fail or do nothing, and this is how you
find out. It needed no root on the tested phone; other builds may refuse.

## What was tested

- Pixel 10 Pro Fold, Android 17: Captive Portal Login is a plain system app
  (`/system/app/CaptivePortalLogin`). Both the Settings route and the adb
  commands worked, and the two screenshots above are from that device.
- Other devices and Android versions: the Disable button may be greyed out if
  the app is a protected or updatable module. Use the adb command, or keep
  choosing Gatepath in the chooser each time.
- Not tested: a live portal sign-in in the adb-disabled state, and the confirm
  dialog after tapping Disable was not captured. After disabling by adb,
  `query-activities` showed Gatepath as the only handler, the same as after the
  Settings route, but the two routes were not compared further.
