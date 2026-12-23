package com.ventouxlabs.gatepath.audit

import com.ventouxlabs.gatepath.network.VpnInfo
import com.ventouxlabs.gatepath.session.CloseReason
import com.ventouxlabs.gatepath.session.PortalSession
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class SessionAuditEntryTest {

    private val session = PortalSession.Completed(
        closeReason = CloseReason.TIMEOUT,
        openedUtc = "2026-12-23T12:00:00Z",
        closedUtc = "2026-12-23T12:10:00.500Z",
        portalUrl = "https://portal.test/login?token=secret&mac=aa",
        blockedNavigationAttempts = 2,
        blockedResourceRequests = 3,
        tlsCertErrorsBypassed = 1,
    )
    private val noVpn = VpnInfo(emptyList(), isTailscaleFullTunnel = false)

    @Test
    fun `copies the session and keeps only the host of its url`() {
        val entry = sessionAuditEntry(session, noVpn, confined = true)
        assertEquals("timeout", entry.closeReason)
        assertEquals(600, entry.durationSeconds)
        assertEquals("portal.test", entry.portalDomain)
        assertFalse(entry.toString().contains("secret"))
        assertEquals(session.closedUtc, entry.timestampUtc)
        assertEquals(session.openedUtc, entry.sessionOpenedUtc)
        assertEquals(session.closedUtc, entry.sessionClosedUtc)
        assertEquals(listOf(2, 3, 1), listOf(entry.observedNavigationAttempts, entry.observedResourceRequests, entry.tlsCertErrorsBypassed))
        assertEquals("confined", entry.confinement)
        assertFalse(entry.vpnWarningShown)
    }

    @Test
    fun `marks an exit node full tunnel and an unclassified page unconfined`() {
        val vpn = VpnInfo(listOf("tailscale0 (split_tunnel)", "tun0 (unknown)"), isTailscaleFullTunnel = true)
        val entry = sessionAuditEntry(session, vpn, confined = false)
        assertEquals(listOf("tailscale0 (full_tunnel)", "tun0 (unknown)"), entry.vpnInterfacesDetected)
        assertTrue(entry.vpnWarningShown)
        assertEquals("unconfined", entry.confinement)
    }

    @Test
    fun `a url without a usable host is never logged`() {
        listOf(
            "http://user:secret@",
            "http://bad host/?token=secret",
            "/login?token=secret",
            "http://${"a".repeat(300)}/?token=secret",
        ).forEach { url ->
            assertEquals(url, "(unknown)", sessionAuditEntry(session.copy(portalUrl = url), noVpn, true).portalDomain)
        }
        assertEquals("", sessionAuditEntry(session.copy(portalUrl = ""), noVpn, true).portalDomain)
    }

    @Test
    fun `a host the strict parser rejects is still logged, and nothing else`() {
        mapOf(
            "http://wifi_login.example.com/x?token=secret" to "wifi_login.example.com",
            "http://portal.test/?ssid=My Wifi&token=secret" to "portal.test",
            "http://user:secret@portal.test:8080/?a=b|c" to "portal.test",
            "HTTPS://portal.test?next=http://other.test/a b" to "portal.test",
        ).forEach { (url, host) ->
            assertEquals(url, host, sessionAuditEntry(session.copy(portalUrl = url), noVpn, true).portalDomain)
        }
    }
}
