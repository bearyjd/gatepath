package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.network.LeaseRestore
import com.ventouxlabs.gatepath.ui.PinRecovery
import com.ventouxlabs.gatepath.ui.PinRecoveryAction
import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * Pure-JVM tests for [PinRecovery]: what the sign-in WebView does with a
 * [LeaseRestore] result, given whether its page is currently blanked.
 */
class PinRecoveryTest {

    @Test
    fun `truth table`() {
        val expected = mapOf(
            (LeaseRestore.STILL_HELD to false) to PinRecoveryAction.NONE,
            // Blanked before the app left the foreground: reload the portal.
            (LeaseRestore.STILL_HELD to true) to PinRecoveryAction.RELOAD,
            // A new lease: the old document (if any) ran unpinned, reload.
            (LeaseRestore.RESTORED to false) to PinRecoveryAction.RELOAD,
            (LeaseRestore.RESTORED to true) to PinRecoveryAction.RELOAD,
            // Temporary contention is never terminal.
            (LeaseRestore.UNAVAILABLE to false) to PinRecoveryAction.WAIT_BLANK,
            (LeaseRestore.UNAVAILABLE to true) to PinRecoveryAction.WAIT_BLANK,
            (LeaseRestore.REFUSED to false) to PinRecoveryAction.FAIL_CLOSED,
            (LeaseRestore.REFUSED to true) to PinRecoveryAction.FAIL_CLOSED,
            (LeaseRestore.NOT_HELD to false) to PinRecoveryAction.NONE,
            (LeaseRestore.NOT_HELD to true) to PinRecoveryAction.NONE,
        )
        assertEquals(LeaseRestore.entries.size * 2, expected.size)
        for ((input, action) in expected) {
            assertEquals("$input", action, PinRecovery.after(input.first, input.second))
        }
    }

    @Test
    fun `contention is retried up to the cap, then fails closed`() {
        val cap = PinRecovery.MAX_CONTENTION_RETRIES
        assertEquals(30, cap)
        assertEquals(PinRecoveryAction.WAIT_BLANK, PinRecovery.after(LeaseRestore.UNAVAILABLE, true, cap - 1))
        assertEquals(PinRecoveryAction.FAIL_CLOSED, PinRecovery.after(LeaseRestore.UNAVAILABLE, true, cap))
        // The cap applies to contention only.
        assertEquals(PinRecoveryAction.RELOAD, PinRecovery.after(LeaseRestore.STILL_HELD, true, cap))
    }
}
