package com.ventouxlabs.gatepath.diag

import com.ventouxlabs.gatepath.network.ProbeErrorReason
import com.ventouxlabs.gatepath.network.ProbeResult

/**
 * Returns [DiagnosticReport.VpnBlocking] when a VPN is up and Gatepath cannot get
 * past it to the captive Wi-Fi, or cannot tell.
 *
 * A VPN being up is not enough: once the user has excluded Gatepath it is still
 * up, and blaming it would hide the real cause and repeat advice they have
 * followed. So when [ProbeContext.vpnInterfaces] or
 * [ProbeContext.isTailscaleFullTunnel] shows a VPN, this sends one fresh
 * [ProbeContext.boundProbe]. It is fresh because a VPN can come up, or be
 * changed, after the incident was classified. The verdict uses the same typed
 * reasons as [com.ventouxlabs.gatepath.network.classify]:
 *
 *  - a portal or a validated check over the Wi-Fi: Healthy
 *  - EPERM (VPN covers Gatepath) or EACCES (lockdown): VpnBlocking, confirmed
 *  - connection refused by the other end, or an unusable HTTP answer:
 *    Inconclusive, since the check reached the Wi-Fi
 *  - anything else, or no answer in time: VpnBlocking, unconfirmed. A VPN can
 *    cause this without a refusal: netd sends a covered app's lookups to the
 *    VPN's DNS servers, which are unreachable while the tunnel is down.
 *
 * Lockdown with no VPN interface up is not seen here; the confinement card
 * reports it from the monitor's own probe.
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
                    blocking(ctx, interfaceName, confirmed = true)
                ProbeErrorReason.CONNECTION_REFUSED, ProbeErrorReason.UNUSABLE_RESPONSE -> DiagnosticReport.Inconclusive(
                    listOf("vpn: $interfaceName is up, but the Wi-Fi check got past it (${result.reason})"),
                )
                ProbeErrorReason.UNREACHABLE, ProbeErrorReason.TIMEOUT, ProbeErrorReason.OTHER ->
                    blocking(ctx, interfaceName, confirmed = false)
            }
            null -> blocking(ctx, interfaceName, confirmed = false)
        }
    }

    private fun blocking(ctx: ProbeContext, interfaceName: String, confirmed: Boolean) =
        DiagnosticReport.VpnBlocking(
            interfaceName = interfaceName,
            isFullTunnel = ctx.isTailscaleFullTunnel,
            confirmed = confirmed,
        )
}
