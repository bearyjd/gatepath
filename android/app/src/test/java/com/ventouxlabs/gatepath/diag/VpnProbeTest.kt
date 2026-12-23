package com.ventouxlabs.gatepath.diag

import com.ventouxlabs.gatepath.network.PortalProbe
import com.ventouxlabs.gatepath.network.ProbeErrorReason
import com.ventouxlabs.gatepath.network.ProbeResult
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.InetAddress
import java.net.ServerSocket
import kotlin.concurrent.thread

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
        val report = verdict(refused(ProbeErrorReason.ACCESS_BLOCKED))
        assertTrue(report is DiagnosticReport.VpnBlocking && report.confirmed)
    }

    @Test
    fun `any answer over the wifi clears the vpn`() = runBlocking {
        assertEquals(DiagnosticReport.Healthy, verdict(ProbeResult.Portal("http://portal.test/login")))
        assertEquals(DiagnosticReport.Healthy, verdict(ProbeResult.Validated))
    }

    @Test
    fun `a failure a vpn could have caused is reported but not confirmed`() = runBlocking {
        val unclear = listOf(ProbeErrorReason.UNREACHABLE, ProbeErrorReason.TIMEOUT, ProbeErrorReason.OTHER)
        (unclear.map(::refused) + null).forEach { result ->
            val report = verdict(result)
            assertTrue("$result", report is DiagnosticReport.VpnBlocking && !report.confirmed)
        }
    }

    @Test
    fun `an unusable http answer got past the vpn, through the real probe`() = runBlocking {
        listOf("511 Network Authentication Required", "403 Forbidden", "302 Found").forEach { status ->
            ServerSocket(0, 1, InetAddress.getLoopbackAddress()).use { server ->
                val answering = thread {
                    server.accept().use { socket ->
                        val request = socket.getInputStream().bufferedReader()
                        while (!request.readLine().isNullOrEmpty()) Unit
                        socket.getOutputStream().write("HTTP/1.1 $status\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".toByteArray())
                    }
                }
                val result = PortalProbe().probe(testUrl = "http://127.0.0.1:${server.localPort}/generate_204")
                answering.join()
                assertTrue("$status: $result", verdict(result) is DiagnosticReport.Inconclusive)
            }
        }
    }

    @Test
    fun `a refusal from the other end got past the vpn`() = runBlocking {
        assertTrue(verdict(refused(ProbeErrorReason.CONNECTION_REFUSED)) is DiagnosticReport.Inconclusive)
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
