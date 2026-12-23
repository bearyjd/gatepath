package com.ventouxlabs.gatepath.diag

import com.ventouxlabs.gatepath.network.ProbeErrorReason
import com.ventouxlabs.gatepath.network.ProbeResult
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class VpnProbeTest {

    private fun ctx(vpnInterfaces: List<String>, tailscaleFullTunnel: Boolean = false) = ProbeContext(
        networkId = "test",
        isPrivateDnsActive = false,
        privateDnsServer = null,
        httpProxyDescription = null,
        vpnInterfaces = vpnInterfaces,
        isTailscaleFullTunnel = tailscaleFullTunnel,
        dnsServerCount = 1,
        boundProbe = { ProbeResult.Error("EPERM", ProbeErrorReason.PERMISSION_DENIED) },
        activeProbe = { ProbeResult.Validated },
    )

    @Test
    fun `vpn interface present emits VpnBlocking with first interface`() = runBlocking {
        val report = VpnProbe().run(ctx(vpnInterfaces = listOf("tun0", "wg0")))
        assertTrue(report is DiagnosticReport.VpnBlocking)
        report as DiagnosticReport.VpnBlocking
        assertEquals("tun0", report.interfaceName)
        assertEquals(false, report.isFullTunnel)
    }

    @Test
    fun `tailscale exit node marks full tunnel`() = runBlocking {
        val report = VpnProbe().run(
            ctx(vpnInterfaces = listOf("tailscale0"), tailscaleFullTunnel = true),
        )
        report as DiagnosticReport.VpnBlocking
        assertEquals(true, report.isFullTunnel)
    }

    @Test
    fun `tailscale full tunnel without a detected interface still reports`() = runBlocking {
        val report = VpnProbe().run(ctx(vpnInterfaces = emptyList(), tailscaleFullTunnel = true))
        report as DiagnosticReport.VpnBlocking
        assertEquals("tailscale", report.interfaceName)
        assertEquals(true, report.isFullTunnel)
    }

    @Test
    fun `lockdown is reported too`() = runBlocking {
        assertTrue(verdict(refused(ProbeErrorReason.ACCESS_BLOCKED)) is DiagnosticReport.VpnBlocking)
    }

    @Test
    fun `any answer over the wifi clears the vpn`() = runBlocking {
        assertEquals(DiagnosticReport.Healthy, verdict(ProbeResult.Portal("http://portal.test/login")))
        assertEquals(DiagnosticReport.Healthy, verdict(ProbeResult.Validated))
    }

    @Test
    fun `failures that are not the vpn are inconclusive`() = runBlocking {
        val vpnReasons = setOf(ProbeErrorReason.PERMISSION_DENIED, ProbeErrorReason.ACCESS_BLOCKED)
        (ProbeErrorReason.entries - vpnReasons).forEach { reason ->
            assertTrue("$reason", verdict(refused(reason)) is DiagnosticReport.Inconclusive)
        }
        assertTrue("too slow", verdict(null) is DiagnosticReport.Inconclusive)
    }

    @Test
    fun `an inconclusive report does not repeat the raw error`() = runBlocking {
        val leaky = ProbeResult.Error("http://gw.example/x?token=abc failed", ProbeErrorReason.OTHER)
        assertTrue("token" !in verdict(leaky).toString())
    }

    @Test
    fun `each run asks again, so a vpn that starts covering Gatepath is reported`() = runBlocking {
        var result: ProbeResult = ProbeResult.Portal("http://portal.test/login")
        val ctx = ctx(vpnInterfaces = listOf("tun0")).copy(boundProbe = { result })
        assertEquals(DiagnosticReport.Healthy, VpnProbe().run(ctx))
        result = refused(ProbeErrorReason.PERMISSION_DENIED)
        assertTrue(VpnProbe().run(ctx) is DiagnosticReport.VpnBlocking)
    }

    @Test
    fun `without a vpn no extra probe is sent`() = runBlocking {
        val ctx = ctx(vpnInterfaces = emptyList()).copy(boundProbe = { error("must not probe") })
        assertEquals(DiagnosticReport.Healthy, VpnProbe().run(ctx))
    }

    private fun refused(reason: ProbeErrorReason) = ProbeResult.Error("refused", reason)

    private suspend fun verdict(result: ProbeResult?) =
        VpnProbe().run(ctx(vpnInterfaces = listOf("tun0")).copy(boundProbe = { result }))

    @Test
    fun `no vpn emits Healthy`() = runBlocking {
        assertEquals(DiagnosticReport.Healthy, VpnProbe().run(ctx(vpnInterfaces = emptyList())))
    }
}
