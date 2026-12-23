package com.ventouxlabs.gatepath.audit

import com.ventouxlabs.gatepath.network.VpnInfo
import com.ventouxlabs.gatepath.session.PortalSession
import java.net.URI
import java.time.Instant

/**
 * The audit entry for a finished session, whichever entry point opened it. A
 * pure function of its arguments: no clock reads, no VPN detection.
 */
fun sessionAuditEntry(
    session: PortalSession.Completed,
    vpn: VpnInfo,
    confined: Boolean,
): AuditEntry {
    // Manager-produced timestamps are always valid ISO-8601. The defensive
    // parse is a guard against future manager changes.
    val durationSeconds = runCatching {
        val opened = Instant.parse(session.openedUtc).epochSecond
        val closed = Instant.parse(session.closedUtc).epochSecond
        (closed - opened).coerceAtLeast(0).toInt()
    }.getOrDefault(0)

    val vpnIfaces = vpn.interfaces.map { iface ->
        if (vpn.isTailscaleFullTunnel && iface.startsWith("tailscale")) {
            iface.replace("split_tunnel", "full_tunnel")
        } else {
            iface
        }
    }

    return AuditEntry(
        timestampUtc = session.closedUtc,
        ssid = null, // SSID retrieval requires ACCESS_FINE_LOCATION on Android 10+
        gatewayIp = null,
        portalDomain = runCatching { URI(session.portalUrl).host ?: session.portalUrl }
            .getOrDefault(session.portalUrl),
        vpnInterfacesDetected = vpnIfaces,
        vpnWarningShown = vpnIfaces.isNotEmpty(),
        sessionOpenedUtc = session.openedUtc,
        sessionClosedUtc = session.closedUtc,
        closeReason = session.closeReason.schemaValue,
        durationSeconds = durationSeconds,
        observedNavigationAttempts = session.blockedNavigationAttempts,
        observedResourceRequests = session.blockedResourceRequests,
        confinement = if (confined) "confined" else "unconfined",
        tlsCertErrorsBypassed = session.tlsCertErrorsBypassed,
    )
}
