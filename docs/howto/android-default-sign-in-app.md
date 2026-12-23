# Make Gatepath your default sign-in app (Android)

**Goal:** when a Wi-Fi network needs sign-in, Android opens Gatepath straight
away, with no chooser (this is the expected result; see "What was tested"). It is
reversible, but read the warning below first.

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
- **What happens on the networks Gatepath refuses.** Five of its messages end
  by suggesting "the system notification", **which no longer works once the stock
  handler is disabled**. By their on-screen text:
  1. "Your VPN is carrying Gatepath's traffic. Exclude Gatepath in ... to sign in
     here, or use the system notification." (button: **Open VPN app**)
  2. "Your VPN's kill switch is blocking Gatepath. Exclude Gatepath in .... If
     that is not enough, turn off "Block connections without VPN", sign in, then turn
     it back on. Or use the system notification."
  3. "Private DNS is strict, so ... cannot be resolved on this Wi-Fi. Set Private
     DNS to Automatic for this sign-in, or use the system notification."
     (button: **Open network settings**, which opens Android's network settings,
     Network & internet on most phones, not the Private DNS page itself)
  4. "Gatepath could not work out what this network is doing, and a VPN is
     active. Exclude Gatepath in ... and try again, or use the system
     notification." (button: **Open VPN app**)
  5. The load-error page "Gatepath could not confine ... to the Wi-Fi network,
     most likely because a VPN is blocking the connection. Exclude Gatepath in
     your VPN app, or use the system "Sign in to network" notification". It has
     no button.

  None of these can re-enable the stock handler. Fix what the message names
  (exclude Gatepath in the VPN app, turn off "Block connections without VPN"
  while you sign in, or set Private DNS to Automatic), or
  re-enable Captive Portal Login (step 4) and sign in with the system handler
  for that network.
- **You end up with no handler at all if** Gatepath is uninstalled, crashes on
  start, fails an update, or its signing key changes, until you re-enable the
  stock handler. Both routes affect the current user only (`--user 0` for adb);
  a work profile or another user keeps its own handler.

## Steps (Settings)

1. Open **Settings → Apps → See all apps**.
2. Show system apps (the ⋮ menu or the filter at the top).
3. Open **Captive Portal Login** and tap **Disable**, then confirm.

   ![App info for Captive Portal Login, with the Disable button](images/android-captive-portal-login-enabled.png)

4. **To undo it,** open the same screen and tap **Enable**.

   ![The same screen after disabling, now showing Enable](images/android-captive-portal-login-disabled.png)

The next time a network needs sign-in, Gatepath should open directly. This was
not run end to end on a live portal in the disabled state (see below); the
evidence is that `query-activities` lists Gatepath as the only handler.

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
- Not tested: a live portal sign-in with the stock handler disabled, by either
  route (so "opens directly" is the expected behaviour, not an observed one),
  and the confirm dialog after tapping Disable was not captured. After disabling by adb,
  `query-activities` showed Gatepath as the only handler, the same as after the
  Settings route, but the two routes were not compared further.
