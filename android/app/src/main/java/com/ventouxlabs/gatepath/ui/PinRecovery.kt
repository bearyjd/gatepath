package com.ventouxlabs.gatepath.ui

import com.ventouxlabs.gatepath.network.LeaseRestore

/** What the sign-in WebView does after a [com.ventouxlabs.gatepath.network.PortalLeaseGate.restoreIfLost]. */
enum class PinRecoveryAction {
    /** Leave the page as it is. */
    NONE,

    /** The pin is held and the page was blanked (or ran unpinned): load the portal URL again. */
    RELOAD,

    /** Temporary contention: keep (or make) the page blank, refuse requests, and check again later. */
    WAIT_BLANK,

    /**
     * The pin was refused, or contention outlasted [PinRecovery.MAX_CONTENTION_RETRIES]:
     * blank the page and show the BIND_REFUSED panel. Terminal for this gate.
     */
    FAIL_CLOSED,
}

/**
 * Pure, JVM-testable decision for `GatepathWebView`'s re-checks of the Wi-Fi
 * pin (its screen's ON_START and ON_RESUME, a refused request, and the retry
 * after contention). [pageBlanked] is whether the WebView currently shows the
 * blank page it navigated to before the app left the foreground or during
 * contention, rather than the portal.
 */
object PinRecovery {
    /**
     * How many contention retries (one per `PinLifecycle.CONTENTION_RETRY_MS`)
     * a screen waits through before giving up: a probe's borrow lasts seconds,
     * so contention that outlasts this is not contention, and the screen fails
     * closed rather than holding a blank page and a lease indefinitely.
     */
    const val MAX_CONTENTION_RETRIES = 30

    /** [contentionRetries]: contention retries already queued for this gate since it last held. */
    fun after(result: LeaseRestore, pageBlanked: Boolean, contentionRetries: Int = 0): PinRecoveryAction = when (result) {
        LeaseRestore.STILL_HELD -> if (pageBlanked) PinRecoveryAction.RELOAD else PinRecoveryAction.NONE
        // A new lease means the old one was gone: whatever document is loaded
        // either was blanked or ran (refused) while unpinned. Start over.
        LeaseRestore.RESTORED -> PinRecoveryAction.RELOAD
        LeaseRestore.UNAVAILABLE ->
            if (contentionRetries >= MAX_CONTENTION_RETRIES) PinRecoveryAction.FAIL_CLOSED else PinRecoveryAction.WAIT_BLANK
        LeaseRestore.REFUSED -> PinRecoveryAction.FAIL_CLOSED
        LeaseRestore.NOT_HELD -> PinRecoveryAction.NONE
    }
}
