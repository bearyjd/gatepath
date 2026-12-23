package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.ui.PageCloser
import org.junit.Assert.assertEquals
import org.junit.Test

class PageCloserTest {
    private val log = mutableListOf<String>()
    private val queue = mutableListOf<Pair<Long, () -> Unit>>()
    private var now = 0L
    private var anotherOpen = false
    private val closer = PageCloser(
        schedule = { delay, action -> queue += (now + delay) to action },
        destroy = { log += "destroy@$now" },
        wipe = { log += "wipe@$now" },
        anotherOpen = { anotherOpen },
    )

    private fun runUntil(end: Long) {
        while (true) {
            val next = queue.filter { it.first <= end }.minByOrNull { it.first } ?: break
            queue.remove(next)
            now = next.first
            next.second()
        }
        now = end
    }

    @Test
    fun `destroys once the blank commits, never inside its callback, then wipes`() {
        closer.start()
        runUntil(300)
        assertEquals(emptyList<String>(), log)
        closer.blankCommitted()
        assertEquals(emptyList<String>(), log)
        closer.blankCommitted()
        runUntil(10_000)
        assertEquals(listOf("destroy@300", "wipe@1300"), log)
    }

    @Test
    fun `a page that never goes blank is destroyed at the deadline`() {
        closer.start()
        runUntil(10_000)
        assertEquals(listOf("destroy@2000", "wipe@3000"), log)
    }

    @Test
    fun `a sign-in page opened meanwhile keeps its cookies`() {
        closer.start()
        runUntil(2_500)
        anotherOpen = true
        runUntil(10_000)
        assertEquals(listOf("destroy@2000"), log)
    }
}
