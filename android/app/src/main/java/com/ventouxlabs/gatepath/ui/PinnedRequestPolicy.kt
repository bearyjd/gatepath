package com.ventouxlabs.gatepath.ui

/**
 * Pure, JVM-testable decision for `GatepathWebView.shouldInterceptRequest`:
 * may this request go out, given whether the Wi-Fi pin is held?
 *
 * Gating `loadUrl` alone does not stop a page that is already loaded: its
 * fetch/XHR, form POSTs, sub-resources and in-page navigations go straight to
 * the network, and `WebView.pauseTimers` only stops timers and layout. While
 * the pin is not held (cleared by the background watchdog, a refused re-pin,
 * or a probe borrowing another network) those requests would follow whatever
 * route the process is on — a covering VPN, or cellular (issue #189). So every
 * request that reaches the interceptor while the pin is not held is refused,
 * and a missing or malformed URL fails closed.
 *
 * The one exception while unpinned is a blank page: exactly `about:blank`, or
 * the screen's own tagged blank ([BlankUrl]). The fail-closed path blanks the
 * page with it, and refusing that would leave the old page and its JavaScript
 * running. `data:`, `blob:` and `javascript:` URLs carry
 * page-supplied content and pass only while the pin is held.
 *
 * This is check-then-connect: Chromium opens the socket after the
 * interceptor returns, and redirect hops and WebSockets never reach it
 * individually. Service-worker fetches get the same decision through
 * `PinServiceWorkerClient`. See SECURITY_MODEL.md.
 */
object PinnedRequestPolicy {

    /** @param url the request's full URL, or null when it has none. */
    fun allows(pinHeld: Boolean, url: String?): Boolean = pinHeld || BlankUrl.isBlank(url)
}
