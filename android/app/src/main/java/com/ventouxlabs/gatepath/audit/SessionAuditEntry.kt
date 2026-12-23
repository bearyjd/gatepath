package com.ventouxlabs.gatepath.audit

import com.ventouxlabs.gatepath.network.VpnInfo
import com.ventouxlabs.gatepath.session.PortalSession
import java.net.URI
import java.time.Instant

/** The longest name DNS allows. */
private const val MAX_HOST_LENGTH = 253

/** Logged instead of a host that is missing or cannot be a real one. */
internal const val UNKNOWN_PORTAL_DOMAIN = "(unknown)"

/**
 * The host of [portalUrl], never the URL itself: its path and query can carry
 * tokens and MAC addresses. Empty only for a session that never saw a URL.
 */
private fun portalDomain(portalUrl: String): String {
    if (portalUrl.isEmpty()) return ""
    val host = runCatching { URI(portalUrl).host }.getOrNull() ?: looseHost(portalUrl)
    return host?.takeIf { it.length <= MAX_HOST_LENGTH } ?: UNKNOWN_PORTAL_DOMAIN
}

private val LOOSE_HOST = Regex("^https?://(?:[^/?#\\\\]*@)?([A-Za-z0-9._-]+)(?::[0-9]*)?(?:[/?#]|$)", RegexOption.IGNORE_CASE)

/**
 * The host of a URL that loads in a WebView but that [URI] rejects: an
 * underscore in the host, or unescaped characters after it.
 */
private fun looseHost(url: String): String? = LOOSE_HOST.find(url)?.groupValues?.get(1)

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
        portalDomain = portalDomain(session.portalUrl),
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
