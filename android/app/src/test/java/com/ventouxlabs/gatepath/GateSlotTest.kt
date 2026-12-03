package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.ui.BlankUrl
import com.ventouxlabs.gatepath.ui.GateSlot
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Pure-JVM tests for [GateSlot]: which lease gate the sign-in WebView's
 * request interceptor checks, across a network replacement, and which blank
 * page's completion may publish a held-back gate.
 */
class GateSlotTest {

    private class Gate(val name: String)

    @Test
    fun `the first gate is published at once`() {
        val slot = GateSlot<Gate>()
        val gate = Gate("first")

        slot.publishNow(gate)

        assertSame(gate, slot.get())
    }

    @Test
    fun `clear unpublishes and hands back the old gate`() {
        val slot = GateSlot<Gate>()
        val gate = Gate("first")
        slot.publishNow(gate)

        assertSame(gate, slot.clear())
        assertNull(slot.get())
    }

    @Test
    fun `a replacement gate is not visible to the old document until the latest blank commits`() {
        val slot = GateSlot<Gate>()
        slot.publishNow(Gate("old"))
        slot.clear()
        val generation = slot.blankRequested()
        val replacement = Gate("new")

        slot.publishAfterBlank(replacement)

        // A late request from the old document must see no gate at all, not
        // the replacement's held pin.
        assertNull(slot.get())
        assertNull(slot.publishPendingIfBlank())
        assertTrue(slot.onBlankFinished(generation))
        assertSame(replacement, slot.publishPendingIfBlank())
        assertSame(replacement, slot.get())
    }

    @Test
    fun `a stale blank completion does not count`() {
        val slot = GateSlot<Gate>()
        val stale = slot.blankRequested()
        slot.navigationStarted()
        val latest = slot.blankRequested()
        slot.publishAfterBlank(Gate("pending"))

        assertFalse(slot.onBlankFinished(stale))
        assertFalse(slot.isBlankCommitted)
        assertNull(slot.publishPendingIfBlank())
        assertNull(slot.get())
        assertTrue(slot.onBlankFinished(latest))
    }

    @Test
    fun `a duplicate completion after publishing publishes nothing more`() {
        val slot = GateSlot<Gate>()
        val generation = slot.blankRequested()
        val first = Gate("first")
        slot.publishAfterBlank(first)
        slot.onBlankFinished(generation)
        assertSame(first, slot.publishPendingIfBlank())

        slot.onBlankFinished(generation)

        assertNull(slot.publishPendingIfBlank())
        assertSame(first, slot.get())
    }

    @Test
    fun `a navigation after the blank committed un-commits it`() {
        val slot = GateSlot<Gate>()
        slot.onBlankFinished(slot.blankRequested())
        assertTrue(slot.isBlankCommitted)

        slot.navigationStarted()

        assertFalse(slot.isBlankCommitted)
    }

    @Test
    fun `clear drops a pending gate so a later blank cannot publish it`() {
        val slot = GateSlot<Gate>()
        val generation = slot.blankRequested()
        slot.publishAfterBlank(Gate("pending"))

        slot.clear()
        slot.onBlankFinished(generation)

        assertNull(slot.publishPendingIfBlank())
        assertNull(slot.get())
    }

    @Test
    fun `blank urls carry their generation and nothing else parses as one`() {
        assertEquals(12L, BlankUrl.generationOf(BlankUrl.forGeneration(12)))
        assertNull(BlankUrl.generationOf("about:blank"))
        assertNull(BlankUrl.generationOf("about:blank#gatepath-"))
        assertNull(BlankUrl.generationOf("https://portal.example/#gatepath-3"))
        assertNull(BlankUrl.generationOf(null))
        assertTrue(BlankUrl.isBlank("about:blank"))
        assertTrue(BlankUrl.isBlank(BlankUrl.forGeneration(1)))
        assertFalse(BlankUrl.isBlank("about:blank#other"))
    }
}
