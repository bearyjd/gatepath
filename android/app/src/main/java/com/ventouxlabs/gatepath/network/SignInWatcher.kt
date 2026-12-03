package com.ventouxlabs.gatepath.network

import kotlinx.coroutines.delay

/**
 * Polls [probe] until the captive network looks signed in: [requiredConsecutive]
 * [ProbeResult.Validated] answers in a row, spaced [intervalMs] apart. Any
 * [ProbeResult.Portal] or [ProbeResult.Error] resets the streak, so one lucky
 * 204 does not end the sign-in.
 *
 * [awaitSignIn] suspends until then and returns once. It is cancellable (the
 * caller's scope decides when polling is allowed, e.g. only while the screen is
 * visible); cancellation propagates and nothing is reported. No android.* types
 * so the JVM test runner compiles it.
 */
class SignInWatcher(
    private val probe: suspend () -> ProbeResult,
    private val intervalMs: Long = DEFAULT_INTERVAL_MS,
    private val requiredConsecutive: Int = REQUIRED_CONSECUTIVE,
    private val pause: suspend (Long) -> Unit = { delay(it) },
) {
    suspend fun awaitSignIn() {
        var streak = 0
        while (true) {
            streak = if (probe() == ProbeResult.Validated) streak + 1 else 0
            if (streak >= requiredConsecutive) return
            pause(intervalMs)
        }
    }

    companion object {
        const val DEFAULT_INTERVAL_MS = 2_000L
        const val REQUIRED_CONSECUTIVE = 2
    }
}
