package com.ventouxlabs.gatepath.ui

import java.util.concurrent.atomic.AtomicReference

/**
 * Which lease gate the sign-in WebView's request interceptor checks, and
 * which blank page's completion may publish a held-back one.
 *
 * The WebView outlives a network replacement: the old document is still alive
 * (its blanking navigation is asynchronous) when the replacement gate opens.
 * Publishing the new, held gate in that same pass would let a late request
 * from the old document pass on the new gate's pin. So a replacement is held
 * back ([publishAfterBlank]) until the latest requested blank commits
 * ([onBlankFinished] with the generation [blankRequested] handed out, then
 * [publishPendingIfBlank]); until then [get] is null and every request is
 * refused. A completion for an older generation, or any navigation started
 * since ([navigationStarted]), does not count: the page it reports is not the
 * one the WebView shows now.
 *
 * [get] may be called from any thread (the interceptor runs on a WebView
 * background thread); every other method, the pending gate and the blank
 * bookkeeping are main thread only. Generic over the gate type so it is
 * unit-testable without the SDK.
 */
class GateSlot<G : Any> {
    private val current = AtomicReference<G?>(null)
    private var pending: G? = null
    private var blankGeneration = 0L
    private var blankCommitted = false

    /** The gate requests are checked against, or null (refuse everything). */
    fun get(): G? = current.get()

    /** The gate held back for a blank, if any. */
    fun pending(): G? = pending

    /** Unpublishes the current gate and drops any pending one; returns the gate that was published. */
    fun clear(): G? {
        pending = null
        return current.getAndSet(null)
    }

    /** Publishes [gate] immediately: only when no earlier document can still be running. */
    fun publishNow(gate: G) {
        pending = null
        current.set(gate)
    }

    /** Holds [gate] back until the latest blank commits. */
    fun publishAfterBlank(gate: G) {
        pending = gate
    }

    /** Drops the pending gate without publishing it; returns it. */
    fun dropPending(): G? = pending.also { pending = null }

    /** True while the latest requested blank has committed and nothing has navigated since. */
    val isBlankCommitted: Boolean get() = blankCommitted

    /** A blank is being requested: returns its generation, which supersedes every earlier one. */
    fun blankRequested(): Long {
        blankGeneration++
        blankCommitted = false
        return blankGeneration
    }

    /** A non-blank page started: no earlier blank's completion counts any more. */
    fun navigationStarted() {
        blankGeneration++
        blankCommitted = false
    }

    /** A blank of [generation] finished. True (and committed) only if it is the latest one. */
    fun onBlankFinished(generation: Long): Boolean {
        if (generation != blankGeneration) return false
        blankCommitted = true
        return true
    }

    /** Publishes and returns the pending gate if the latest blank has committed; otherwise null. */
    fun publishPendingIfBlank(): G? {
        if (!blankCommitted) return null
        val gate = pending ?: return null
        pending = null
        current.set(gate)
        return gate
    }
}
