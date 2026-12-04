package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.network.LeaseOpen
import com.ventouxlabs.gatepath.network.LeaseRestore
import com.ventouxlabs.gatepath.network.NetworkBinder
import com.ventouxlabs.gatepath.network.PortalLeaseGate
import com.ventouxlabs.gatepath.network.ProcessBinding
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Pure-JVM tests for [PortalLeaseGate]: a portal WebView's hold on the Wi-Fi
 * pin, and its re-pin after the background watchdog's
 * [ProcessBinding.releaseAll] (issue #189).
 *
 * Uses a plain data class for the network for the same reason as
 * [ProcessBindingTest]: `android.net.Network` cannot be constructed, or
 * compared, under Gradle unit tests.
 */
class PortalLeaseGateTest {

    private data class Net(val id: Int)

    /** Records every bind() call in order; can be told to refuse a network. */
    private class FakeBinder : NetworkBinder<Net> {
        val calls = mutableListOf<Net?>()
        private var bound: Net? = null
        private var refused: Net? = null
        var throwOnCurrent = false

        fun refuse(network: Net?) {
            refused = network
        }

        override fun bind(network: Net?): Boolean {
            calls.add(network)
            if (network != null && network === refused) return false
            bound = network
            return true
        }

        override fun current(): Net? {
            if (throwOnCurrent) throw IllegalStateException("simulated current() failure")
            return bound
        }
    }

    private val wifi = Net(1)

    @Test
    fun `open binds the network and holds the pin`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val gate = PortalLeaseGate(binding, wifi)

        assertEquals(LeaseOpen.GRANTED, gate.open())
        assertTrue(gate.isHeld)
        assertEquals(wifi, binding.current())
    }

    @Test
    fun `a refused open holds nothing and is never retried by restoreIfLost`() {
        val binder = FakeBinder().apply { refuse(wifi) }
        val gate = PortalLeaseGate(ProcessBinding(binder), wifi)

        assertEquals(LeaseOpen.REFUSED, gate.open())
        assertFalse(gate.isHeld)
        val callsAfterOpen = binder.calls.toList()

        // BIND_REFUSED at open is not retryable; coming back to the
        // foreground must not quietly re-pin behind the error panel.
        assertEquals(LeaseRestore.NOT_HELD, gate.restoreIfLost())
        assertEquals(callsAfterOpen, binder.calls)
    }

    @Test
    fun `releaseAll makes the pin no longer held`() {
        val binding = ProcessBinding(FakeBinder())
        val gate = PortalLeaseGate(binding, wifi)
        gate.open()

        binding.releaseAll()

        // The bug in #189: the lease object survives, but the pin is gone.
        assertFalse(gate.isHeld)
        assertNull(binding.current())
    }

    @Test
    fun `restoreIfLost after releaseAll re-pins the network`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val gate = PortalLeaseGate(binding, wifi)
        gate.open()
        binding.releaseAll()

        assertEquals(LeaseRestore.RESTORED, gate.restoreIfLost())
        assertTrue(gate.isHeld)
        assertEquals(wifi, binding.current())
        assertEquals(listOf(wifi, null, wifi), binder.calls)
    }

    @Test
    fun `restoreIfLost on a live pin does nothing`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val gate = PortalLeaseGate(binding, wifi)
        gate.open()

        assertEquals(LeaseRestore.STILL_HELD, gate.restoreIfLost())
        // No second push: a quick screen-off/on that never reached the
        // watchdog leaves exactly one lease and one bind.
        assertEquals(listOf<Net?>(wifi), binder.calls)
        assertTrue(gate.isHeld)
    }

    @Test
    fun `a refused re-pin fails closed and stays closed`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val gate = PortalLeaseGate(binding, wifi)
        gate.open()
        binding.releaseAll()
        // A VPN that came up while Gatepath was in the background, or the
        // Wi-Fi gone: the re-bind is refused.
        binder.refuse(wifi)

        assertEquals(LeaseRestore.REFUSED, gate.restoreIfLost())
        assertFalse(gate.isHeld)
        assertNull(binding.current())

        // A later return to the foreground does not try again behind the
        // fail-closed panel.
        val callsAfterRefusal = binder.calls.toList()
        assertEquals(LeaseRestore.NOT_HELD, gate.restoreIfLost())
        assertEquals(callsAfterRefusal, binder.calls)
    }

    @Test
    fun `only the gate that restores is re-pinned`() {
        val binding = ProcessBinding(FakeBinder())
        val other = Net(2)
        val below = PortalLeaseGate(binding, other)
        val visible = PortalLeaseGate(binding, wifi)
        below.open()
        visible.open()
        binding.releaseAll()

        // Only the visible screen's ON_START restores. A WebView in a stopped
        // activity below must not re-bind itself on top of it.
        assertEquals(LeaseRestore.RESTORED, visible.restoreIfLost())
        assertTrue(visible.isHeld)
        assertFalse(below.isHeld)
        assertEquals(wifi, binding.current())
    }

    @Test
    fun `close after releaseAll does not revive the pin`() {
        val binding = ProcessBinding(FakeBinder())
        val gate = PortalLeaseGate(binding, wifi)
        gate.open()
        binding.releaseAll()

        gate.close()

        assertFalse(gate.isHeld)
        assertNull(binding.current())
    }

    @Test
    fun `restore during a borrow is UNAVAILABLE, and a real refusal afterwards is REFUSED`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val probe = Net(3)
        val gate = PortalLeaseGate(binding, wifi)
        gate.open()
        binding.releaseAll()
        binder.refuse(wifi)

        var result: LeaseRestore? = null
        binding.borrow(probe) {
            // The acquire cannot test the real bind mid-borrow; the gate must
            // not take its word for it, and must not call it a refusal either:
            // the borrow is temporary contention, not an answer.
            result = gate.restoreIfLost()
            assertFalse(gate.isHeld)
        }

        assertEquals(LeaseRestore.UNAVAILABLE, result)
        assertFalse(gate.isHeld)
        // The unverified lease was released, not orphaned on the stack where
        // the borrow's end would have pinned it behind the holder's back.
        assertNull(binding.current())
        // The retry after the borrow gets a real answer: the bind is refused.
        assertEquals(LeaseRestore.REFUSED, gate.restoreIfLost())
        assertEquals(LeaseRestore.NOT_HELD, gate.restoreIfLost())
    }

    @Test
    fun `contention during a restore is retried and then restores`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val gate = PortalLeaseGate(binding, wifi)
        gate.open()
        binding.releaseAll()

        var result: LeaseRestore? = null
        binding.borrow(Net(3)) { result = gate.restoreIfLost() }

        assertEquals(LeaseRestore.UNAVAILABLE, result)
        assertFalse(gate.isHeld)
        assertEquals(LeaseRestore.RESTORED, gate.restoreIfLost())
        assertTrue(gate.isHeld)
        assertEquals(wifi, binding.current())
    }

    @Test
    fun `a live lease while another network is borrowed is UNAVAILABLE, not STILL_HELD`() = runTest {
        val binding = ProcessBinding(FakeBinder())
        val gate = PortalLeaseGate(binding, wifi)
        gate.open()

        var result: LeaseRestore? = null
        binding.borrow(Net(3)) { result = gate.restoreIfLost() }

        assertEquals(LeaseRestore.UNAVAILABLE, result)
        // The lease was kept: the borrow's end re-pins it.
        assertEquals(LeaseRestore.STILL_HELD, gate.restoreIfLost())
        assertTrue(gate.isHeld)
    }

    @Test
    fun `close after contention ends the gate`() = runTest {
        val binding = ProcessBinding(FakeBinder())
        val gate = PortalLeaseGate(binding, wifi)
        gate.open()
        binding.releaseAll()
        binding.borrow(Net(3)) { gate.restoreIfLost() }

        gate.close()

        assertEquals(LeaseRestore.NOT_HELD, gate.restoreIfLost())
        assertFalse(gate.isHeld)
        assertNull(binding.current())
    }

    @Test
    fun `open during a borrow of another network is contention, not a refusal`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val gate = PortalLeaseGate(binding, wifi)

        var opened: LeaseOpen? = null
        binding.borrow(Net(3)) { opened = gate.open() }

        assertEquals(LeaseOpen.CONTENDED, opened)
        assertFalse(gate.isHeld)
        assertNull(binding.current())
        // Still eligible: the retry binds once the borrow has ended.
        assertEquals(LeaseRestore.RESTORED, gate.restoreIfLost())
        assertTrue(gate.isHeld)
        assertEquals(wifi, binding.current())
    }

    @Test
    fun `a refused bind at open outside a borrow is a refusal, not contention`() {
        val binder = FakeBinder().apply { refuse(wifi) }
        val gate = PortalLeaseGate(ProcessBinding(binder), wifi)

        assertEquals(LeaseOpen.REFUSED, gate.open())
        assertEquals(LeaseRestore.NOT_HELD, gate.restoreIfLost())
    }

    @Test
    fun `isHeld is false while a borrow pins another network`() = runTest {
        val binding = ProcessBinding(FakeBinder())
        val gate = PortalLeaseGate(binding, wifi)
        gate.open()

        binding.borrow(Net(3)) { assertFalse(gate.isHeld) }

        assertTrue(gate.isHeld)
    }

    @Test
    fun `a borrow ending with a refused deferred bind leaves the gate not held, then REFUSED`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val gate = PortalLeaseGate(binding, wifi)
        gate.open()

        binding.borrow(Net(3)) {
            // A VPN comes up while the probe holds the slot.
            binder.refuse(wifi)
        }

        // Re-pinning the gate's network at the borrow's end was refused: the
        // gate must not keep claiming the pin, and the process is left where
        // it was (the probe's network), never unbound onto the default route.
        assertFalse(gate.isHeld)
        assertEquals(Net(3), binding.current())
        assertEquals(LeaseRestore.REFUSED, gate.restoreIfLost())
        assertFalse(gate.isHeld)
    }

    @Test
    fun `two gates on the same network hold separate leases`() {
        val binding = ProcessBinding(FakeBinder())
        val first = PortalLeaseGate(binding, wifi)
        val second = PortalLeaseGate(binding, Net(1))
        first.open()
        second.open()

        first.close()

        assertFalse(first.isHeld)
        assertTrue(second.isHeld)
        assertEquals(wifi, binding.current())
    }

    @Test(expected = IllegalStateException::class)
    fun `a second open throws`() {
        val gate = PortalLeaseGate(ProcessBinding(FakeBinder()), wifi)
        gate.open()
        gate.open()
    }

    @Test
    fun `close releases a restored pin`() {
        val binding = ProcessBinding(FakeBinder())
        val gate = PortalLeaseGate(binding, wifi)
        gate.open()
        binding.releaseAll()
        gate.restoreIfLost()

        gate.close()

        assertFalse(gate.isHeld)
        assertNull(binding.current())
        assertEquals(LeaseRestore.NOT_HELD, gate.restoreIfLost())
    }

    @Test
    fun `a refused deferred re-bind tells the gate's holder at once`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        var dropped = 0
        val gate = PortalLeaseGate(binding, wifi) { dropped++ }
        gate.open()

        binding.borrow(Net(3)) { binder.refuse(wifi) }

        assertEquals(1, dropped)
        assertFalse(gate.isHeld)
    }

    @Test
    fun `a live but unbound lease with no borrow in flight is re-acquired, not UNAVAILABLE forever`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val netA = Net(2)
        val gate = PortalLeaseGate(binding, wifi)
        gate.open()
        requireNotNull(binding.acquire(netA))
        val top = requireNotNull(binding.acquire(Net(3)))
        // netA is refused when the top goes: it is dropped, and the gate's
        // lease below is left live but not bound (no fall-through).
        binder.refuse(netA)
        binding.release(top)
        assertFalse(gate.isHeld)

        // No borrow holds the process, so this is not contention: the gate
        // releases its stale lease and makes a real bind.
        assertEquals(LeaseRestore.RESTORED, gate.restoreIfLost())
        assertTrue(gate.isHeld)
        assertEquals(wifi, binding.current())
    }

    /** The gate's lease is the only one left, live but not bound (a higher owner's re-bind was refused). */
    private fun staleOnlyLease(binder: FakeBinder, binding: ProcessBinding<Net>, gate: PortalLeaseGate<Net>) {
        val netA = Net(2)
        gate.open()
        requireNotNull(binding.acquire(netA))
        val top = requireNotNull(binding.acquire(Net(3)))
        binder.refuse(netA)
        binding.release(top)
        assertFalse(gate.isHeld)
    }

    @Test
    fun `replacing a live but unbound lease never unbinds the process in between`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val gate = PortalLeaseGate(binding, wifi)
        staleOnlyLease(binder, binding, gate)
        val callsBefore = binder.calls.size

        assertEquals(LeaseRestore.RESTORED, gate.restoreIfLost())

        // Acquire first, then release the stale lease below the new top: the
        // process never follows the default route (bind(null)) in between.
        assertEquals(listOf<Net?>(wifi), binder.calls.drop(callsBefore))
        assertTrue(gate.isHeld)
        assertEquals(wifi, binding.current())
    }

    @Test
    fun `a refused replacement never moves the process off the stale lease's route`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val gate = PortalLeaseGate(binding, wifi)
        staleOnlyLease(binder, binding, gate)
        val callsBefore = binder.calls.size
        binder.refuse(wifi)

        assertEquals(LeaseRestore.REFUSED, gate.restoreIfLost())

        // Releasing the stale top lease would bind the (empty) stack's null, i.e. the default route.
        assertEquals(listOf<Net?>(wifi), binder.calls.drop(callsBefore))
        assertFalse(gate.isHeld)
        assertEquals(LeaseRestore.NOT_HELD, gate.restoreIfLost())

        // The kept stale lease is released by close (what failClosed does after blanking).
        gate.close()
        assertNull(binder.calls.last())
        assertNull(binding.current())
        // Nothing left on the owner stack: a fresh acquire is the only owner and release unbinds it.
        binder.refuse(null)
        val probe = requireNotNull(binding.acquire(Net(9)))
        binding.release(probe)
        assertNull(binding.current())
    }

    @Test
    fun `an unconfirmable replacement is released and the stale lease with it`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val gate = PortalLeaseGate(binding, wifi)
        staleOnlyLease(binder, binding, gate)
        val callsBefore = binder.calls.size
        binder.throwOnCurrent = true

        assertEquals(LeaseRestore.UNAVAILABLE, gate.restoreIfLost())

        assertFalse(gate.isHeld)
        // Nothing orphaned: a single unbind, at the very end. The stale lease
        // is released only after the unconfirmed new one, so the new lease's
        // release re-applies the stale one first (never the other way round).
        val after = binder.calls.drop(callsBefore)
        assertEquals(1, after.count { it == null })
        assertNull(after.last())
        assertEquals(listOf<Net?>(wifi, wifi, null), after)
    }

    @Test
    fun `an acquisition that cannot be confirmed because current() throws is released`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val gate = PortalLeaseGate(binding, wifi)
        binder.throwOnCurrent = true

        assertEquals(LeaseOpen.REFUSED, gate.open())
        assertFalse(gate.isHeld)
        // Released, not orphaned: the stack emptied and the process unbound.
        assertEquals(listOf(wifi, null), binder.calls)
    }

    // --- The background watchdog's suspendBinding()/resumeBinding() ---

    @Test
    fun `while suspended the pin is not held and a re-check keeps the lease as contention`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val gate = PortalLeaseGate(binding, wifi)
        assertEquals(LeaseOpen.GRANTED, gate.open())

        binding.suspendBinding()
        assertFalse(gate.isHeld)
        binder.calls.clear()

        assertEquals(LeaseRestore.UNAVAILABLE, gate.restoreIfLost())
        // No acquire, no release, no bind: the suspended lease is kept for the resume.
        assertEquals(emptyList<Net?>(), binder.calls)

        binding.resumeBinding()
        assertTrue(gate.isHeld)
        assertEquals(LeaseRestore.STILL_HELD, gate.restoreIfLost())
        assertEquals(listOf<Net?>(wifi), binder.calls)
    }

    @Test
    fun `resume before the re-check needs no second acquire`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val gate = PortalLeaseGate(binding, wifi)
        assertEquals(LeaseOpen.GRANTED, gate.open())
        binding.suspendBinding()

        binding.resumeBinding()

        assertEquals(LeaseRestore.STILL_HELD, gate.restoreIfLost())
        assertEquals(listOf(wifi, null, wifi), binder.calls)
    }

    @Test
    fun `a gate opened while suspended holds its lease unbound until the resume binds it`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        binding.suspendBinding()
        val gate = PortalLeaseGate(binding, wifi)

        // Not a refusal: the bind is deferred to the resume, not refused.
        assertEquals(LeaseOpen.GRANTED, gate.open())
        assertFalse(gate.isHeld)

        assertTrue(binding.resumeBinding())
        assertTrue(gate.isHeld)
    }

    @Test
    fun `a resume refused for the gate's network drops the lease, tells the holder, and the re-check is refused`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        var dropped = 0
        val gate = PortalLeaseGate(binding, wifi) { dropped++ }
        assertEquals(LeaseOpen.GRANTED, gate.open())
        binding.suspendBinding()
        binder.refuse(wifi)

        assertFalse(binding.resumeBinding())

        assertEquals(1, dropped)
        assertFalse(gate.isHeld)
        assertEquals(LeaseRestore.REFUSED, gate.restoreIfLost())
        assertNull(binding.current())
    }
}
