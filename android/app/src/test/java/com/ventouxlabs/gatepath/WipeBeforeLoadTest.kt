package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.ui.WipeBeforeLoad
import org.junit.Assert.assertEquals
import org.junit.Test

class WipeBeforeLoadTest {
    private val loaded = mutableListOf<String>()
    private val gate = WipeBeforeLoad { loaded += it }

    @Test
    fun `loads at once when nothing is being wiped`() {
        gate.load("a")
        assertEquals(listOf("a"), loaded)
    }

    @Test
    fun `holds the load until the wipe is done, then sends the latest once`() {
        val done = gate.wipeStarted()
        gate.load("a")
        gate.load("b")
        assertEquals(emptyList<String>(), loaded)
        done()
        done()
        assertEquals(listOf("b"), loaded)
    }

    @Test
    fun `a load cancelled while held never goes out`() {
        val done = gate.wipeStarted()
        gate.load("a")
        gate.cancel()
        done()
        assertEquals(emptyList<String>(), loaded)
    }

    @Test
    fun `waits for every wipe, and a repeated callback does not count twice`() {
        val first = gate.wipeStarted()
        val second = gate.wipeStarted()
        gate.load("a")
        first()
        first()
        assertEquals(emptyList<String>(), loaded)
        second()
        assertEquals(listOf("a"), loaded)
    }
}
