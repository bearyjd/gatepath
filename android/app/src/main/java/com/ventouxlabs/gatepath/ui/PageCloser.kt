package com.ventouxlabs.gatepath.ui

/**
 * Ends a sign-in page in the order that keeps its last requests off other
 * networks. The screen has already asked for a blank page and released the
 * Wi-Fi. The old page can still run until that blank commits, and destroying
 * the WebView earlier would take away the interceptor that refuses its
 * requests. So: wait for the blank ([DEADLINE_MS] at most), destroy, then wipe
 * the shared stores once more for whatever the page wrote while closing.
 *
 * That wipe is skipped when another sign-in page is [anotherOpen]: it would
 * delete that page's cookies, and opening it has already wiped the stores.
 *
 * Main thread only.
 */
class PageCloser(
    private val latestBlank: String?,
    private val schedule: (delayMs: Long, action: () -> Unit) -> Unit,
    private val destroy: () -> Unit,
    private val wipe: () -> Unit,
    private val anotherOpen: () -> Boolean,
) {
    private var destroyed = false

    fun start() = schedule(DEADLINE_MS, ::destroyOnce)

    /**
     * WebView finished loading [url]. Only [latestBlank] means the page is gone:
     * an earlier blank also "finishes" when the latest one replaced it. The
     * WebView is in a callback here, so it is destroyed after it.
     */
    fun pageFinished(url: String) {
        if (url == latestBlank) schedule(0, ::destroyOnce)
    }

    private fun destroyOnce() {
        if (destroyed) return
        destroyed = true
        destroy()
        schedule(WIPE_DELAY_MS) { if (!anotherOpen()) wipe() }
    }

    companion object {
        const val DEADLINE_MS = 2_000L

        /** WebView finishes destroying itself in the background and reports nothing. */
        const val WIPE_DELAY_MS = 1_000L
    }
}
