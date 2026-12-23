package com.ventouxlabs.gatepath.diag

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.async
import kotlinx.coroutines.withTimeoutOrNull

/**
 * Run [block] in [scope] and wait at most [timeoutMs] for it; null if it is slower.
 *
 * A plain `withTimeoutOrNull` cannot do this for a blocking socket call: it
 * cancels the coroutine, then still waits for the call to return. Here [block]
 * is cancelled in [scope] without waiting for it, and its result is dropped.
 */
internal suspend fun <T : Any> awaitAtMost(
    scope: CoroutineScope,
    timeoutMs: Long,
    block: suspend () -> T,
): T? {
    val running = scope.async { runCatching { block() } }
    return try {
        withTimeoutOrNull(timeoutMs) { running.await() }?.getOrNull()
    } finally {
        running.cancel()
    }
}
