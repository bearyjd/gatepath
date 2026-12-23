package com.ventouxlabs.gatepath.diag

import com.ventouxlabs.gatepath.network.ProbeResult
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class BoundCaptiveProbeTest {

    @Test
    fun `probes the given network and url`() = runBlocking {
        var asked: Pair<String, String>? = null
        val probe = boundCaptiveProbe(this, "wifi", "http://check.test") { network, url ->
            asked = network to url
            ProbeResult.Validated
        }
        assertEquals(ProbeResult.Validated, probe())
        assertEquals("wifi" to "http://check.test", asked)
    }

    @Test
    fun `gives up before the engine does, so the vpn verdict is kept`() =
        assertTrue(BOUND_RECHECK_TIMEOUT_MS < PER_PROBE_BUDGET_MS)

    @Test
    fun `a probe that never answers gives null`() = runBlocking {
        assertNull(boundCaptiveProbe(this, "wifi", "http://check.test") { _, _ -> awaitCancellation() }())
    }
}
