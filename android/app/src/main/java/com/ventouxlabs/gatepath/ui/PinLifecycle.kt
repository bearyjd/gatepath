package com.ventouxlabs.gatepath.ui

import com.ventouxlabs.gatepath.network.LeaseRestore
import com.ventouxlabs.gatepath.network.LeaseOpen
import com.ventouxlabs.gatepath.network.PinGate
import java.util.concurrent.atomic.AtomicBoolean

/** What [PinLifecycle] does to the WebView. Main thread only. */
interface PinPage {
    /** Resumes the (process-global) timers, then loads [url]. */
    fun load(url: String)

    /** Stops the current load, then loads [blankUrl] (one of [BlankUrl]'s). */
    fun loadBlank(blankUrl: String)
    fun stopLoading()
    fun pauseTimers()
    fun resumeTimers()
}

/** What [PinLifecycle] reports, for logging, the sign-in log and the error panel. Main thread only. */
interface PinEvents {
    /** The first acquire for a network was refused; nothing was loaded. */
    fun openRefused()

    /** The page was blanked and the gate closed; show BIND_REFUSED. */
    fun failedClosed(detail: String)
    fun restored(trigger: String)
    fun loadSkipped(reason: String)
}

/**
 * Runs [action] on the main thread after [delayMs]; returns a cancel. Must be
 * callable from any thread (a refused request queues a re-check from the
 * WebView's background thread).
 */
fun interface PinScheduler {
    fun schedule(delayMs: Long, action: () -> Unit): () -> Unit
}

/**
 * The sign-in WebView's pin sequencing (issue #189), in pure Kotlin so the
 * ordering is unit-tested; `GatepathWebView` only forwards lifecycle, network
 * and `WebViewClient` events here and implements [PinPage].
 *
 * One rule covers every load and every acquire: the screen is at least
 * STARTED, the pin has not failed closed, and the gate is the one currently
 * published in [slot] (the current network). A load needs the gate's pin held
 * on top ([mayLoad]); an acquire ([PinGate.open], [PinGate.restoreIfLost])
 * runs only from a started screen. So a network attached while the screen is
 * stopped is opened at ON_START, a blank that commits while stopped publishes
 * its pending gate at ON_START, and URL changes or reloads while stopped
 * happen at the ON_START re-check (the page was blanked at ON_STOP).
 *
 * Ordering it guarantees: ON_STOP requests the blank while the lease is still
 * held (before the background watchdog's suspend); on return, the screen's
 * re-check and the watchdog's resume may run in either order (a re-check
 * while still suspended waits blank as contention, and the next one reloads
 * once the resume has bound the pin); dispose unpublishes, then
 * blanks, then closes the lease, even if blanking throws; a replacement gate
 * is published only when the latest blank commits ([GateSlot]), and is
 * closed and the screen failed closed if that has not happened within
 * [BLANK_DEADLINE_MS] of a started screen. Contention is retried every
 * [CONTENTION_RETRY_MS] at most [PinRecovery.MAX_CONTENTION_RETRIES] times.
 *
 * Main thread only, except [requestAllowed], [requestRefused] and
 * [leaseDropped], which the WebView's interceptor and `ProcessBinding` call
 * from other threads; they only read [slot] or post through [scheduler].
 */
class PinLifecycle(
    private val page: PinPage,
    private val scheduler: PinScheduler,
    private val events: PinEvents,
    /**
     * Whether the portal session is still active. A portal that completed while
     * the app was backgrounded must not reload on return, before the screen is
     * removed. The system-launched screen has no session: the default is true.
     */
    private val sessionActive: () -> Boolean = { true },
    private val url: () -> String,
) {
    /** The published gate; read by the request interceptors on any thread. */
    val slot = GateSlot<PinGate>()

    var lastLoadedUrl: String? = null
        private set

    /** Set once this network's pin failed closed; cleared by the next network. */
    var pinLost = false
        private set

    private var started = false

    /** Set by dispose (network detach, screen detach); late background callbacks then touch nothing. Cleared by the next attach or start. */
    @Volatile
    private var disposed = false
    private var pageBlanked = false
    private var gate: PinGate? = null
    private var gateOpened = false
    private var contentionRetries = 0
    private var cancelDeadline: (() -> Unit)? = null
    private val recheckQueued = AtomicBoolean(false)
    private val deniedMainFrame = AtomicBoolean(false)

    /** Any thread: may this request go out? */
    fun requestAllowed(requestUrl: String?): Boolean =
        PinnedRequestPolicy.allows(slot.get()?.isHeld == true, requestUrl)

    /** Any thread: a request was refused; a main-frame one leaves a synthetic 503 to blank. */
    fun requestRefused(mainFrame: Boolean) {
        if (disposed) return
        if (mainFrame) deniedMainFrame.set(true)
        queueRecheck(0, "refused request")
    }

    /** Any thread: [ProcessBinding] dropped this screen's lease after a refused re-bind. */
    fun leaseDropped() {
        if (disposed) return
        scheduler.schedule(0) {
            if (!disposed && !pinLost) {
                if (!pageBlanked) blank()
                recheck("lease dropped")
            }
        }
    }

    fun attachNetwork(newGate: PinGate) {
        disposed = false
        deniedMainFrame.set(false)
        gate = newGate
        gateOpened = false
        openIfStarted()
    }

    fun detachNetwork() {
        disposed = true
        cancelDeadline()
        val closing = gate
        gate = null
        slot.clear()
        try {
            blank()
            page.pauseTimers()
        } finally {
            closing?.close()
        }
    }

    fun onStart() {
        disposed = false
        started = true
        if (openIfStarted()) return
        if (slot.pending() != null) {
            if (publishPendingIfReady() == null) armDeadline()
            return
        }
        recheck("screen started")
    }

    fun onResume() {
        recheck("screen resumed")
        if (slot.get()?.isHeld == true) page.resumeTimers()
    }

    fun onStop() {
        started = false
        cancelDeadline()
        if (!pinLost && !pageBlanked) blank()
    }

    /** The lifecycle observer was removed without an ON_STOP (the owner changed). */
    fun onScreenDetached() {
        disposed = true
        started = false
        cancelDeadline()
    }

    /** The whole app paused: stop the load (unless a blank is in flight) and pause timers. */
    fun onAppPaused() {
        if (!pageBlanked) page.stopLoading()
        page.pauseTimers()
    }

    /**
     * A main-frame page started. A non-blank page on a stopped screen, or
     * without a held pin, is stopped and blanked. Returns whether the caller
     * may clear its error overlay (false once blanked here or failed closed).
     */
    fun onPageStarted(pageUrl: String): Boolean {
        if (BlankUrl.isBlank(pageUrl)) return !pinLost
        slot.navigationStarted()
        if (started && slot.get()?.isHeld == true) {
            // An allowed load supersedes a blank that was only requested.
            pageBlanked = false
            return !pinLost
        }
        blank()
        return false
    }

    /** A main-frame page finished: only the latest tagged blank counts. */
    fun onPageFinished(pageUrl: String) {
        val generation = BlankUrl.generationOf(pageUrl) ?: return
        if (slot.onBlankFinished(generation)) publishPendingIfReady()
    }

    /** Loads the current URL if [mayLoad]; the URL-change effect and the reload use this too. */
    fun loadPortal(): Boolean {
        val current = slot.get()
        if (!mayLoad(current)) {
            events.loadSkipped(
                when {
                    !started -> "screen not started"
                    !sessionActive() -> "session no longer active"
                    else -> "no held pin"
                },
            )
            return false
        }
        val target = url()
        // A new load supersedes any refused main-frame load still remembered.
        deniedMainFrame.set(false)
        pageBlanked = false
        contentionRetries = 0
        slot.navigationStarted()
        page.load(target)
        lastLoadedUrl = target
        return true
    }

    private fun isCurrent(candidate: PinGate?): Boolean =
        candidate != null && started && !pinLost && slot.get() === candidate

    private fun mayLoad(candidate: PinGate?): Boolean =
        isCurrent(candidate) && candidate?.isHeld == true && sessionActive()

    /** Opens the attached gate once, and only on a started screen. True if it ran now. */
    private fun openIfStarted(): Boolean {
        val opening = gate ?: return false
        if (gateOpened || !started) return false
        gateOpened = true
        pinLost = false
        contentionRetries = 0
        if (opening.open() == LeaseOpen.REFUSED) {
            pinLost = true
            events.openRefused()
            return true
        }
        if (lastLoadedUrl == null) {
            slot.publishNow(opening)
            // Opened while the app's binding is still suspended (the screen's
            // ON_START can run before the process-level resume), or while a
            // probe borrows another network: no pin yet, so wait blank and retry.
            if (opening.isHeld) loadPortal() else recheck("opened before the pin was bound")
        } else {
            slot.publishAfterBlank(opening)
            if (publishPendingIfReady() == null) armDeadline()
        }
        return true
    }

    private fun publishPendingIfReady(): PinGate? {
        if (!started) return null
        val published = slot.publishPendingIfBlank() ?: return null
        cancelDeadline()
        if (published.isHeld) loadPortal() else recheck("replacement gate")
        return published
    }

    private fun armDeadline() {
        cancelDeadline()
        val waiting = slot.pending() ?: return
        cancelDeadline = scheduler.schedule(BLANK_DEADLINE_MS) {
            cancelDeadline = null
            if (slot.pending() === waiting) failClosed("replacement blank did not commit within $BLANK_DEADLINE_MS ms")
        }
    }

    private fun cancelDeadline() {
        cancelDeadline?.invoke()
        cancelDeadline = null
    }

    private fun recheck(trigger: String) {
        val current = slot.get()
        if (!isCurrent(current) || current == null) return
        if ((deniedMainFrame.getAndSet(false) || !current.isHeld) && !pageBlanked) blank()
        val result = current.restoreIfLost()
        when (PinRecovery.after(result, pageBlanked, contentionRetries)) {
            PinRecoveryAction.NONE -> contentionRetries = 0
            PinRecoveryAction.RELOAD -> {
                if (result == LeaseRestore.RESTORED) events.restored(trigger)
                loadPortal()
            }
            PinRecoveryAction.WAIT_BLANK -> {
                if (!pageBlanked) blank()
                if (queueRecheck(CONTENTION_RETRY_MS, "retry after contention")) contentionRetries++
            }
            PinRecoveryAction.FAIL_CLOSED -> failClosed(
                if (result == LeaseRestore.UNAVAILABLE) "pin still contended after $contentionRetries retries ($trigger)"
                else "re-acquire refused ($trigger)",
            )
        }
    }

    /** Coalesced: at most one re-check queued. Any thread. True if this call queued it. */
    private fun queueRecheck(delayMs: Long, trigger: String): Boolean {
        if (!recheckQueued.compareAndSet(false, true)) return false
        scheduler.schedule(delayMs) {
            recheckQueued.set(false)
            if (!disposed) recheck(trigger)
        }
        return true
    }

    /** Terminal for this network: unpublish, blank, close the gate, then report. */
    private fun failClosed(detail: String) {
        pinLost = true
        cancelDeadline()
        val closing = gate
        slot.clear()
        try {
            blank()
            page.pauseTimers()
        } finally {
            closing?.close()
        }
        events.failedClosed(detail)
    }

    /** Blanks the page with a fresh tagged blank, unless the latest blank already committed. */
    private fun blank() {
        pageBlanked = true
        if (slot.isBlankCommitted) {
            page.stopLoading()
            return
        }
        page.loadBlank(BlankUrl.forGeneration(slot.blankRequested()))
    }

    companion object {
        /** How long a started screen waits for a replacement's blank to commit before failing closed. */
        const val BLANK_DEADLINE_MS = 2_000L

        /** How long the page stays blank before re-checking a pin held up by another network's borrow. */
        const val CONTENTION_RETRY_MS = 1_000L
    }
}
