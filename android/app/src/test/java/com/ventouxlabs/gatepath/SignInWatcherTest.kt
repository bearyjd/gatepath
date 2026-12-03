package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.network.ProbeResult
import com.ventouxlabs.gatepath.network.SignInWatcher
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.TestScope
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

    private val ok = ProbeResult.Validated

    /** Runs the watcher to completion on virtual time; returns its verdict. */
    private suspend fun TestScope.run(
        probe: ScriptedProbe,
        watcher: SignInWatcher = SignInWatcher(probe = probe::probe, clock = { testScheduler.currentTime }),
    ) = watcher.awaitSignIn()

    @Test
    fun `Portal then two Validated reports sign-in`() = runTest {
        val probe = ScriptedProbe(listOf(portal, ok, ok)) { testScheduler.currentTime }
        assertTrue(run(probe))
        assertEquals(3, probe.callTimes.size)
    }

    @Test
    fun `a venue that starts with 204s never reports`() = runTest {
        val probe = ScriptedProbe(listOf(ok)) { testScheduler.currentTime }
        var detected = false
        val job = launch { detected = SignInWatcher(probe = probe::probe, clock = { testScheduler.currentTime }).awaitSignIn() }
        advanceTimeBy(60_000)
        runCurrent()
        assertFalse(detected)
        assertTrue(probe.callTimes.size > 5)
        job.cancel()
    }

    @Test
    fun `204s before the first Portal are ignored but a later Portal arms the watcher`() = runTest {
        val probe = ScriptedProbe(listOf(ok, ok, ok, portal, ok, ok)) { testScheduler.currentTime }
        assertTrue(run(probe))
        assertEquals(6, probe.callTimes.size)
    }

    @Test
    fun `one Validated after a Portal is not enough`() = runTest {
        val probe = ScriptedProbe(listOf(portal, ok, portal)) { testScheduler.currentTime }
        var detected = false
        val job = launch { detected = SignInWatcher(probe = probe::probe, clock = { testScheduler.currentTime }).awaitSignIn() }
        advanceTimeBy(20_000)
        runCurrent()
        assertFalse(detected)
        job.cancel()
    }

    @Test
    fun `a Portal between Validated results resets the streak`() = runTest {
        val probe = ScriptedProbe(listOf(portal, ok, portal, ok, ok)) { testScheduler.currentTime }
        assertTrue(run(probe))
        assertEquals(5, probe.callTimes.size)
    }

    @Test
    fun `an Error resets the streak`() = runTest {
        val probe = ScriptedProbe(listOf(portal, ok, error, ok, ok)) { testScheduler.currentTime }
        assertTrue(run(probe))
        assertEquals(5, probe.callTimes.size)
    }

    @Test
    fun `an Error does not count as having seen the portal`() = runTest {
        val probe = ScriptedProbe(listOf(error, ok, ok, ok)) { testScheduler.currentTime }
        var detected = false
        val job = launch { detected = SignInWatcher(probe = probe::probe, clock = { testScheduler.currentTime }).awaitSignIn() }
        advanceTimeBy(60_000)
        runCurrent()
        assertFalse(detected)
        job.cancel()
    }

    @Test
    fun `never detects on Portal-only`() = runTest {
        val probe = ScriptedProbe(listOf(portal)) { testScheduler.currentTime }
        var detected = false
        val job = launch { detected = SignInWatcher(probe = probe::probe, clock = { testScheduler.currentTime }).awaitSignIn() }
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
        val job = launch { detected = SignInWatcher(probe = probe::probe, clock = { testScheduler.currentTime }).awaitSignIn() }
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
        val probe = ScriptedProbe(listOf(portal, ok)) { testScheduler.currentTime }
        run(probe, SignInWatcher(probe = probe::probe, intervalMs = 2_000, clock = { testScheduler.currentTime }))
        assertEquals(listOf(0L, 2_000L, 4_000L), probe.callTimes)
    }

    @Test
    fun `interval backs off after the first minute`() = runTest {
        val probe = ScriptedProbe(listOf(portal)) { testScheduler.currentTime }
        val watcher = SignInWatcher(
            probe = probe::probe, intervalMs = 2_000, slowIntervalMs = 5_000,
            slowAfterMs = 10_000, maxDurationMs = 30_000, clock = { testScheduler.currentTime },
        )
        val job = launch { watcher.awaitSignIn() }
        advanceTimeBy(40_000)
        runCurrent()
        job.cancel()
        assertEquals(listOf(0L, 2_000L, 4_000L, 6_000L, 8_000L, 10_000L, 15_000L, 20_000L, 25_000L, 30_000L), probe.callTimes)
    }

    @Test
    fun `gives up after the maximum duration and reports false`() = runTest {
        val probe = ScriptedProbe(listOf(portal)) { testScheduler.currentTime }
        val watcher = SignInWatcher(probe = probe::probe, maxDurationMs = 10_000, clock = { testScheduler.currentTime })
        var result: Boolean? = null
        val job = launch { result = watcher.awaitSignIn() }
        advanceTimeBy(60_000)
        runCurrent()
        job.cancel()
        assertEquals(false, result)
        assertTrue(probe.callTimes.last() <= 10_000)
    }

    @Test
    fun `progress carries across restarts so a sign-in cleared while stopped is detected`() = runTest {
        val probe = ScriptedProbe(listOf(portal, ok, ok)) { testScheduler.currentTime }
        val watcher = SignInWatcher(probe = probe::probe, clock = { testScheduler.currentTime })
        // First stint sees the portal, then the screen stops (cancelled).
        val first = launch { watcher.awaitSignIn() }
        advanceTimeBy(1)
        runCurrent()
        first.cancel()
        assertEquals(1, probe.callTimes.size)
        // Back in the foreground: a fresh call, two 204s must now count.
        assertTrue(watcher.awaitSignIn())
        assertEquals(3, probe.callTimes.size)
    }

    @Test
    fun `the budget is total across restarts and an exhausted watcher stays exhausted`() = runTest {
        val probe = ScriptedProbe(listOf(portal)) { testScheduler.currentTime }
        val watcher = SignInWatcher(probe = probe::probe, maxDurationMs = 10_000, clock = { testScheduler.currentTime })
        val first = launch { watcher.awaitSignIn() }
        advanceTimeBy(6_000)
        runCurrent()
        first.cancel()
        assertFalse(watcher.awaitSignIn())
        assertTrue(testScheduler.currentTime <= 10_000)
        val calls = probe.callTimes.size
        assertFalse(watcher.awaitSignIn())
        assertEquals(calls, probe.callTimes.size)
    }

    @Test
    fun `probe time counts against the budget`() = runTest {
        val times = mutableListOf<Long>()
        val slow: suspend () -> ProbeResult = {
            times.add(testScheduler.currentTime)
            delay(4_000)
            portal
        }
        val watcher = SignInWatcher(probe = slow, intervalMs = 2_000, maxDurationMs = 10_000, clock = { testScheduler.currentTime })
        assertFalse(watcher.awaitSignIn())
        assertEquals(listOf(0L, 6_000L), times)
        assertTrue(testScheduler.currentTime <= 10_000)
    }

    @Test
    fun `reports how many probes it took and when the portal was seen`() = runTest {
        val probe = ScriptedProbe(listOf(ok, portal, ok, ok)) { testScheduler.currentTime }
        val watcher = SignInWatcher(probe = probe::probe, clock = { testScheduler.currentTime })
        assertTrue(watcher.awaitSignIn())
        assertEquals(4, watcher.probeCount)
        assertEquals(2, watcher.portalSeenAtProbe)
    }
}
