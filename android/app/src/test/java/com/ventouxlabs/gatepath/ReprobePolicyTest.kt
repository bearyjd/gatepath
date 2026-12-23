package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.network.ReprobePolicy
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ReprobePolicyTest {
    private var now = 0L
    private val policy = ReprobePolicy<String> { now }

    private fun probe(state: Any? = "a", settled: Boolean = false): Boolean =
        policy.begin("wifi", state).also { if (it) policy.finished("wifi", settled) }

    @Test
    fun `a running probe is not started twice, whatever changes`() {
        assertTrue(policy.begin("wifi", "a"))
        assertFalse(policy.begin("wifi", "b"))
        assertTrue("another network is independent", policy.begin("other", "a"))
    }

    @Test
    fun `an hour of reports every second sends few probes`() {
        var probes = 0
        repeat(3600) {
            if (probe()) probes++
            now += 1000
        }
        assertEquals(17, probes)
    }

    @Test
    fun `a changed state probes at once and starts the waits over`() {
        assertTrue(probe("a"))
        now += ReprobePolicy.FIRST_WAIT_MS
        assertTrue(probe("a"))
        assertTrue(probe("b"))
        now += ReprobePolicy.FIRST_WAIT_MS - 1
        assertFalse(probe("b"))
        now += 1
        assertTrue(probe("b"))
    }

    @Test
    fun `a settled network is left alone until it is forgotten`() {
        assertTrue(probe(settled = true))
        now += ReprobePolicy.MAX_WAIT_MS * 10
        assertFalse(probe("b"))
        policy.forget("wifi")
        assertTrue(probe())
    }

    @Test
    fun `a probe that finishes after its network was forgotten leaves nothing behind`() {
        assertTrue(policy.begin("wifi", "a"))
        policy.forget("wifi")
        policy.finished("wifi", settled = true)
        assertTrue(policy.begin("wifi", "a"))
    }
}
