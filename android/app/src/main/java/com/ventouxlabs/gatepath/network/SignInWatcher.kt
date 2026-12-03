package com.ventouxlabs.gatepath.network

import kotlinx.coroutines.delay

/**
 * Polls [probe] until a captive network that was intercepting looks signed in:
 * [requiredConsecutive] [ProbeResult.Validated] answers in a row, but only
 * counted after at least one [ProbeResult.Portal] has been seen in this watch.
 * A Portal answer proves the venue was intercepting the probe; a 204 before
 * that proves nothing (a walled garden can allowlist the probe host and answer
 * 204 before login), so such a venue never completes the watch. A Portal or
 * [ProbeResult.Error] resets the streak; an Error does not count as a Portal.
 *
 * Probes are [intervalMs] apart, backing off to [slowIntervalMs] once
 * [slowAfterMs] has elapsed, and the watch gives up for good after
 * [maxDurationMs] in total (probe time included, measured on [clock], a
 * monotonic millisecond clock) so a stuck page does not poll forever. The
 * budget and the "portal seen" fact survive cancel-and-restart of
 * [awaitSignIn]; once exhausted it returns false immediately.
 *
 * [awaitSignIn] returns true on sign-in and false when it gave up. It is
 * cancellable (the caller's scope decides when polling is allowed, e.g. only
 * while the screen is visible); cancellation propagates and nothing is
 * reported. No android.* types so the JVM test runner compiles it.
 */
class SignInWatcher(
    private val probe: suspend () -> ProbeResult,
    private val intervalMs: Long = DEFAULT_INTERVAL_MS,
    private val requiredConsecutive: Int = REQUIRED_CONSECUTIVE,
    private val pause: suspend (Long) -> Unit = { delay(it) },
    private val slowIntervalMs: Long = SLOW_INTERVAL_MS,
    private val slowAfterMs: Long = SLOW_AFTER_MS,
    private val maxDurationMs: Long = MAX_DURATION_MS,
    private val clock: () -> Long = { System.nanoTime() / 1_000_000L },
) {
    // Progress lives on the instance, not in awaitSignIn's locals: the caller
    // cancels and restarts awaitSignIn whenever the screen stops and returns,
    // and a restart must neither forget the portal nor get a fresh budget.
    var probeCount = 0
        private set
    var portalSeenAtProbe: Int? = null
        private set
    private var startedAtMs: Long? = null
    private var exhausted = false

    suspend fun awaitSignIn(): Boolean {
        if (exhausted) return false
        val startMs = startedAtMs ?: clock().also { startedAtMs = it }
        var streak = 0
        while (true) {
            probeCount++
            when (probe()) {
                is ProbeResult.Portal -> {
                    if (portalSeenAtProbe == null) portalSeenAtProbe = probeCount
                    streak = 0
                }
                ProbeResult.Validated -> streak = if (portalSeenAtProbe != null) streak + 1 else 0
                is ProbeResult.Error -> streak = 0
            }
            if (streak >= requiredConsecutive) return true
            val elapsedMs = clock() - startMs
            val wait = if (elapsedMs >= slowAfterMs) slowIntervalMs else intervalMs
            if (elapsedMs + wait > maxDurationMs) {
                exhausted = true
                return false
            }
            pause(wait)
        }
    }

    companion object {
        const val DEFAULT_INTERVAL_MS = 2_000L
        const val REQUIRED_CONSECUTIVE = 2
        const val SLOW_INTERVAL_MS = 5_000L
        const val SLOW_AFTER_MS = 60_000L
        const val MAX_DURATION_MS = 600_000L
    }
}
