package com.ventouxlabs.gatepath.diag

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class BoundedCallTest {

    private val scope = CoroutineScope(Dispatchers.IO)

    @Test
    fun `a fast call returns its result`() = runBlocking {
        assertEquals("ok", awaitAtMost(scope, 2_000) { "ok" })
    }

    @Test
    fun `a blocking call does not hold the caller past the limit`() = runBlocking {
        val started = System.nanoTime()
        assertNull(awaitAtMost(scope, 100) { Thread.sleep(3_000); "late" })
        val elapsedMs = (System.nanoTime() - started) / 1_000_000
        assertTrue("waited ${elapsedMs}ms", elapsedMs < 2_000)
    }

    @Test
    fun `a call that throws is null and does not cancel the scope`() = runBlocking {
        assertNull(awaitAtMost<String>(scope, 2_000) { error("boom") })
        assertEquals("ok", awaitAtMost(scope, 2_000) { "ok" })
    }

    @Test
    fun `an abandoned call is cancelled`() = runBlocking {
        val cancelled = CompletableDeferred<Unit>()
        assertNull(
            awaitAtMost<String>(scope, 50) {
                try {
                    awaitCancellation()
                } finally {
                    cancelled.complete(Unit)
                }
            },
        )
        withTimeout(2_000) { cancelled.await() }
    }
}
