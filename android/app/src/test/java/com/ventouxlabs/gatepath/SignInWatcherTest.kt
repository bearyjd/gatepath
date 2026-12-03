package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.network.ProbeResult
import com.ventouxlabs.gatepath.network.SignInWatcher
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** Pure-JVM tests for [SignInWatcher]: a fake probe script on virtual time. */
@OptIn(ExperimentalCoroutinesApi::class)
class SignInWatcherTest {

    private val portal = ProbeResult.Portal("http://portal.example/login")
    private val error = ProbeResult.Error("boom")

    /** Plays [script] in order, repeating the last entry; records the virtual time of each call. */
    private class ScriptedProbe(private val script: List<ProbeResult>, private val now: () -> Long) {
        val callTimes = mutableListOf<Long>()
        suspend fun probe(): ProbeResult {
            val result = script[minOf(callTimes.size, script.lastIndex)]
            callTimes.add(now())
            return result
        }
    }

    @Test
    fun `detects after two consecutive Validated results`() = runTest {
        val probe = ScriptedProbe(listOf(portal, ProbeResult.Validated, ProbeResult.Validated)) { testScheduler.currentTime }
        SignInWatcher(probe = probe::probe).awaitSignIn()
        assertEquals(3, probe.callTimes.size)
    }

    @Test
    fun `one Validated is not enough`() = runTest {
        val probe = ScriptedProbe(listOf(ProbeResult.Validated, portal)) { testScheduler.currentTime }
        var detected = false
        val job = launch { SignInWatcher(probe = probe::probe).awaitSignIn(); detected = true }
        advanceTimeBy(20_000)
        runCurrent()
        assertFalse(detected)
        job.cancel()
    }

    @Test
    fun `a Portal between Validated results resets the streak`() = runTest {
        val probe = ScriptedProbe(
            listOf(ProbeResult.Validated, portal, ProbeResult.Validated, ProbeResult.Validated),
        ) { testScheduler.currentTime }
        SignInWatcher(probe = probe::probe).awaitSignIn()
        assertEquals(4, probe.callTimes.size)
    }

    @Test
    fun `an Error between Validated results resets the streak`() = runTest {
        val probe = ScriptedProbe(
            listOf(ProbeResult.Validated, error, ProbeResult.Validated, ProbeResult.Validated),
        ) { testScheduler.currentTime }
        SignInWatcher(probe = probe::probe).awaitSignIn()
        assertEquals(4, probe.callTimes.size)
    }

    @Test
    fun `never detects on Portal-only`() = runTest {
        val probe = ScriptedProbe(listOf(portal)) { testScheduler.currentTime }
        var detected = false
        val job = launch { SignInWatcher(probe = probe::probe).awaitSignIn(); detected = true }
        advanceTimeBy(60_000)
        runCurrent()
        assertFalse(detected)
        assertTrue(probe.callTimes.size > 1)
        job.cancel()
    }

    @Test
    fun `cancellation stops polling and does not report`() = runTest {
        val probe = ScriptedProbe(listOf(portal)) { testScheduler.currentTime }
        var detected = false
        val job = launch { SignInWatcher(probe = probe::probe).awaitSignIn(); detected = true }
        advanceTimeBy(5_000)
        runCurrent()
        job.cancel()
        val callsAtCancel = probe.callTimes.size
        advanceTimeBy(60_000)
        runCurrent()
        assertTrue(job.isCancelled)
        assertFalse(detected)
        assertEquals(callsAtCancel, probe.callTimes.size)
    }

    @Test
    fun `probes are spaced by the interval`() = runTest {
        val probe = ScriptedProbe(listOf(ProbeResult.Validated)) { testScheduler.currentTime }
        SignInWatcher(probe = probe::probe, intervalMs = 2_000).awaitSignIn()
        assertEquals(listOf(0L, 2_000L), probe.callTimes)
    }

    @Test
    fun `default interval is two seconds and needs two in a row`() {
        assertEquals(2_000L, SignInWatcher.DEFAULT_INTERVAL_MS)
        assertEquals(2, SignInWatcher.REQUIRED_CONSECUTIVE)
    }
}
