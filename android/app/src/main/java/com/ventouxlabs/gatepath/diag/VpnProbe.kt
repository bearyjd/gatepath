package com.ventouxlabs.gatepath.diag

/**
 * Reads [ProbeContext.vpnInterfaces] / [ProbeContext.isTailscaleFullTunnel]
 * and returns [DiagnosticReport.VpnBlocking] when a VPN is up while the
 * captive portal is unresolved.
 *
 * Any VPN interface is reported — even split-tunnel setups routinely install
 * DNS rules that break captive resolution, so the finding is worth surfacing;
 * [DiagnosticReport.VpnBlocking.isFullTunnel] tells the UI how certain the
 * VPN advice is. A Tailscale exit node without a matched
 * interface name (interface enumeration can race teardown) still reports,
 * with a fallback name.
 *
 * Healthy when [ProbeContext.reachesCaptiveWifi]: Gatepath is already excluded
 * from the VPN, so blaming it would hide the real cause and repeat advice the
 * user has followed.
 *
 * No network call — completes synchronously inside the per-probe budget.
 */
class VpnProbe : DiagnosticProbe {
    override val name = "vpn"

    override suspend fun run(ctx: ProbeContext): DiagnosticReport {
        if (ctx.reachesCaptiveWifi) return DiagnosticReport.Healthy
        val interfaceName = ctx.vpnInterfaces.firstOrNull()
            ?: if (ctx.isTailscaleFullTunnel) "tailscale" else return DiagnosticReport.Healthy
        return DiagnosticReport.VpnBlocking(
            interfaceName = interfaceName,
            isFullTunnel = ctx.isTailscaleFullTunnel,
        )
    }
}
