package com.ventouxlabs.gatepath.network

/**
 * Decides when a network that looks captive may be probed again.
 *
 * Android reports a Wi-Fi's capabilities again whenever its signal changes, and
 * a probe that finds no portal leaves the question open. Probing on every
 * report would send requests to Google for as long as such a network stays
 * connected. So a repeat needs a reason: a different [state] (what the caller
 * thinks could change the answer), or a wait that doubles from [FIRST_WAIT_MS]
 * to [MAX_WAIT_MS]. A wait only allows a probe at the next report; it does not
 * schedule one.
 *
 * Any thread.
 */
class ReprobePolicy<N : Any>(private val clock: () -> Long) {

    /** One network's record, and the caller's token for the probe it was allowed to start. */
    class Entry internal constructor(internal var state: Any?) {
        internal var running = true
        internal var settled = false
        internal var waitMs = 0L
        internal var finishedAt = 0L
    }

    private val entries = HashMap<N, Entry>()

    /** Not null if [network] should be probed now; the caller must then pass it to [finished]. */
    @Synchronized
    fun begin(network: N, state: Any?): Entry? {
        val entry = entries[network]
        if (entry == null) {
            return Entry(state).also { entries[network] = it }
        }
        if (entry.running || entry.settled) return null
        val changed = entry.state != state
        if (!changed && clock() - entry.finishedAt < entry.waitMs) return null
        if (changed) entry.waitMs = 0L
        entry.state = state
        entry.running = true
        return entry
    }

    /** [settled]: the probe answered the question, so nothing is left to repeat it for. */
    @Synchronized
    fun finished(entry: Entry, settled: Boolean) {
        // If the network was forgotten while this probe ran, [entry] is no
        // longer in the map, and a newer probe of it is left alone.
        entry.running = false
        entry.settled = settled
        entry.finishedAt = clock()
        entry.waitMs = if (entry.waitMs == 0L) FIRST_WAIT_MS else (entry.waitMs * 2).coerceAtMost(MAX_WAIT_MS)
    }

    /** The network validated or went away. */
    @Synchronized
    fun forget(network: N) {
        entries.remove(network)
    }

    companion object {
        const val FIRST_WAIT_MS = 5_000L
        const val MAX_WAIT_MS = 60_000L
    }
}
