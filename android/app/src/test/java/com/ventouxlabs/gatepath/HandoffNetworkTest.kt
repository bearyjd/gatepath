package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.network.handoffNetwork
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/**
 * Pure-JVM tests for [handoffNetwork]: which network the system sign-in
 * handoff treats as the captive Wi-Fi. The predicate stands in for the
 * activity's real check (TRANSPORT_WIFI, not TRANSPORT_VPN, and
 * NET_CAPABILITY_CAPTIVE_PORTAL), applied to the intent's network and the
 * fallback alike.
 */
class HandoffNetworkTest {

    private data class Net(val id: Int, val wifi: Boolean, val vpn: Boolean, val captive: Boolean)

    private val captiveWifi = Net(1, wifi = true, vpn = false, captive = true)
    private val cellular = Net(2, wifi = false, vpn = false, captive = false)
    private val vpn = Net(3, wifi = false, vpn = true, captive = false)
    private val validatedWifi = Net(4, wifi = true, vpn = false, captive = false)
    private val isCaptiveWifi: (Net) -> Boolean = { it.wifi && !it.vpn && it.captive }

    @Test
    fun `a captive Wi-Fi from the intent is accepted`() {
        assertEquals(captiveWifi, handoffNetwork(captiveWifi, null, isCaptiveWifi))
    }

    @Test
    fun `an explicit cellular network is rejected, not replaced by the fallback`() {
        assertNull(handoffNetwork(cellular, captiveWifi, isCaptiveWifi))
    }

    @Test
    fun `an explicit VPN network is rejected`() {
        assertNull(handoffNetwork(vpn, captiveWifi, isCaptiveWifi))
    }

    @Test
    fun `an explicit validated, non-captive Wi-Fi is rejected`() {
        assertNull(handoffNetwork(validatedWifi, captiveWifi, isCaptiveWifi))
    }

    @Test
    fun `without the intent's network a fallback is used only if it is a captive Wi-Fi`() {
        assertEquals(captiveWifi, handoffNetwork(null, captiveWifi, isCaptiveWifi))
    }

    @Test
    fun `without the intent's network an unverified fallback is refused`() {
        // The process binding or the default network (cellular, a VPN) must
        // not be silently adopted as the captive Wi-Fi.
        assertNull(handoffNetwork(null, cellular, isCaptiveWifi))
        assertNull(handoffNetwork(null, vpn, isCaptiveWifi))
        assertNull(handoffNetwork<Net>(null, null, isCaptiveWifi))
    }
}
