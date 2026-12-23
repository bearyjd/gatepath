package com.ventouxlabs.gatepath.diag

import com.ventouxlabs.gatepath.network.HttpFetchResult
import com.ventouxlabs.gatepath.network.ProbeResult
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class HttpsOnlyProbeTest {

    private var fetchedUrl: String? = null

    private fun ctx(http: ProbeResult, httpsResult: HttpFetchResult, defaultRouteBypassesCaptive: Boolean? = false) = ProbeContext(
        networkId = "test",
        isPrivateDnsActive = false,
        privateDnsServer = null,
        httpProxyDescription = null,
        vpnInterfaces = emptyList(),
        isTailscaleFullTunnel = false,
        dnsServerCount = 1,
        defaultRouteBypassesCaptive = defaultRouteBypassesCaptive,
        probeUrl = "http://portal.test/probe",
        httpFetch = { url, _ ->
            fetchedUrl = url
            httpsResult
        },
        boundProbeFindsPortal = { false },
        activeProbe = { http },
    )

    @Test
    fun `http fine but https reset reports HttpsOnlyCaptive against the https url`() = runBlocking {
        val report = HttpsOnlyProbe().run(
            ctx(ProbeResult.Validated, HttpFetchResult(null, null, null, null, "Connection reset")),
        )
        assertTrue(report is DiagnosticReport.HttpsOnlyCaptive)
        assertEquals("Connection reset", (report as DiagnosticReport.HttpsOnlyCaptive).httpsErrorMessage)
        assertEquals("https://portal.test/probe", fetchedUrl)
    }

    @Test
    fun `http and https both working is Healthy`() = runBlocking {
        val report = HttpsOnlyProbe().run(
            ctx(ProbeResult.Validated, HttpFetchResult(204, null, null, null, null)),
        )
        assertEquals(DiagnosticReport.Healthy, report)
    }

    @Test
    fun `http still captive is Healthy - nothing new to report`() = runBlocking {
        val report = HttpsOnlyProbe().run(
            ctx(ProbeResult.Portal("http://portal.test/portal"), HttpFetchResult(null, null, null, null, "reset")),
        )
        assertEquals(DiagnosticReport.Healthy, report)
    }

    @Test
    fun `http erroring is Healthy - the http probe owns that finding`() = runBlocking {
        val report = HttpsOnlyProbe().run(
            ctx(ProbeResult.Error("EPERM"), HttpFetchResult(null, null, null, null, "reset")),
        )
        assertEquals(DiagnosticReport.Healthy, report)
    }

    @Test
    fun `declines without probing when the default route is not the captive network`() = runBlocking {
        var activeProbeCalled = false
        val base = ctx(ProbeResult.Validated, HttpFetchResult(204, null, null, null, null), defaultRouteBypassesCaptive = true)
        val report = HttpsOnlyProbe().run(
            base.copy(activeProbe = { activeProbeCalled = true; ProbeResult.Validated }),
        )
        assertTrue(report is DiagnosticReport.Inconclusive)
        assertTrue(
            (report as DiagnosticReport.Inconclusive).probeErrors.single()
                .contains("default route is not the captive network"),
        )
        assertEquals(false, activeProbeCalled)
    }

    @Test
    fun `measures via activeProbe when never measured and proceeds to httpFetch when the measured answer is false`() = runBlocking {
        var httpFetchCalled = false
        var activeProbeCalls = 0
        val base = ctx(ProbeResult.Validated, HttpFetchResult(204, null, null, null, null), defaultRouteBypassesCaptive = null)
        val report = HttpsOnlyProbe().run(
            base.copy(
                httpFetch = { url, _ -> fetchedUrl = url; httpFetchCalled = true; HttpFetchResult(204, null, null, null, null) },
                // First call is the tri-state measurement (Portal => default
                // route still captive => proceed); the probe's own second
                // call is its real "is HTTP fine" check.
                activeProbe = {
                    activeProbeCalls++
                    if (activeProbeCalls == 1) ProbeResult.Portal("http://portal.test/login") else ProbeResult.Validated
                },
            ),
        )
        assertEquals(DiagnosticReport.Healthy, report)
        assertTrue(httpFetchCalled)
        assertEquals(2, activeProbeCalls)
    }

    @Test
    fun `measures via activeProbe when never measured and declines without httpFetch when the measured answer is true`() = runBlocking {
        var httpFetchCalled = false
        var activeProbeCalls = 0
        val base = ctx(ProbeResult.Validated, HttpFetchResult(204, null, null, null, null), defaultRouteBypassesCaptive = null)
        val report = HttpsOnlyProbe().run(
            base.copy(
                httpFetch = { _, _ -> httpFetchCalled = true; HttpFetchResult(204, null, null, null, null) },
                activeProbe = { activeProbeCalls++; ProbeResult.Validated },
            ),
        )
        assertTrue(report is DiagnosticReport.Inconclusive)
        assertTrue(
            (report as DiagnosticReport.Inconclusive).probeErrors.single()
                .contains("default route is not the captive network"),
        )
        assertEquals(false, httpFetchCalled)
        assertEquals(1, activeProbeCalls)
    }
}
