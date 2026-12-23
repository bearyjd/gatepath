package com.ventouxlabs.gatepath.session

import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.currentTime
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class HandoffSessionTest {

    private var now = 0L
    private val completed = mutableListOf<PortalSession.Completed>()

    private fun session(clock: () -> Long = { now }) = HandoffSession(
        clock = clock,
        utcNow = { "2026-12-23T12:00:00Z" },
        onCompleted = { completed += it },
    )

    private fun reasons() = completed.map { it.closeReason }

    @Test
    fun `the limit closes an open session once`() = runTest {
        val session = session { currentTime }
        assertTrue(session.open(URL))
        val waiting = launch { session.awaitLimit() }
        advanceTimeBy(HandoffSession.LIMIT_MS)
        assertTrue(session.isActive)
        runCurrent()
        assertFalse(session.isActive)
        assertTrue(waiting.isCompleted)
        session.dismiss()
        assertEquals(listOf(CloseReason.TIMEOUT), reasons())
    }

    @Test
    fun `time the device slept counts, even though the delay did not run`() {
        val session = session()
        session.open(URL)
        now = HandoffSession.LIMIT_MS - 1
        session.expireIfDue()
        assertTrue(session.isActive)
        now = HandoffSession.LIMIT_MS
        session.expireIfDue()
        assertEquals(listOf(CloseReason.TIMEOUT), reasons())
    }

    @Test
    fun `showing the page again does not restart the limit`() {
        val session = session()
        session.open(URL)
        now = HandoffSession.LIMIT_MS - 1
        assertFalse(session.open(URL))
        now = HandoffSession.LIMIT_MS
        session.expireIfDue()
        assertEquals(listOf(CloseReason.TIMEOUT), reasons())
    }

    @Test
    fun `sign-in stops the limit and later exits add nothing`() = runTest {
        val session = session { currentTime }
        session.open(URL)
        val waiting = launch { session.awaitLimit() }
        session.signedIn()
        session.dismiss()
        advanceTimeBy(HandoffSession.LIMIT_MS + 1)
        assertTrue(waiting.isCompleted)
        assertEquals(listOf(CloseReason.PORTAL_COMPLETED), reasons())
        assertFalse("a finished session must not reopen", session.open(URL))
    }

    @Test
    fun `counts reach the completed session and stop when it ends`() {
        val session = session()
        session.recordNavigation() // before the page opens: ignored
        session.open(URL)
        repeat(2) { session.recordNavigation() }
        repeat(3) { session.recordResource() }
        session.recordTlsCertErrorBypassed()
        session.dismiss()
        session.recordNavigation()
        val done = completed.single()
        assertEquals(CloseReason.USER_DISMISSED, done.closeReason)
        assertEquals(URL, done.portalUrl)
        assertEquals(2, done.blockedNavigationAttempts)
        assertEquals(3, done.blockedResourceRequests)
        assertEquals(1, done.tlsCertErrorsBypassed)
    }

    @Test
    fun `a screen that never showed a page completes nothing`() {
        val session = session()
        session.expireIfDue()
        session.signedIn()
        session.dismiss()
        assertTrue(completed.isEmpty())
    }

    private companion object {
        const val URL = "http://portal.test/login"
    }
}
