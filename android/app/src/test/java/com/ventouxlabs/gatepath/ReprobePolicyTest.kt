package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.network.ReprobePolicy
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ReprobePolicyTest {
    private var now = 0L
    private val policy = ReprobePolicy<String> { now }

    private fun probe(state: Any? = "a", settled: Boolean = false): Boolean =
        policy.begin("wifi", state)?.also { policy.finished(it, settled) } != null

    @Test
    fun `a running probe is not started twice, whatever changes`() {
        assertNotNull(policy.begin("wifi", "a"))
        assertNull(policy.begin("wifi", "b"))
        assertNotNull("another network is independent", policy.begin("other", "a"))
    }

    @Test
    fun `an hour of reports every second sends few probes`() {
        var probes = 0
        repeat(3600) {
            if (probe()) probes++
            now += 1000
        }
        assertEquals(63, probes)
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
    fun `a report refused by the wait gets one retry, when the wait is over`() {
        val run = policy.begin("wifi", "a")!!
        assertNull("running", policy.retryIn("wifi"))
        policy.finished(run, settled = false)
        now += 2_000
        assertFalse(probe("a"))
        assertEquals(3_000L, policy.retryIn("wifi"))
        assertNull("already planned", policy.retryIn("wifi"))
        now += 3_000
        policy.retryDue("wifi")
        assertTrue(probe("a"))
        assertEquals("the next wait is longer", 10_000L, policy.retryIn("wifi"))
    }

    @Test
    fun `a report that came in during a probe is tried again after it`() {
        val first = policy.begin("wifi", "a")!!
        assertNull(policy.begin("wifi", "b"))
        assertTrue(policy.finished(first, settled = false))
        val second = policy.begin("wifi", "b")
        assertNotNull("changed, so at once", second)
        assertFalse("nothing came in during this one", policy.finished(second!!, settled = false))

        now += ReprobePolicy.MAX_WAIT_MS
        val third = policy.begin("wifi", "b")!!
        assertNull(policy.begin("wifi", "b"))
        assertTrue(policy.finished(third, settled = false))
        assertNull("unchanged, so after the wait", policy.begin("wifi", "b"))
        assertNotNull(policy.retryIn("wifi"))
    }

    @Test
    fun `a report during a probe that found the portal needs no retry`() {
        val run = policy.begin("wifi", "a")!!
        assertNull(policy.begin("wifi", "b"))
        assertFalse(policy.finished(run, settled = true))
    }

    @Test
    fun `nothing is retried once settled or forgotten`() {
        assertTrue(probe(settled = true))
        assertNull(policy.retryIn("wifi"))
        policy.forget("wifi")
        assertNull(policy.retryIn("wifi"))
        policy.retryDue("wifi")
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
    fun `a probe that finishes after its network was forgotten does not touch the next one`() {
        val old = policy.begin("wifi", "a")!!
        policy.forget("wifi")
        val new = policy.begin("wifi", "a")!!
        policy.finished(old, settled = true)
        assertNull("the new probe is still running", policy.begin("wifi", "b"))
        policy.finished(new, settled = false)
        assertTrue(probe("b"))
    }
}
