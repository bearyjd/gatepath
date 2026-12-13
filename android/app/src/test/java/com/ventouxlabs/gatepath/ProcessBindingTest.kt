package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.network.Lease
import com.ventouxlabs.gatepath.network.NetworkBinder
import com.ventouxlabs.gatepath.network.ProcessBinding
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Pure-JVM tests for [ProcessBinding] against a fake [NetworkBinder].
 *
 * Uses [Net], a plain data class with real `equals`/`hashCode`, instead of
 * [android.net.Network]: under Gradle unit tests, `android.net.Network`'s
 * android.jar stub has a package-private constructor (so it cannot be
 * constructed here at all) and a stub `equals` that returns false even for
 * `a == a` (see docs/ANDROID_JVM_TESTS.md's "two paths can disagree" note). [ProcessBinding]
 * is generic over the network type for exactly this reason.
 */
class ProcessBindingTest {

    private data class Net(val id: Int)

    /**
     * Records every bind() call in order; can be told to refuse or throw for a
     * network, or to refuse / throw on the null (unbind) call.
     */
    private class FakeBinder : NetworkBinder<Net> {
        val calls = mutableListOf<Net?>()
        private var bound: Net? = null
        private var refused: Net? = null
        private var throwsOn: Net? = null
        var refuseNull = false
        var throwOnNull = false
        var throwOnCurrent = false

        fun refuse(network: Net) {
            refused = network
        }

        fun throwOn(network: Net) {
            throwsOn = network
        }

        override fun bind(network: Net?): Boolean {
            calls.add(network)
            if (network == null && throwOnNull) throw IllegalStateException("simulated unbind failure")
            if (network == null && refuseNull) return false
            if (network != null && network === throwsOn) throw IllegalStateException("simulated bind failure")
            if (network != null && network === refused) return false
            bound = network
            return true
        }

        override fun current(): Net? {
            if (throwOnCurrent) throw IllegalStateException("simulated current() failure")
            return bound
        }
    }

    @Test
    fun `acquire binds, release of the only lease binds null`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val net = Net(1)

        val lease = binding.acquire(net)
        assertNotNull(lease)
        assertEquals(net, binding.current())

        binding.release(requireNotNull(lease))
        assertNull(binding.current())
        assertEquals(listOf(net, null), binder.calls)
    }

    @Test
    fun `two owners - B on top, releases unwind B then A then null`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val netA = Net(1)
        val netB = Net(2)

        val leaseA = requireNotNull(binding.acquire(netA))
        val leaseB = requireNotNull(binding.acquire(netB))
        assertEquals(netB, binding.current())

        binding.release(leaseB)
        assertEquals(netA, binding.current())

        binding.release(leaseA)
        assertNull(binding.current())
    }

    @Test
    fun `release out of order leaves the remaining owner bound`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val netA = Net(1)
        val netB = Net(2)

        val leaseA = requireNotNull(binding.acquire(netA))
        val leaseB = requireNotNull(binding.acquire(netB))

        binding.release(leaseA)
        assertEquals(netB, binding.current())

        binding.release(leaseB)
        assertNull(binding.current())
    }

    @Test
    fun `same network twice keeps it bound until both leases release`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        // Two distinct instances of "the same network" (same id, not the same
        // reference) — this is the production case: the same network arrives
        // as different instances from different callbacks (see NetworkBinder
        // KDoc), so this exercises real equality rather than identity.
        val net1 = Net(1)
        val net2 = Net(1)

        val lease1 = requireNotNull(binding.acquire(net1))
        val lease2 = requireNotNull(binding.acquire(net2))

        binding.release(lease1)
        assertEquals(net1, binding.current())

        binding.release(lease2)
        assertNull(binding.current())
    }

    @Test
    fun `refused bind returns null and leaves the slot untouched`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val net = Net(1)
        binder.refuse(net)

        val lease = binding.acquire(net)
        assertNull(lease)
        assertNull(binding.current())
    }

    @Test
    fun `borrow restores to the current owner, not the saved value`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val netA = Net(1)
        val netB = Net(2)
        val probe = Net(3)

        val leaseA = requireNotNull(binding.acquire(netA))

        binding.borrow(probe) {
            assertEquals(probe, binding.current())
            binding.release(leaseA)
            binding.acquire(netB)
        }

        assertEquals(netB, binding.current())
    }

    @Test
    fun `borrow with no owner ends at null even if an owner acquired and released during it`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val probe = Net(1)
        val net = Net(2)

        binding.borrow(probe) {
            val lease = requireNotNull(binding.acquire(net))
            assertEquals(probe, binding.current())
            binding.release(lease)
        }

        assertNull(binding.current())
    }

    @Test
    fun `two concurrent borrows serialise`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val netA = Net(1)
        val netB = Net(2)
        val observed = mutableListOf<Net?>()

        val jobA = launch {
            binding.borrow(netA) {
                delay(10)
                observed.add(binding.current())
            }
        }
        val jobB = launch {
            binding.borrow(netB) {
                delay(10)
                observed.add(binding.current())
            }
        }
        jobA.join()
        jobB.join()

        assertEquals(setOf(netA, netB), observed.toSet())

        val calls = binder.calls
        assertEquals(4, calls.size)
        assertNotNull(calls[0])
        assertNull(calls[1])
        assertNotNull(calls[2])
        assertNull(calls[3])
        assertEquals(setOf(netA, netB), setOf(calls[0], calls[2]))
    }

    @Test
    fun `releaseAll during a borrow ends at null immediately, not only after the borrow finishes`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val net = Net(1)
        val probe = Net(2)

        requireNotNull(binding.acquire(net))

        binding.borrow(probe) {
            assertEquals(probe, binding.current())
            binding.releaseAll()
            // releaseAll is the leak defense for whole-app-background /
            // onTerminate; it must not wait for the borrow to finish, so the
            // slot is already null mid-block, not just after the block returns.
            assertNull(binding.current())
        }

        assertNull(binding.current())
    }

    @Test
    fun `a deferred bind refused when the borrow ends drops that lease and leaves the binder alone`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val probe = Net(1)
        val badNet = Net(2)
        binder.refuse(badNet)
        var dropped = 0

        var leaseDuringBorrow: Lease<Net>? = null
        binding.borrow(probe) {
            // acquire cannot test the real bind without disturbing the
            // borrow's pinned network (see the class KDoc), so it pushes a
            // lease without binding; isBound says it is not pinned yet.
            leaseDuringBorrow = binding.acquire(badNet) { dropped++ }
            assertFalse(binding.isBound(requireNotNull(leaseDuringBorrow)))
            binder.calls.clear()
        }

        // The deferred bind was refused when the borrow ended: the lease is
        // dropped and its holder told, and the process is NOT unbound: null
        // would follow the default route (a covering VPN) while the holder's
        // page may still be visible. Before #189's rework a refusal left the
        // prior binding in place, which netd then refuses sockets on: closed.
        val lease = requireNotNull(leaseDuringBorrow)
        assertFalse(binding.isLive(lease))
        assertFalse(binding.isBound(lease))
        assertEquals(1, dropped)
        assertEquals(probe, binding.current())
        assertEquals(listOf<Net?>(badNet), binder.calls)
    }

    @Test
    fun `a refused rebind on release drops that network's leases and does not fall through`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val netC = Net(3)
        val netA = Net(1)
        val netB = Net(2)
        var droppedA = 0
        var droppedC = 0
        val leaseC = requireNotNull(binding.acquire(netC) { droppedC++ })
        // An equal but distinct instance below the refused one: dropped too.
        val leaseA2 = requireNotNull(binding.acquire(Net(1)) { droppedA++ })
        val leaseA = requireNotNull(binding.acquire(netA) { droppedA++ })
        val leaseB = requireNotNull(binding.acquire(netB))
        // netA became unbindable while netB was on top (a VPN came up).
        binder.refuse(netA)
        binder.calls.clear()

        binding.release(leaseB)

        // Every lease on the refused network goes (equality, not identity),
        // and each holder is told once.
        assertFalse(binding.isLive(leaseA))
        assertFalse(binding.isLive(leaseA2))
        assertEquals(2, droppedA)
        // The lower owner is kept but not re-bound: falling through to it, or
        // to null, would move the process while a page may still be showing.
        assertTrue(binding.isLive(leaseC))
        assertFalse(binding.isBound(leaseC))
        assertEquals(0, droppedC)
        assertEquals(netB, binding.current())
        assertEquals(listOf<Net?>(netA), binder.calls)
    }

    @Test
    fun `a refused rebind leaves the binder's current network unchanged and makes no extra bind calls`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val netA = Net(1)
        val netB = Net(2)
        val leaseA = requireNotNull(binding.acquire(netA))
        val leaseB = requireNotNull(binding.acquire(netB))
        binder.refuse(netA)
        binder.calls.clear()

        binding.release(leaseB)

        assertFalse(binding.isLive(leaseA))
        assertEquals(netB, binding.current())
        // Exactly the one refused re-bind: no unbind to null afterwards.
        assertEquals(listOf<Net?>(netA), binder.calls)
    }

    @Test
    fun `a rebind that throws on release is treated as refused, never escapes teardown`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val netA = Net(1)
        val netB = Net(2)
        val leaseA = requireNotNull(binding.acquire(netA))
        val leaseB = requireNotNull(binding.acquire(netB))
        binder.throwOn(netA)

        // A throwing release would skip the rest of the caller's onDispose.
        binding.release(leaseB)

        assertFalse(binding.isLive(leaseA))
        assertEquals(netB, binding.current())
    }

    @Test
    fun `isBound is false, not a throw, when the binder's current() throws`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val lease = requireNotNull(binding.acquire(Net(1)))

        binder.throwOnCurrent = true

        assertFalse(binding.isBound(lease))
    }

    @Test
    fun `isBorrowing is true only inside a borrow`() = runTest {
        val binding = ProcessBinding(FakeBinder())
        assertFalse(binding.isBorrowing())
        binding.borrow(Net(1)) { assertTrue(binding.isBorrowing()) }
        assertFalse(binding.isBorrowing())
    }

    @Test
    fun `releasing a lease below the top does not touch the binder`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val leaseA = requireNotNull(binding.acquire(Net(1)))
        val leaseB = requireNotNull(binding.acquire(Net(2)))
        binder.calls.clear()

        binding.release(leaseA)

        // The bound network is unchanged, so a redundant re-bind of the top is
        // only a chance for it to be refused and dropped.
        assertEquals(emptyList<Net?>(), binder.calls)
        assertTrue(binding.isBound(leaseB))
    }

    @Test
    fun `a stale release after releaseAll never re-binds, so a refusal cannot drop the fresh owner`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val netA = Net(1)
        val netB = Net(2)
        val stale = requireNotNull(binding.acquire(netA))
        binding.releaseAll()
        val fresh = requireNotNull(binding.acquire(netB))
        // netB would now be refused if anyone re-bound it (a VPN came up).
        binder.refuse(netB)
        binder.calls.clear()

        binding.release(stale)

        assertEquals(emptyList<Net?>(), binder.calls)
        assertTrue(binding.isLive(fresh))
        assertEquals(netB, binding.current())
    }

    @Test
    fun `acquire whose bind throws is a refusal and claims nothing`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val net = Net(1)
        binder.throwOn(net)

        assertNull(binding.acquire(net))
        assertNull(binding.current())
    }

    @Test
    fun `releaseAll reports whether the unbind happened, and never throws`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val lease = requireNotNull(binding.acquire(Net(1)))

        binder.refuseNull = true
        assertFalse(binding.releaseAll())
        assertFalse(binding.isLive(lease))

        binder.refuseNull = false
        binder.throwOnNull = true
        assertFalse(binding.releaseAll())

        binder.throwOnNull = false
        assertTrue(binding.releaseAll())
    }

    @Test
    fun `isBound needs the lease on the stack and the process bound to its network`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val wifi = Net(1)
        val probe = Net(2)
        val lease = requireNotNull(binding.acquire(wifi))
        assertTrue(binding.isBound(lease))

        binding.borrow(probe) {
            // Live, but the process follows the probe's network right now.
            assertTrue(binding.isLive(lease))
            assertFalse(binding.isBound(lease))
        }
        assertTrue(binding.isBound(lease))

        // A borrow of the same network (the production case: the monitor
        // probes the captive Wi-Fi itself) keeps it bound. Equality, not
        // identity: the same network arrives as different instances.
        binding.borrow(Net(1)) { assertTrue(binding.isBound(lease)) }

        binding.releaseAll()
        assertFalse(binding.isBound(lease))
    }

    @Test
    fun `a borrow whose bind throws leaves borrowing false afterwards, so acquire binds normally`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val probe = Net(1)
        val net = Net(2)
        binder.throwOn(probe)

        try {
            binding.borrow(probe) {
                // unreachable — bind() throws before block() runs
            }
        } catch (e: IllegalStateException) {
            // expected — the simulated bind failure propagates
        }

        // If `borrowing` were stuck true, this acquire would take the
        // already-borrowing branch and push a lease without ever calling
        // bind(), leaving the slot unbound (fail-open) even though the
        // binder itself would have accepted it.
        val lease = binding.acquire(net)
        assertNotNull(lease)
        assertEquals(net, binding.current())
    }

    @Test
    fun `releaseAll immediately before a borrow's pin still ends with the slot null after the borrow`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val net = Net(1)
        val probe = Net(2)

        val lease = requireNotNull(binding.acquire(net))
        binding.releaseAll()
        assertNull(binding.current())

        binding.borrow(probe) {
            assertEquals(probe, binding.current())
        }

        // The owner stack was already empty when the borrow's pin landed, so
        // applyTop() at the end of the borrow binds null, not net — and the
        // stale lease from before releaseAll() is not on the stack to revive.
        assertNull(binding.current())
        binding.release(lease) // no-op; stale after releaseAll
        assertNull(binding.current())
    }

    @Test
    fun `isLive tracks acquire, release and releaseAll, by identity`() {
        val binding = ProcessBinding(FakeBinder())
        val net = Net(1)

        // Two leases on the same network are still two leases.
        val first = requireNotNull(binding.acquire(net))
        val second = requireNotNull(binding.acquire(net))
        assertTrue(binding.isLive(first))
        assertTrue(binding.isLive(second))

        binding.release(first)
        assertFalse(binding.isLive(first))
        assertTrue(binding.isLive(second))

        // releaseAll leaves the holder's Lease object intact but no longer
        // live: the stale-lease state behind issue #189.
        binding.releaseAll()
        assertFalse(binding.isLive(second))
    }

    @Test
    fun `release of a stale lease after releaseAll is a no-op`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val netA = Net(1)
        val netB = Net(2)

        val leaseA = requireNotNull(binding.acquire(netA))
        binding.releaseAll()
        assertNull(binding.current())

        val leaseB = requireNotNull(binding.acquire(netB))
        binder.calls.clear()
        binding.release(leaseA)
        assertEquals(netB, binding.current())
        // No redundant re-bind of the fresh owner's network.
        assertEquals(emptyList<Net?>(), binder.calls)

        binding.release(leaseB)
        assertNull(binding.current())
    }

    @Test
    fun `suspendBinding binds null but keeps the owner stack, resumeBinding rebinds the top`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val netA = Net(1)
        val netB = Net(2)
        binding.acquire(netA)
        val leaseB = requireNotNull(binding.acquire(netB))

        binding.suspendBinding()
        assertNull(binding.current())

        assertEquals(true, binding.resumeBinding())
        assertEquals(netB, binding.current())

        // The lease taken before the background is still honoured.
        binding.release(leaseB)
        assertEquals(netA, binding.current())
    }

    @Test
    fun `release and acquire while suspended do not bind until resume`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val netA = Net(1)
        val netB = Net(2)
        val leaseA = requireNotNull(binding.acquire(netA))
        binding.acquire(netB)

        binding.suspendBinding()
        binding.release(leaseA)
        assertNull(binding.current())
        val netC = Net(3)
        requireNotNull(binding.acquire(netC))
        assertNull(binding.current())

        binding.resumeBinding()
        assertEquals(netC, binding.current())
    }

    @Test
    fun `resumeBinding without a prior suspend is a no-op`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        binding.acquire(Net(1))
        val callsBefore = binder.calls.size

        assertEquals(true, binding.resumeBinding())
        assertEquals(callsBefore, binder.calls.size)
    }

    @Test
    fun `resumeBinding with an empty stack leaves the slot null`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        binding.suspendBinding()
        assertEquals(true, binding.resumeBinding())
        assertNull(binding.current())
    }

    @Test
    fun `resumeBinding fails closed when the bind is refused`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val net = Net(1)
        val lease = requireNotNull(binding.acquire(net))
        binding.suspendBinding()
        binder.refuse(net)

        assertEquals(false, binding.resumeBinding())
        assertNull(binding.current())
        // Stack was cleared: releasing the stale lease must not rebind anything.
        binding.release(lease)
        assertNull(binding.current())
    }

    @Test
    fun `releaseAll after suspend ends the suspension`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        binding.suspendBinding()
        binding.releaseAll()
        val net = Net(1)
        requireNotNull(binding.acquire(net))
        assertEquals(net, binding.current())
    }

    @Test
    fun `resumeBinding during a borrow defers to the borrow's end`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val owner = Net(1)
        val probe = Net(9)
        binding.acquire(owner)
        binding.suspendBinding()

        val job = launch {
            binding.borrow(probe) {
                binding.resumeBinding()
                assertEquals(probe, binding.current())
                delay(10)
            }
        }
        job.join()
        assertEquals(owner, binding.current())
    }

    // --- Suspend/resume composed with the refusal rule (merge of #189 fixes) ---

    @Test
    fun `while suspended a live lease is not bound and isSuspended reports it`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val lease = requireNotNull(binding.acquire(Net(1)))

        binding.suspendBinding()

        assertTrue(binding.isSuspended())
        assertTrue(binding.isLive(lease))
        assertFalse(binding.isBound(lease))

        binding.resumeBinding()
        assertFalse(binding.isSuspended())
        assertTrue(binding.isBound(lease))
    }

    @Test
    fun `a refused resume drops only the top network's leases, tells their holders, and stays unbound`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val lower = Net(1)
        val top = Net(2)
        var lowerDropped = 0
        var topDropped = 0
        val lowerLease = requireNotNull(binding.acquire(lower) { lowerDropped++ })
        val topLease = requireNotNull(binding.acquire(top) { topDropped++ })
        binding.suspendBinding()
        binder.refuse(top)
        binder.calls.clear()

        assertFalse(binding.resumeBinding())

        assertEquals(1, topDropped)
        assertEquals(0, lowerDropped)
        assertFalse(binding.isLive(topLease))
        // Never falls through to the lower owner's network, and never re-binds null over it.
        assertEquals(listOf<Net?>(top), binder.calls)
        assertNull(binding.current())
        assertTrue(binding.isLive(lowerLease))
        assertFalse(binding.isBound(lowerLease))
    }

    @Test
    fun `releasing the top lease while suspended touches no binder`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        binding.acquire(Net(1))
        val top = requireNotNull(binding.acquire(Net(2)))
        binding.suspendBinding()
        binder.calls.clear()

        binding.release(top)

        assertEquals(emptyList<Net?>(), binder.calls)
        assertNull(binding.current())
    }

    @Test
    fun `a borrow ending while suspended restores null, not the owner`() = runTest {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        binding.acquire(Net(1))

        binding.borrow(Net(9)) { binding.suspendBinding() }

        assertNull(binding.current())
    }

    @Test
    fun `suspendBinding reports a refused or throwing unbind and still suspends`() {
        val binder = FakeBinder()
        val binding = ProcessBinding(binder)
        val lease = requireNotNull(binding.acquire(Net(1)))
        binder.throwOnNull = true

        assertFalse(binding.suspendBinding())
        assertTrue(binding.isSuspended())
        assertTrue(binding.isLive(lease))
        // The process may still be on the lease's network, but a suspended pin is never "bound".
        assertFalse(binding.isBound(lease))
    }
}
