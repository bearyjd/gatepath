package com.ventouxlabs.gatepath.network

import android.util.Log
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock

private const val TAG = "ProcessBinding"

/**
 * Opaque token for one acquired binding, for a [ProcessBinding] over network
 * type [N]. Compared by identity only. Top-level (not nested in
 * [ProcessBinding]) so a caller can name the type without qualifying it
 * against a specific [ProcessBinding] instantiation — see
 * `AndroidNetworkBinder.kt`'s `AndroidProcessBinding` typealias for the one
 * production instantiation's spelling.
 */
class Lease<N : Any> internal constructor(
    internal val network: N,
    /**
     * Called once if the lease is dropped because a re-bind of its network was
     * refused (see [ProcessBinding.applyTop]); never for [ProcessBinding.release]
     * or [ProcessBinding.releaseAll]. May run on a background thread (a borrow
     * ends there), and never while [ProcessBinding]'s lock is held.
     */
    internal val onDropped: () -> Unit,
)

/**
 * Single owner of the process-wide `bindProcessToNetwork` slot.
 *
 * `bindProcessToNetwork` is one process-global value with no built-in
 * ownership tracking. Historically four call sites raced to save/bind/restore
 * it independently (see `SECURITY_MODEL.md`'s "Caveat" section):
 *
 *  - `CaptivePortalMonitor`'s probe saved the current binding, bound its
 *    probe network, and restored the saved value in a `finally` — a probe in
 *    flight when a screen released its own binding restored a value nobody
 *    owned, and two concurrent probes interleaved their save/restore.
 *  - `GatepathWebView` bound on entry and nulled on dispose, with no way to
 *    tell whether another owner was still using the slot.
 *  - `CaptivePortalActivity` bound in `onCreate` and released in `onDestroy`
 *    only if the slot still held *its* network — which cannot distinguish
 *    two owners of the same network from each other.
 *  - `GatepathApplication` nulled the slot on whole-app background.
 *
 * This class replaces all four call sites with two roles:
 *
 *  - **Owners** (WebView screens, the handoff activity) hold a [Lease] from
 *    [acquire]. Leases form a stack; the bound network always follows the
 *    top. [release] removes a lease wherever it sits — not just the top — so
 *    an out-of-order release (e.g. the handoff activity releasing while
 *    `MainActivity`'s WebView is still live) leaves the still-live owner's
 *    binding in place instead of nulling a slot someone else needs.
 *  - **Borrowers** (the monitor's probe) call [borrow], which pins the slot
 *    to the borrow's network for the duration of the block and restores it
 *    to the *current* top of the owner stack afterwards — never to a value
 *    saved before the block ran, which is what let a stale restore happen.
 *
 * Trade-off: an owner [acquire] or [release] that happens *while a borrow is
 * in flight* updates the owner stack immediately, but the underlying bind is
 * not re-applied until the borrow ends. For the few seconds of a probe the
 * process is bound to the probe's network; a holder that gates on [isBound]
 * (the sign-in WebView, via `PortalLeaseGate`) therefore sees its pin as not
 * held while a *different* network is borrowed, and refuses its requests
 * rather than letting them follow the probe's network. Unlike the old
 * per-caller save/restore, the slot is only ever re-applied to the real
 * current state (the owner stack, or the probe network), never to a snapshot
 * that may already be stale. The one way it can stay bound with no owner is a
 * refused re-bind that drops the last lease (see [applyTop]): it then stays on
 * its previous network until the next release, acquire or [releaseAll].
 * One corollary: [acquire] during a borrow cannot test the real bind without
 * disturbing the borrow's pinned network, so it always succeeds and pushes a
 * lease without binding. Two things keep that from failing open. [isBound]
 * (unlike [isLive]) is false for such a lease until the process is actually
 * bound to its network, so a holder gating on [isBound] does not trust it.
 * And when the borrow ends, a deferred bind that is refused drops that lease
 * from the stack (see [applyTop]) rather than leaving the stack claiming a
 * network the process is not on; the holder is told through the lease's
 * `onDropped` callback and sees it gone through [isLive].
 *
 * A refused re-bind never moves the process: [applyTop] neither falls
 * through to a lower owner's network nor unbinds to null, so the process
 * stays on whatever it was bound to. Unbinding would send a still-visible
 * page's sockets down the default route (a covering VPN); staying put keeps
 * them where netd refuses them under a secure VPN (`EPERM`), which fails
 * closed. Lower owners stay live but not bound ([isBound] false) until their
 * holder re-checks.
 * [releaseAll] is the one exception to the deferral: it always
 * binds null immediately, borrow or not, because it is a leak defense that
 * cannot wait.
 *
 * Thread-safety: [acquire], [release] and [releaseAll] are called from the
 * main thread and are guarded by a plain lock. [borrow] runs on a background
 * dispatcher and serialises concurrent borrows on a [Mutex] so two probes
 * never interleave their bind calls.
 *
 * Generic over the network type [N]: production always instantiates this
 * with [android.net.Network] (see `AndroidNetworkBinder.kt`'s
 * `AndroidProcessBinding` typealias), but this file stays free of that
 * Android SDK type so it can be exercised by `run-jvm-tests.sh`'s no-SDK
 * suite. `android.net.Network`'s android.jar stub has a package-private
 * constructor and a stub `equals`/`hashCode` under Gradle unit tests (see
 * CLAUDE.md's "two paths can disagree" note), so `ProcessBindingTest` uses a
 * plain data class with real equality instead of ever constructing one.
 */
class ProcessBinding<N : Any>(private val binder: NetworkBinder<N>) {

    private val lock = Any()
    private val stack = ArrayList<Lease<N>>()
    private val borrowMutex = Mutex()
    private var borrowing = false

    /**
     * Binds [network] and pushes a new [Lease] onto the owner stack. Returns
     * null and leaves the stack untouched when the binder refuses the bind
     * (e.g. `EPERM` under a secure VPN), so a refused bind never claims the
     * slot. A bind that throws counts as refused. See the class KDoc for the
     * deferred-bind behavior while a [borrow] is in flight.
     */
    fun acquire(network: N, onDropped: () -> Unit = {}): Lease<N>? {
        synchronized(lock) {
            if (!borrowing && !bindOrRefuse(network)) return null
            val lease = Lease(network, onDropped)
            stack.add(lease)
            return lease
        }
    }

    /**
     * Removes [lease] from the owner stack, wherever it sits. Touches the
     * binder only when the removed lease was the top: releasing a lease that
     * is not on the stack (already released, or stale after [releaseAll]) or
     * one below the top leaves the bound network unchanged, and a redundant
     * re-bind of the current top could be refused and drop a still-live owner
     * (see [applyTop]). A removed top re-binds the new top, or null when the
     * stack is empty, unless a [borrow] is in flight, in which case the
     * re-bind is deferred until it ends. Never throws: it runs from teardown
     * paths that must go on to clear their own state.
     */
    fun release(lease: Lease<N>) {
        val dropped = synchronized(lock) {
            val index = stack.indexOfFirst { it === lease }
            if (index < 0) return
            val wasTop = index == stack.lastIndex
            stack.removeAt(index)
            if (wasTop && !borrowing) applyTop() else emptyList()
        }
        notifyDropped(dropped)
    }

    /**
     * Clears the owner stack and binds null immediately — including while a
     * [borrow] is in flight. This is the whole-app-background and
     * `onTerminate` leak defense: unlike [acquire]/[release], it must not
     * wait for a borrow to finish, since a borrow may not finish before the
     * process dies. Yanking a probe's network mid-flight is the correct
     * outcome here. The borrow's own restore afterwards binds null again
     * against an empty stack, which is a harmless no-op.
     *
     * Returns whether the unbind itself was accepted; a refused or throwing
     * unbind returns false (and never throws), so the caller does not report
     * a clear that did not happen. The stack is cleared either way.
     */
    fun releaseAll(): Boolean {
        synchronized(lock) {
            stack.clear()
            return bindOrRefuse(null)
        }
    }

    /**
     * True while [lease] is on the owner stack: acquired, and not yet
     * released or cleared by [releaseAll]. Compared by identity, so two
     * leases on the same network are told apart. A holder must not treat a
     * non-null [Lease] as "still pinned": [releaseAll] leaves every holder's
     * object intact and only this says it is gone. See [PortalLeaseGate].
     */
    fun isLive(lease: Lease<N>): Boolean = synchronized(lock) { stack.any { it === lease } }

    /**
     * True while [lease] is live ([isLive]) **and** the binder reports the
     * process bound to the lease's network right now. Stricter than [isLive]:
     * false for a lease acquired during a [borrow] whose deferred bind has not
     * run yet, and false while a borrow pins a different network. Network
     * equality, not identity: production hands the same network over as
     * different instances. This is what a holder may gate traffic on. A
     * binder whose `current()` throws counts as unconfirmed: false.
     */
    fun isBound(lease: Lease<N>): Boolean = synchronized(lock) {
        stack.any { it === lease } && currentOrNull() == lease.network
    }

    /**
     * True while a [borrow] is in flight. Lets a holder tell a live-but-unbound
     * lease held back by a borrow (temporary) from one left behind by a refused
     * re-bind of a higher owner (see [applyTop]), which no borrow's end will fix.
     */
    fun isBorrowing(): Boolean = synchronized(lock) { borrowing }

    /** The binder's own view of the current binding, for diagnostics/logging. */
    fun current(): N? = binder.current()

    /**
     * Pins the slot to [network] for the duration of [block], serialised
     * against other borrows on [borrowMutex] (which is not reentrant — only
     * the monitor's probe ever borrows, and a nested borrow would deadlock).
     * Afterwards the slot is restored to the current top of the owner stack
     * (null if empty) — never to a value saved before [block] ran.
     *
     * Setting [borrowing] and calling [NetworkBinder.bind] happen inside the
     * same `synchronized(lock)` block, and that block is inside the `try`:
     * two failure modes this closes. First, an owner [release] or
     * [releaseAll] landing between "set the flag" and "call bind" would
     * otherwise be silently undone by the bind that follows — the owner's
     * `null` would get immediately overwritten by the borrow's network.
     * Second, if `bind` itself throws, [borrowing] would otherwise stay true
     * forever: every later [acquire] would push a lease without ever calling
     * `bind` for it (fail-open) because it would keep taking the
     * already-borrowing branch. With both inside the `try`, the `finally`
     * (`borrowing = false; applyTop()`) always runs and self-heals the slot
     * back to the real owner stack even on that failure path.
     *
     * A whole-app-background [releaseAll] that lands *during* this call still
     * leaves the probe bound to [network] until [block] returns — backgrounding
     * is not termination, so letting the in-flight probe finish on its own
     * network is acceptable; [releaseAll]'s guarantee is that the slot is
     * `null` immediately afterward if no borrow is holding it open, which
     * still holds here once [block] completes and `applyTop()` runs.
     *
     * Unlike [acquire], which treats `bind`'s Boolean as the signal a caller
     * needs (null lease on refusal), this discards it deliberately: the one
     * borrower is `CaptivePortalMonitor`'s probe, which scopes its own socket
     * via `Network.openConnection` rather than depending on the process-wide
     * bind, so a refused bind here doesn't change what the probe measures.
     * The refusal is still logged so it's visible in diagnostics.
     */
    suspend fun <T> borrow(network: N, block: suspend () -> T): T {
        return borrowMutex.withLock {
            try {
                synchronized(lock) {
                    borrowing = true
                    if (!binder.bind(network)) {
                        Log.w(TAG, "borrow($network): bind refused; probe socket is self-scoped so this is not acted on")
                    }
                }
                block()
            } finally {
                val dropped = synchronized(lock) {
                    borrowing = false
                    applyTop()
                }
                notifyDropped(dropped)
            }
        }
    }

    /**
     * Binds the top of the owner stack, or null when the stack is empty. When
     * the top's bind is refused (a VPN that came up, the network gone) every
     * lease on that network is dropped and returned, so the stack never
     * claims it; and nothing else is bound: not the next owner down, and not
     * null, so the process stays where it was (see the class KDoc for why that
     * fails closed). A bind that throws is treated the same as a refusal.
     * Deliberately log-free: Gradle unit tests run against android.jar's
     * unmocked `Log`. Must be called while holding [lock]; the caller passes
     * the result to [notifyDropped] after leaving it.
     */
    private fun applyTop(): List<Lease<N>> {
        if (stack.isEmpty()) {
            bindOrRefuse(null)
            return emptyList()
        }
        val top = stack.last().network
        if (bindOrRefuse(top)) return emptyList()
        val dropped = stack.filter { it.network == top }
        stack.removeAll { it.network == top }
        return dropped
    }

    /** Tells each dropped lease's holder. Never called while holding [lock]; a throwing callback cannot skip the others. */
    private fun notifyDropped(dropped: List<Lease<N>>) {
        dropped.forEach { lease -> runCatching { lease.onDropped() } }
    }

    private fun currentOrNull(): N? = try {
        binder.current()
    } catch (e: RuntimeException) {
        null
    }

    /**
     * [NetworkBinder.bind], with a thrown [RuntimeException] (e.g. a
     * `SecurityException` or `IllegalStateException` from the platform)
     * counted as a refusal rather than escaping a teardown path.
     */
    private fun bindOrRefuse(network: N?): Boolean = try {
        binder.bind(network)
    } catch (e: RuntimeException) {
        false
    }
}
