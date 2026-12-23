package com.ventouxlabs.gatepath.diag

import com.ventouxlabs.gatepath.network.ProbeErrorReason
import com.ventouxlabs.gatepath.network.ProbeResult

/**
 * Returns [DiagnosticReport.VpnBlocking] when a VPN is up and Android refuses to
 * let Gatepath use the captive Wi-Fi because of it.
 *
 * A VPN being up is not enough: once the user has excluded Gatepath it is still
 * up, and blaming it would hide the real cause and repeat advice they have
 * followed. So when [ProbeContext.vpnInterfaces] or
 * [ProbeContext.isTailscaleFullTunnel] shows a VPN, this sends one fresh
 * [ProbeContext.boundProbe]. It is fresh because a VPN can come up, or be
 * changed, after the incident was classified. The verdict uses the same typed
 * reasons as [com.ventouxlabs.gatepath.network.classify]:
 *
 *  - any answer over the Wi-Fi: Healthy
 *  - EPERM (VPN covers Gatepath) or EACCES (lockdown): VpnBlocking
 *  - anything else, or no answer in time: Inconclusive. The confinement card
 *    already mentions the VPN in that state.
 *
 * [DiagnosticReport.VpnBlocking.isFullTunnel] tells the UI how certain the VPN
 * advice is. A Tailscale exit node without a matched interface name (interface
 * enumeration can race teardown) is reported with a fallback name.
 */
class VpnProbe : DiagnosticProbe {
    override val name = "vpn"

    override suspend fun run(ctx: ProbeContext): DiagnosticReport {
        val interfaceName = ctx.vpnInterfaces.firstOrNull()
            ?: if (ctx.isTailscaleFullTunnel) "tailscale" else return DiagnosticReport.Healthy
        return when (val result = ctx.boundProbe()) {
            is ProbeResult.Portal, is ProbeResult.Validated -> DiagnosticReport.Healthy
            is ProbeResult.Error -> when (result.reason) {
                ProbeErrorReason.PERMISSION_DENIED, ProbeErrorReason.ACCESS_BLOCKED ->
                    DiagnosticReport.VpnBlocking(
                        interfaceName = interfaceName,
                        isFullTunnel = ctx.isTailscaleFullTunnel,
                    )
                ProbeErrorReason.CONNECTION_REFUSED,
                ProbeErrorReason.UNREACHABLE,
                ProbeErrorReason.TIMEOUT,
                ProbeErrorReason.OTHER,
                -> inconclusive(interfaceName, result.reason.name)
            }
            null -> inconclusive(interfaceName, ProbeErrorReason.TIMEOUT.name)
        }
    }

    private fun inconclusive(interfaceName: String, reason: String) = DiagnosticReport.Inconclusive(
        listOf("vpn: $interfaceName is up, but the Wi-Fi check failed for another reason ($reason)"),
    )
}
