package com.ventouxlabs.gatepath.session

import kotlinx.coroutines.delay

/**
 * One portal session opened from Android's "Sign in to network" notification.
 *
 * Gives that entry point what `MainViewModel` gives sessions started inside the
 * app: the time limit, the counters, and exactly one [onCompleted] per session,
 * from which the audit entry is written. The transitions themselves stay in
 * [PortalSessionManager].
 *
 * [clock] must keep counting while the device sleeps (`elapsedRealtime`): a
 * coroutine delay does not, so the limit is always checked against [clock] and
 * the delay in [awaitLimit] only decides when to look.
 *
 * Synchronized because the WebView reports some counts from its own threads.
 */
class HandoffSession(
    private val clock: () -> Long,
    private val utcNow: () -> String,
    private val limitMs: Long = LIMIT_MS,
    private val onCompleted: (session: PortalSession.Completed, confined: Boolean) -> Unit,
) {
    private val manager = PortalSessionManager()
    private var state: PortalSession = PortalSession.Idle
    private var openedAtMs = 0L
    private var confined = false

    val isActive: Boolean
        @Synchronized get() = state is PortalSession.Active

    /**
     * Start the session when its page is ready to be shown. The page may still not
     * load: a refused Wi-Fi pin, or a screen the user has already left. False if one is already open (a
     * rebuilt screen showing the page again must not restart the limit) or has
     * ended.
     *
     * [confined] is true only for a page opened from a classified Confined
     * state. A rebuilt screen classifies again, so the page may be shown a second
     * time without that: the session then stays unconfined for good, because the
     * log must not claim more than held for all of it.
     */
    @Synchronized
    fun open(portalUrl: String, confined: Boolean): Boolean {
        if (state !is PortalSession.Idle) {
            this.confined = this.confined && confined
            return false
        }
        this.confined = confined
        val detected = manager.portalDetected(manager.startMonitoring(state), portalUrl)
        openedAtMs = clock()
        state = manager.openPortal(detected, utcNow())
        return true
    }

    @Synchronized
    fun recordNavigation() = whenActive { manager.recordBlockedNavigation(it) }

    @Synchronized
    fun recordResource() = whenActive { manager.recordBlockedResource(it) }

    @Synchronized
    fun recordTlsCertErrorBypassed() = whenActive { manager.recordTlsCertErrorBypassed(it) }

    /** The network let the user through. True however late, so no limit check. */
    @Synchronized
    fun signedIn() = whenActive { manager.completePortal(it, utcNow()) }

    /**
     * The user closed the screen: Dismiss, back, or swiping it away. A timeout if
     * the limit passed first, as when the phone slept past it.
     */
    @Synchronized
    fun dismiss() {
        expireIfDue()
        whenActive { manager.dismiss(it, utcNow()) }
    }

    /** Close the session if its limit has passed. Safe to call at any time. */
    @Synchronized
    fun expireIfDue() = whenActive {
        if (remainingMs() > 0) it else manager.timeout(it, utcNow())
    }

    /** Suspend until the session ends, closing it when the limit passes. */
    suspend fun awaitLimit() {
        while (isActive) {
            delay(remainingMs().coerceAtLeast(1))
            expireIfDue()
        }
    }

    @Synchronized
    private fun remainingMs(): Long = limitMs - (clock() - openedAtMs)

    private fun whenActive(transition: (PortalSession.Active) -> PortalSession) {
        val active = state as? PortalSession.Active ?: return
        val next = transition(active)
        state = next
        if (next is PortalSession.Completed) onCompleted(next, confined)
    }

    companion object {
        /** Same limit as sessions started inside the app. See SECURITY_MODEL.md. */
        const val LIMIT_MS = 10 * 60 * 1000L
    }
}
