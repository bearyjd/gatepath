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
import java.util.concurrent.CountDownLatch
import kotlin.concurrent.thread

@OptIn(ExperimentalCoroutinesApi::class)
class HandoffSessionTest {

    private var now = 0L
    private val completed = mutableListOf<PortalSession.Completed>()
    private val confined = mutableListOf<Boolean>()

    private fun session(clock: () -> Long = { now }) = HandoffSession(
        clock = clock,
        utcNow = { "2026-12-23T12:00:00Z" },
        onCompleted = { session, wasConfined ->
            completed += session
            confined += wasConfined
        },
    )

    private fun reasons() = completed.map { it.closeReason }

    @Test
    fun `the limit closes an open session once`() = runTest {
        val session = session { currentTime }
        assertTrue(session.open(URL, confined = true))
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
        session.open(URL, confined = true)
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
        session.open(URL, confined = true)
        now = HandoffSession.LIMIT_MS - 1
        assertFalse(session.open(URL, confined = true))
        now = HandoffSession.LIMIT_MS
        session.expireIfDue()
        assertEquals(listOf(CloseReason.TIMEOUT), reasons())
    }

    @Test
    fun `sign-in stops the limit and later exits add nothing`() = runTest {
        val session = session { currentTime }
        session.open(URL, confined = true)
        val waiting = launch { session.awaitLimit() }
        session.signedIn()
        session.dismiss()
        advanceTimeBy(HandoffSession.LIMIT_MS + 1)
        assertTrue(waiting.isCompleted)
        assertEquals(listOf(CloseReason.PORTAL_COMPLETED), reasons())
        assertFalse("a finished session must not reopen", session.open(URL, confined = true))
    }

    @Test
    fun `counts reach the completed session and stop when it ends`() {
        val session = session()
        session.recordNavigation() // before the page opens: ignored
        session.open(URL, confined = true)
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

    @Test
    fun `the limit is ten minutes`() = assertEquals(600_000L, HandoffSession.LIMIT_MS)

    @Test
    fun `waking before the limit waits again`() = runTest {
        val session = session { currentTime / 2 }
        session.open(URL, confined = true)
        val waiting = launch { session.awaitLimit() }
        advanceTimeBy(HandoffSession.LIMIT_MS + 1)
        assertTrue(session.isActive)
        advanceTimeBy(HandoffSession.LIMIT_MS)
        assertTrue(waiting.isCompleted)
        assertEquals(listOf(CloseReason.TIMEOUT), reasons())
    }

    @Test
    fun `a sign-in counts however late it is noticed`() {
        val session = session()
        session.open(URL, confined = true)
        now = HandoffSession.LIMIT_MS + 1
        session.signedIn()
        assertEquals(listOf(CloseReason.PORTAL_COMPLETED), reasons())
    }

    @Test
    fun `closing the screen after the limit passed is a timeout`() {
        val session = session()
        session.open(URL, confined = true)
        now = HandoffSession.LIMIT_MS
        session.dismiss()
        assertEquals(listOf(CloseReason.TIMEOUT), reasons())
    }

    @Test
    fun `counts from several threads are all kept`() {
        val session = session()
        session.open(URL, confined = true)
        val start = CountDownLatch(1)
        val threads = List(8) {
            thread {
                start.await()
                repeat(20_000) { session.recordResource() }
            }
        }
        start.countDown()
        threads.forEach { it.join() }
        session.dismiss()
        assertEquals(160_000, completed.single().blockedResourceRequests)
    }

    @Test
    fun `a session is confined only if every showing of its page was`() {
        listOf(
            listOf(true) to true,
            listOf(true, true) to true,
            listOf(true, false) to false,
            listOf(true, false, true) to false,
            listOf(false, true) to false,
        ).forEach { (showings, expected) ->
            confined.clear()
            val session = session()
            showings.forEach { session.open(URL, confined = it) }
            session.dismiss()
            assertEquals("$showings", listOf(expected), confined)
        }
    }

    private companion object {
        const val URL = "http://portal.test/login"
    }
}
