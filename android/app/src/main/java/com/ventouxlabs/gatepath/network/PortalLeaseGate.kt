package com.ventouxlabs.gatepath.network

/** A portal screen's hold on the Wi-Fi pin, as `PinLifecycle` drives it; see [PortalLeaseGate]. */
interface PinGate {
    val isHeld: Boolean
    fun open(): Boolean
    fun restoreIfLost(): LeaseRestore
    fun close()
}

/** What [PortalLeaseGate.restoreIfLost] found, and what it did about it. */
enum class LeaseRestore {
    /** The lease is on the owner stack and the process is bound to it; nothing was done. */
    STILL_HELD,

    /**
     * The lease had been cleared (by [ProcessBinding.releaseAll], or dropped
     * because a deferred re-bind was refused); a new one was granted and the
     * process is bound to the gate's network.
     */
    RESTORED,

    /**
     * The lease had been cleared and the re-bind was refused (a VPN that came
     * up, the Wi-Fi gone). The gate now holds nothing and never tries again.
     */
    REFUSED,

    /**
     * Temporary contention, not an answer: a [ProcessBinding.borrow] of another
     * network holds the process right now, so the gate's lease is not bound
     * (if still live, it is kept and the borrow's end re-pins it), or a new
     * lease could not be tested (it is released). Not terminal: the next
     * [PortalLeaseGate.restoreIfLost] tries again. Requests stay refused
     * meanwhile, since [PortalLeaseGate.isHeld] is false.
     */
    UNAVAILABLE,

    /** Nothing to restore: never opened, refused at open, closed, or already [REFUSED]. */
    NOT_HELD,
}

/**
 * One portal WebView's hold on the Wi-Fi pin: the lease, plus whether it is
 * still live.
 *
 * [ProcessBinding.releaseAll] (the whole-app-background watchdog) clears every
 * owner's lease without telling the owners. A holder that gated its loads on
 * "my lease is non-null" kept loading after it, over whatever route the
 * process then followed — a covering VPN, or cellular (issue #189). So the
 * gate is [isHeld], which asks the [ProcessBinding] whether the lease is still
 * on its stack **and** the process is bound to its network
 * ([ProcessBinding.isBound]), and [restoreIfLost] is the only way back: the
 * screen calls it from its own ON_START and ON_RESUME, and (while started)
 * after a refused request and on the retry after contention. Never on the
 * revoke itself, which happens while the app is in the background, and never
 * from a screen that isn't started, so a WebView in a stopped activity below
 * cannot re-bind itself on top of the one the user is looking at.
 *
 * A refusal is final for this gate: a refused [open] and a [LeaseRestore.REFUSED]
 * both leave it holding nothing, and later [restoreIfLost] calls do not try
 * again behind the fail-closed panel. The screen is reopened from Android's
 * notification instead, which builds a new gate.
 *
 * During a [ProcessBinding.borrow] an acquire pushes a lease without testing
 * the real bind (see that class's KDoc). The gate does not take its word for
 * it: [open] and [restoreIfLost] count a new lease as granted only if
 * [ProcessBinding.isBound] confirms it, and otherwise release it. Outside a
 * borrow a refused bind makes `acquire` return null, so "granted but not
 * bound" means exactly a borrow of another network: [open] still treats it as
 * a refusal (it has no retry path), while [restoreIfLost] reports
 * [LeaseRestore.UNAVAILABLE] and stays eligible to try again. When the
 * monitor's probe borrows the gate's own network (the production case) the
 * process is already bound to it and this confirms. A deferred re-bind
 * refused when a borrow ends drops the lease, so [isHeld] goes false and the
 * next [restoreIfLost] tries a real bind. Such a drop also calls
 * [onLeaseDropped] (possibly on a background thread), so the holder can blank
 * its page at once instead of waiting for a refused request. A lease left live
 * but unbound with no borrow in flight (a higher owner's re-bind was refused,
 * see [ProcessBinding.applyTop]) is released and re-acquired, not reported as
 * contention.
 *
 * [open], [restoreIfLost] and [close] run on the main thread, like
 * [ProcessBinding.acquire] and [ProcessBinding.release]. [isHeld] may be read
 * from any thread (the WebView's request interceptor runs off-main), hence
 * the volatile [lease]. Each gate is its own identity: a replacement gate
 * never inherits a previous gate's lease or eligibility.
 * Generic over [N] for the same reason as [ProcessBinding]: it runs under
 * `run-jvm-tests.sh` with a plain data class for the network.
 */
class PortalLeaseGate<N : Any>(
    private val binding: ProcessBinding<N>,
    private val network: N,
    private val onLeaseDropped: () -> Unit = {},
) : PinGate {
    @Volatile
    private var lease: Lease<N>? = null

    /**
     * Whether [restoreIfLost] may still try: set by a granted [open], cleared
     * by a refusal or [close]. Kept apart from [lease] because contention
     * ([LeaseRestore.UNAVAILABLE]) can leave the gate with no lease and still
     * eligible. Main thread only.
     */
    private var eligible = false
    private var opened = false

    /**
     * True while this gate's lease is live and the process is bound to its
     * network; the only thing a load or request may be gated on.
     */
    override val isHeld: Boolean
        get() = lease?.let(binding::isBound) == true

    /** The first acquire. False when the bind is refused or unconfirmed; see the class KDoc. */
    override fun open(): Boolean {
        check(!opened) { "PortalLeaseGate.open() called twice" }
        opened = true
        val acquired = binding.acquire(network, onLeaseDropped)
        lease = acquired?.takeIf(::confirmedOrReleased)
        eligible = lease != null
        return eligible
    }

    /**
     * Re-acquires when the lease was granted and has since been cleared;
     * reports contention as [LeaseRestore.UNAVAILABLE] rather than a refusal.
     */
    override fun restoreIfLost(): LeaseRestore {
        if (!eligible) return LeaseRestore.NOT_HELD
        val stale = lease
        if (stale != null) {
            if (binding.isBound(stale)) return LeaseRestore.STILL_HELD
            // Live but not bound. During a borrow of another network that
            // is contention: keep the lease; the borrow's end re-pins (or
            // drops) it. With no borrow, a higher owner's refused re-bind
            // left it behind and nothing will re-pin it: start over.
            if (binding.isLive(stale) && binding.isBorrowing()) return LeaseRestore.UNAVAILABLE
            lease = null
        }
        val acquired = binding.acquire(network, onLeaseDropped)
        // Acquire first, release the stale lease after: it is then below the
        // top, so releasing it never unbinds the process onto the default route.
        stale?.let(binding::release)
        if (acquired == null) {
            eligible = false
            return LeaseRestore.REFUSED
        }
        if (!confirmedOrReleased(acquired)) return LeaseRestore.UNAVAILABLE
        lease = acquired
        return LeaseRestore.RESTORED
    }

    /** True if the process is really bound to [acquired]'s network; otherwise releases it, never orphaned. */
    private fun confirmedOrReleased(acquired: Lease<N>): Boolean {
        if (binding.isBound(acquired)) return true
        binding.release(acquired)
        return false
    }

    /**
     * Ends the gate: forgets the lease before releasing it, so nothing reads
     * a lease that is being released, and later [restoreIfLost] calls are
     * [LeaseRestore.NOT_HELD]. A lease cleared by `releaseAll` releases as a
     * no-op; [ProcessBinding.release] never throws.
     */
    override fun close() {
        eligible = false
        val held = lease
        lease = null
        held?.let(binding::release)
    }
}
