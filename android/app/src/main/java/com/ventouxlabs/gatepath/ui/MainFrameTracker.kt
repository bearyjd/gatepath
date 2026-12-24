package com.ventouxlabs.gatepath.ui

import java.net.URI

/**
 * Tells a refused certificate on the page itself from one on something the
 * page embeds. `onReceivedSslError` reports both and does not say which, and
 * only the first leaves the user with nothing to look at.
 *
 * An error belongs to the page when its origin is that of the latest main-frame
 * URL seen, or when no page is showing: a redirect hop that no callback reported
 * must not end in a silent blank screen. While a page is showing, such a hop
 * leaves that page in place and is only logged: the page keeps fetching during a
 * navigation, and one that ends in a 204 or a download never starts a new page,
 * so an error elsewhere is more likely to be the page's own image or beacon.
 *
 * Any thread: the request interceptor runs on a WebView background thread.
 */
class MainFrameTracker {
    private var origin: String? = null
    private var pageShowing = false

    /** A main-frame load or redirect hop is about to go out. */
    @Synchronized
    fun requested(url: String?) {
        origin = originOf(url)
    }

    /** A page started. One without an origin is a blank: nothing is showing. */
    @Synchronized
    fun started(url: String?) {
        origin = originOf(url)
        pageShowing = origin != null
    }

    @Synchronized
    fun isMainFrame(url: String?): Boolean =
        !pageShowing || originOf(url).let { it != null && it == origin }

    private fun originOf(url: String?): String? {
        val uri = runCatching { URI(url.orEmpty().substringBefore('?').substringBefore('#')) }.getOrNull()
        val scheme = uri?.scheme?.lowercase() ?: return null
        val host = uri.host?.lowercase() ?: return null
        val port = if (uri.port != -1) uri.port else if (scheme == "https") 443 else 80
        return "$scheme://$host:$port"
    }
}
