package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.network.LeaseOpen
import com.ventouxlabs.gatepath.network.LeaseRestore
import com.ventouxlabs.gatepath.network.NetworkBinder
import com.ventouxlabs.gatepath.network.PinGate
import com.ventouxlabs.gatepath.network.PortalLeaseGate
import com.ventouxlabs.gatepath.network.ProcessBinding
import com.ventouxlabs.gatepath.ui.BlankUrl
import com.ventouxlabs.gatepath.ui.PinEvents
import com.ventouxlabs.gatepath.ui.PinLifecycle
import com.ventouxlabs.gatepath.ui.PinPage
import com.ventouxlabs.gatepath.ui.PinRecovery
import com.ventouxlabs.gatepath.ui.PinScheduler
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Pure-JVM tests for [PinLifecycle]: the sign-in WebView's pin sequencing
 * (issue #189), with a recording page, a manual clock and a real
 * [ProcessBinding] over a fake binder.
 */
class PinLifecycleTest {

    private data class Net(val id: Int)

    private class FakeBinder : NetworkBinder<Net> {
        val calls = mutableListOf<Net?>()
        private var bound: Net? = null
        var refused: Net? = null

        override fun bind(network: Net?): Boolean {
            calls.add(network)
            if (network != null && network == refused) return false
            bound = network
            return true
        }

        override fun current(): Net? = bound
    }

    /** Records every page operation; [onBlank] runs inside loadBlank, to observe state at that instant. */
    private class FakePage : PinPage {
        val ops = mutableListOf<String>()
        var onBlank: () -> Unit = {}
        var blankThrows = false

        override fun load(url: String) {
            ops.add("load $url")
        }

        override fun loadBlank(blankUrl: String) {
            ops.add("blank $blankUrl")
            onBlank()
            if (blankThrows) throw IllegalStateException("simulated WebView failure")
        }

        override fun stopLoading() {
            ops.add("stop")
        }

        override fun pauseTimers() {
            ops.add("pause")
        }

        override fun resumeTimers() {
            ops.add("resume")
        }

        val loads get() = ops.filter { it.startsWith("load ") }
        val lastBlankUrl get() = ops.last { it.startsWith("blank ") }.removePrefix("blank ")
    }

    private class FakeEvents : PinEvents {
        val failures = mutableListOf<String>()
        var openRefusals = 0

        override fun openRefused() {
            openRefusals++
        }

        override fun failedClosed(detail: String) {
            failures.add(detail)
        }

        override fun restored(trigger: String) = Unit

        override fun loadSkipped(reason: String) = Unit
    }

    /** A manual clock: tasks run only when [advance] passes their due time. */
    private class FakeScheduler : PinScheduler {
        private class Task(val due: Long, val action: () -> Unit, var cancelled: Boolean = false)

        private val tasks = mutableListOf<Task>()
        var now = 0L
        var cancels = 0

        override fun schedule(delayMs: Long, action: () -> Unit): () -> Unit {
            val task = Task(now + delayMs, action)
            tasks.add(task)
            return {
                if (!task.cancelled && task in tasks) cancels++
                task.cancelled = true
            }
        }

        fun advance(ms: Long) {
            val until = now + ms
            while (true) {
                val next = tasks.filter { !it.cancelled && it.due <= until }.minByOrNull { it.due } ?: break
                tasks.remove(next)
                now = next.due
                next.action()
            }
            now = until
        }
    }

    /** A gate whose answers the test sets directly. */
    private class FakeGate(
        var held: Boolean,
        var restore: LeaseRestore,
        private val log: MutableList<String>? = null,
    ) : PinGate {
        var opens = 0
        var closes = 0
        var openResult: LeaseOpen? = null
        override val isHeld: Boolean get() = held
        override fun open(): LeaseOpen {
            opens++
            return openResult ?: if (held) LeaseOpen.GRANTED else LeaseOpen.REFUSED
        }
        override fun restoreIfLost(): LeaseRestore {
            log?.add("restore")
            return restore
        }
        override fun close() {
            log?.add("close")
            closes++
            held = false
        }
    }

    private val wifi = Net(1)
    private val binder = FakeBinder()
    private val binding = ProcessBinding(binder)
    private val page = FakePage()
    private val events = FakeEvents()
    private val scheduler = FakeScheduler()
    private var url = "https://portal.example/"
    private val pin = PinLifecycle(page, scheduler, events) { url }

    private fun gate(network: Net = wifi) = PortalLeaseGate(binding, network) { pin.leaseDropped() }

    /** A started screen showing the portal over [first]. */
    private fun loaded(first: PinGate = gate()): PinGate {
        pin.onStart()
        pin.attachNetwork(first)
        return first
    }

    @Test
    fun `the first network is published at once and loaded`() {
        val first = loaded()

        assertSame(first, pin.slot.get())
        assertEquals(listOf("load https://portal.example/"), page.loads)
        assertEquals(url, pin.lastLoadedUrl)
    }

    @Test
    fun `a network attached while the screen is stopped does not bind until ON_START`() {
        val first = gate()

        pin.attachNetwork(first)

        assertEquals(emptyList<Net?>(), binder.calls)
        assertTrue(page.loads.isEmpty())

        pin.onStart()

        assertEquals(listOf<Net?>(wifi), binder.calls)
        assertTrue(first.isHeld)
        assertEquals(1, page.loads.size)
    }

    @Test
    fun `ON_START after an immediate open does not open twice`() {
        val fake = FakeGate(held = true, restore = LeaseRestore.STILL_HELD)
        pin.onStart()
        pin.attachNetwork(fake)

        pin.onStop()
        pin.onStart()

        assertEquals(1, fake.opens)
    }

    @Test
    fun `ON_STOP blanks the page while the pin is still held, before any release`() {
        val first = loaded()
        var heldAtBlank: Boolean? = null
        page.onBlank = { heldAtBlank = first.isHeld }

        pin.onStop()

        assertEquals(true, heldAtBlank)
        assertTrue(page.ops.last().startsWith("blank about:blank#gatepath-"))
    }

    @Test
    fun `a stopped screen comes back to a held pin and reloads`() {
        loaded()
        pin.onStop()

        pin.onStart()

        assertEquals(2, page.loads.size)
    }

    @Test
    fun `dispose unpublishes, then blanks, then closes the lease`() {
        val first = loaded()
        var stateAtBlank: Pair<Any?, Boolean>? = null
        page.onBlank = { stateAtBlank = pin.slot.get() to first.isHeld }

        pin.detachNetwork()

        assertEquals(null to true, stateAtBlank)
        assertFalse(first.isHeld)
        assertNull(binding.current())
    }

    @Test
    fun `dispose closes the lease even if blanking throws`() {
        val first = loaded()
        page.blankThrows = true

        val thrown = runCatching { pin.detachNetwork() }.exceptionOrNull()

        assertTrue(thrown is IllegalStateException)
        assertFalse(first.isHeld)
        assertNull(binding.current())
    }

    @Test
    fun `a replacement gate is published only when the dispose blank commits, then loads`() {
        loaded()
        pin.detachNetwork()
        val blank = page.lastBlankUrl
        val replacement = gate(Net(2))

        pin.attachNetwork(replacement)
        assertNull(pin.slot.get())

        pin.onPageFinished(blank)

        assertSame(replacement, pin.slot.get())
        assertEquals(2, page.loads.size)
    }

    @Test
    fun `a stale blank completion does not publish the replacement`() {
        loaded()
        pin.onStop()
        val staleBlank = page.lastBlankUrl
        pin.onStart() // reloads the portal
        pin.detachNetwork()
        pin.attachNetwork(gate(Net(2)))

        pin.onPageFinished(staleBlank)
        pin.onPageFinished("about:blank")

        assertNull(pin.slot.get())
        assertEquals(2, page.loads.size)
    }

    @Test
    fun `a blank completing after ON_STOP publishes nothing until ON_START`() {
        loaded()
        pin.detachNetwork()
        val blank = page.lastBlankUrl
        val replacement = gate(Net(2))
        pin.attachNetwork(replacement)
        pin.onStop()

        pin.onPageFinished(blank)

        assertNull(pin.slot.get())
        assertEquals(1, page.loads.size)

        pin.onStart()

        assertSame(replacement, pin.slot.get())
        assertEquals(2, page.loads.size)
    }

    @Test
    fun `a replacement whose blank never commits fails closed after the deadline and releases its lease`() {
        loaded()
        pin.detachNetwork()
        val replacement = gate(Net(2))
        pin.attachNetwork(replacement)
        assertTrue(replacement.isHeld)

        scheduler.advance(PinLifecycle.BLANK_DEADLINE_MS - 1)
        assertTrue(events.failures.isEmpty())
        scheduler.advance(1)

        assertEquals(1, events.failures.size)
        assertFalse(replacement.isHeld)
        assertNull(pin.slot.get())
        assertTrue(pin.pinLost)
    }

    @Test
    fun `the deadline is cancelled once the blank commits`() {
        loaded()
        pin.detachNetwork()
        val blank = page.lastBlankUrl
        pin.attachNetwork(gate(Net(2)))
        pin.onPageFinished(blank)

        assertEquals(1, scheduler.cancels)
        scheduler.advance(PinLifecycle.BLANK_DEADLINE_MS * 2)

        assertTrue(events.failures.isEmpty())
    }

    @Test
    fun `a refused main-frame load remembered while a replacement is pending does not blank the new page later`() {
        loaded()
        pin.detachNetwork()
        val blank = page.lastBlankUrl
        pin.attachNetwork(gate(Net(2)))
        pin.requestRefused(mainFrame = true)
        scheduler.advance(0) // no published gate: the re-check does nothing
        pin.onPageFinished(blank) // publishes and loads the portal
        page.ops.clear()

        pin.onResume()

        assertTrue(page.ops.none { it.startsWith("blank ") })
        assertTrue(page.loads.isEmpty())
    }

    @Test
    fun `a non-blank page starting while the pin is not held is stopped and blanked`() {
        loaded()
        binding.releaseAll()
        page.ops.clear()

        assertFalse(pin.onPageStarted("https://portal.example/next"))

        assertTrue(page.ops.any { it.startsWith("blank ") })
    }

    @Test
    fun `a non-blank page starting while the screen is stopped is blanked`() {
        loaded()
        pin.onStop()
        val blanksBefore = page.ops.count { it.startsWith("blank ") }

        assertFalse(pin.onPageStarted("https://portal.example/next"))

        assertEquals(blanksBefore + 1, page.ops.count { it.startsWith("blank ") })
    }

    @Test
    fun `a page starting with the pin held on a started screen goes ahead`() {
        loaded()

        assertTrue(pin.onPageStarted("https://portal.example/next"))
        assertTrue(pin.onPageStarted(BlankUrl.forGeneration(99)))
    }

    @Test
    fun `contention is retried at most the cap, then fails closed`() {
        val fake = FakeGate(held = true, restore = LeaseRestore.STILL_HELD)
        loaded(fake)
        fake.held = false
        fake.restore = LeaseRestore.UNAVAILABLE

        pin.requestRefused(mainFrame = false)
        scheduler.advance(0)
        scheduler.advance(PinLifecycle.CONTENTION_RETRY_MS * (PinRecovery.MAX_CONTENTION_RETRIES - 1))
        assertTrue(events.failures.isEmpty())
        scheduler.advance(PinLifecycle.CONTENTION_RETRY_MS)

        assertEquals(1, events.failures.size)
        assertTrue(pin.pinLost)
        assertEquals(1, fake.closes)
    }

    @Test
    fun `a refused main-frame load is blanked and reloaded once the pin is back`() {
        val fake = FakeGate(held = true, restore = LeaseRestore.STILL_HELD)
        loaded(fake)
        page.ops.clear()

        pin.requestRefused(mainFrame = true)
        scheduler.advance(0)

        assertTrue(page.ops.first().startsWith("blank "))
        assertEquals(listOf("load https://portal.example/"), page.loads)
    }

    @Test
    fun `a dropped lease blanks at once and fails closed when the re-pin is refused`() {
        val first = loaded()
        requireNotNull(binding.acquire(Net(3))).also { top ->
            binder.refused = wifi
            binding.release(top)
        }
        assertFalse(first.isHeld)
        page.ops.clear()

        scheduler.advance(0)

        assertTrue(page.ops.first().startsWith("blank "))
        assertEquals(1, events.failures.size)
        assertTrue(page.loads.isEmpty())
    }

    @Test
    fun `a dropped lease while stopped blanks but never re-acquires`() {
        val first = loaded()
        pin.onStop()
        val top = requireNotNull(binding.acquire(Net(3)))
        binder.refused = wifi
        binding.release(top)
        binder.calls.clear()

        scheduler.advance(0)

        assertEquals(emptyList<Net?>(), binder.calls)
        assertFalse(first.isHeld)
        assertTrue(events.failures.isEmpty())
    }

    @Test
    fun `a url change while stopped is not loaded until the screen starts`() {
        loaded()
        pin.onStop()
        url = "https://portal.example/other"

        assertFalse(pin.loadPortal())
        assertEquals(1, page.loads.size)

        pin.onStart()

        assertEquals("load https://portal.example/other", page.loads.last())
    }

    @Test
    fun `a reload without a held pin loads nothing`() {
        loaded()
        binding.releaseAll()

        assertFalse(pin.loadPortal())
        assertEquals(1, page.loads.size)
    }

    @Test
    fun `an open refused at attach reports it and loads nothing`() {
        binder.refused = wifi

        loaded()

        assertEquals(1, events.openRefusals)
        assertTrue(pin.pinLost)
        assertTrue(page.loads.isEmpty())
    }

    @Test
    fun `requests are allowed only through a held, published gate`() {
        assertFalse(pin.requestAllowed("https://portal.example/"))
        loaded()
        assertTrue(pin.requestAllowed("https://portal.example/"))
        binding.releaseAll()
        assertFalse(pin.requestAllowed("https://portal.example/"))
        assertTrue(pin.requestAllowed(BlankUrl.forGeneration(1)))
    }

    @Test
    fun `a recheck with the pin not held blanks the page before it tries to re-acquire`() {
        val fake = FakeGate(held = true, restore = LeaseRestore.STILL_HELD, log = page.ops)
        pin.onStart()
        pin.attachNetwork(fake)
        page.ops.clear()
        fake.held = false
        fake.restore = LeaseRestore.UNAVAILABLE

        pin.onResume()

        val order = page.ops.filter { it.startsWith("blank ") || it == "restore" }
        assertEquals(listOf("blank", "restore"), order.map { it.substringBefore(' ') })
    }

    @Test
    fun `a page that starts allowed before the requested blank commits is blanked again at ON_STOP`() {
        val fake = FakeGate(held = true, restore = LeaseRestore.STILL_HELD)
        pin.onStart()
        pin.attachNetwork(fake)
        // Contention: the page is blanked (requested, not yet committed).
        fake.held = false
        fake.restore = LeaseRestore.UNAVAILABLE
        pin.onResume()
        // The pin is held again and the page itself starts a non-blank main-frame load.
        fake.held = true
        assertTrue(pin.onPageStarted("https://portal.example/next"))
        page.ops.clear()

        pin.onStop()

        assertTrue(page.ops.any { it.startsWith("blank ") })
    }

    @Test
    fun `detach blanks, pauses timers, then closes the lease`() {
        val fake = FakeGate(held = true, restore = LeaseRestore.STILL_HELD, log = page.ops)
        pin.onStart()
        pin.attachNetwork(fake)
        page.ops.clear()

        pin.detachNetwork()

        val order = page.ops.filter { it.startsWith("blank ") || it == "pause" || it == "close" }
        assertEquals(listOf("blank", "pause", "close"), order.map { it.substringBefore(' ') })
    }

    @Test
    fun `after dispose a late lease drop or refused request touches nothing`() {
        loaded()
        pin.detachNetwork()
        page.ops.clear()

        pin.leaseDropped()
        pin.requestRefused(mainFrame = true)
        scheduler.advance(0)

        assertTrue(page.ops.isEmpty())
        assertTrue(events.failures.isEmpty())
    }

    @Test
    fun `a lease drop or refused request queued before dispose touches nothing once disposed`() {
        loaded()
        pin.leaseDropped()
        pin.requestRefused(mainFrame = true)
        pin.detachNetwork()
        page.ops.clear()

        scheduler.advance(0)

        assertTrue(page.ops.isEmpty())
    }

    @Test
    fun `after the screen is detached a late lease drop or refused request touches nothing`() {
        loaded()
        pin.onScreenDetached()
        page.ops.clear()

        pin.leaseDropped()
        pin.requestRefused(mainFrame = true)
        scheduler.advance(0)

        assertTrue(page.ops.isEmpty())
    }

    @Test
    fun `a replacement network after dispose is guarded normally again`() {
        loaded()
        pin.detachNetwork()
        val blank = page.lastBlankUrl
        pin.attachNetwork(gate(Net(2)))
        pin.onPageFinished(blank)
        page.ops.clear()

        pin.leaseDropped()
        scheduler.advance(0)

        assertTrue(page.ops.any { it.startsWith("blank ") })
    }

    @Test
    fun `failing closed blanks, pauses timers, then closes the lease`() {
        val fake = FakeGate(held = true, restore = LeaseRestore.REFUSED, log = page.ops)
        pin.onStart()
        pin.attachNetwork(fake)
        fake.held = false
        page.ops.clear()

        pin.onResume()

        val order = page.ops.dropWhile { it != "restore" }.filter { it.startsWith("blank ") || it == "pause" || it == "close" }
        assertEquals(listOf("blank", "pause", "close"), order.map { it.substringBefore(' ') })
    }

    // --- The background watchdog's suspend/resume, in either order against the screen's re-check ---

    @Test
    fun `app resume before the screen's ON_START re-check reloads once with one acquire`() {
        loaded()
        pin.onStop()
        binding.suspendBinding()
        assertFalse(pin.requestAllowed(url))

        binding.resumeBinding()
        pin.onStart()
        pin.onResume()
        scheduler.advance(PinLifecycle.CONTENTION_RETRY_MS * 3)

        assertEquals(2, page.loads.size)
        assertTrue(events.failures.isEmpty())
        assertTrue(pin.requestAllowed(url))
        assertEquals(listOf(wifi, null, wifi), binder.calls)
    }

    @Test
    fun `the screen's ON_START re-check before the app resume waits blank, then reloads once with one acquire`() {
        loaded()
        pin.onStop()
        binding.suspendBinding()

        pin.onStart()
        // Suspended: nothing loads and nothing is allowed out until the resume binds the pin.
        assertEquals(1, page.loads.size)
        assertFalse(pin.requestAllowed(url))
        assertTrue(page.ops.last().startsWith("blank "))

        binding.resumeBinding()
        pin.onResume()
        scheduler.advance(PinLifecycle.CONTENTION_RETRY_MS * 3)

        assertEquals(2, page.loads.size)
        assertTrue(events.failures.isEmpty())
        assertTrue(pin.requestAllowed(url))
        assertEquals(listOf(wifi, null, wifi), binder.calls)
    }

    @Test
    fun `a screen started while the app is still suspended loads only after the resume`() {
        binding.suspendBinding()
        pin.onStart()
        pin.attachNetwork(gate())

        assertEquals(0, events.openRefusals)
        assertTrue(page.loads.isEmpty())
        assertFalse(pin.requestAllowed(url))

        binding.resumeBinding()
        pin.onResume()

        assertEquals(listOf("load https://portal.example/"), page.loads)
        assertTrue(events.failures.isEmpty())
        assertEquals(listOf(null, wifi), binder.calls)
    }

    @Test
    fun `a resume refused while the screen waits blank fails closed`() {
        loaded()
        pin.onStop()
        binding.suspendBinding()
        pin.onStart()
        binder.refused = wifi

        binding.resumeBinding()
        scheduler.advance(0)

        assertEquals(1, page.loads.size)
        assertEquals(1, events.failures.size)
        assertFalse(pin.requestAllowed(url))
    }

    @Test
    fun `a screen started during a probe's borrow waits blank and loads once it ends`() = runTest {
        binding.borrow(Net(3)) {
            pin.onStart()
            pin.attachNetwork(gate())
        }

        assertEquals(0, events.openRefusals)
        assertFalse(pin.pinLost)
        assertTrue(page.loads.isEmpty())
        assertFalse(pin.requestAllowed(url))

        scheduler.advance(PinLifecycle.CONTENTION_RETRY_MS)

        assertEquals(listOf("load https://portal.example/"), page.loads)
        assertTrue(events.failures.isEmpty())
        assertTrue(pin.requestAllowed(url))
    }

    @Test
    fun `a session that ended while the screen was stopped does not reload on return`() {
        var active = true
        val gated = PinLifecycle(page, scheduler, events, sessionActive = { active }) { url }
        gated.onStart()
        gated.attachNetwork(gate())
        assertEquals(1, page.loads.size)

        gated.onStop()
        active = false
        gated.onStart()
        gated.onResume()

        assertEquals(1, page.loads.size)
        assertFalse(gated.loadPortal())
    }

    @Test
    fun `contention at open that never clears exhausts the retries and fails closed`() {
        val fake = FakeGate(held = false, restore = LeaseRestore.UNAVAILABLE)
        fake.openResult = LeaseOpen.CONTENDED
        pin.onStart()
        pin.attachNetwork(fake)

        scheduler.advance((PinRecovery.MAX_CONTENTION_RETRIES + 1) * PinLifecycle.CONTENTION_RETRY_MS)

        assertEquals(0, events.openRefusals)
        assertEquals(1, events.failures.size)
        assertEquals(1, fake.closes)
        assertTrue(pin.pinLost)
        assertTrue(page.loads.isEmpty())
    }
}
