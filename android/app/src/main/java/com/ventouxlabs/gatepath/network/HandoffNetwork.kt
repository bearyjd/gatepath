package com.ventouxlabs.gatepath.network

/**
 * The network `CaptivePortalActivity` treats as the captive Wi-Fi.
 *
 * Android's sign-in intent carries it as `EXTRA_NETWORK` (always, on this
 * app's minSdk); without it, a [fallback] (the process binding, or the default
 * network) is considered instead. Either candidate is adopted only while
 * [isCaptiveWifi] holds for it: in production a Wi-Fi transport, no VPN
 * transport, and Android's own `NET_CAPABILITY_CAPTIVE_PORTAL`. The intent's
 * network is checked too: an intent naming cellular, a VPN or a validated
 * Wi-Fi is rejected outright, and never swapped for the fallback, since
 * adopting either as "the captive Wi-Fi" would pin the sign-in page to the
 * wrong network. Null means the activity finishes.
 *
 * Generic over [N] so it runs under `run-jvm-tests.sh` without the SDK.
 */
fun <N : Any> handoffNetwork(fromIntent: N?, fallback: N?, isCaptiveWifi: (N) -> Boolean): N? =
    if (fromIntent != null) fromIntent.takeIf(isCaptiveWifi) else fallback?.takeIf(isCaptiveWifi)
