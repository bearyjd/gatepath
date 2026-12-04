package com.ventouxlabs.gatepath.network

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive

/**
 * Pure, JVM-testable heuristics behind [VpnDetector].
 *
 * Kept free of android.* imports so the classification rules that decide
 * whether an interface counts as a VPN tunnel — a security-relevant signal
 * surfaced in the audit log — are covered by the plain-JVM test suite.
 */
object VpnHeuristics {

    /** VPN-related interface name prefixes that indicate an active tunnel. */
    val VPN_PREFIXES = listOf("tun", "tap", "wg", "ipsec", "ppp", "tailscale", "torguard")

    /** True if [name] (any case) matches a known VPN interface prefix. */
    fun isVpnInterfaceName(name: String): Boolean {
        val lower = name.lowercase()
        return VPN_PREFIXES.any { prefix -> lower.startsWith(prefix) }
    }

    /**
     * Human-readable descriptor for a detected VPN interface:
     * "<iface> (<mode>)". Mode is a coarse classification; Tailscale
     * defaults to split_tunnel and is upgraded to full-tunnel by the
     * localapi probe, all others are unknown.
     */
    fun describeVpnInterface(name: String): String = "$name (${classifyMode(name.lowercase())})"

    private fun classifyMode(ifaceName: String): String = when {
        ifaceName.startsWith("tailscale") -> "split_tunnel"
        else -> "unknown"
    }

    /**
     * True if a Tailscale localapi /v0/status response body indicates an
     * active full-tunnel exit node.
     *
     * The real status schema reports the selected exit node under a nested
     * `ExitNodeStatus` object with a non-empty `ID` (a StableNodeID); that
     * object is omitted entirely when no exit node is set. There is no
     * top-level `ExitNodeID` field on the status response — reading one always
     * failed to detect a live exit node.
     *
     * The body is parsed as JSON so formatting cannot affect the result; any
     * malformed or structurally unexpected body fails safe to `false` (treated
     * as no full-tunnel exit node).
     */
    fun tailscaleBodyIndicatesFullTunnel(body: String): Boolean = runCatching {
        val exitNodeId = Json.parseToJsonElement(body)
            .jsonObject["ExitNodeStatus"]
            ?.jsonObject?.get("ID")
            ?.jsonPrimitive?.contentOrNull
        !exitNodeId.isNullOrEmpty()
    }.getOrDefault(false)

    /**
     * Decides [VpnInfo.isTailscaleFullTunnel]. [probe] (the localapi request to
     * 100.100.100.100) runs only when some VPN interface looks like Tailscale:
     * it carries a Tailscale-range address ([isTailscaleAddress]) or is named
     * `tailscale*` (a name-only match with no address info still probes).
     * Android names Tailscale's interface `tun*`, indistinguishable from any
     * other VPN by name, hence the address check. With another VPN up and no
     * Tailscale, the SYN would be routed into that provider's tunnel and tell
     * it the user checks for Tailscale, so the result is `false` without
     * probing — the same value a failed or unconfirmed probe yields.
     */
    fun resolveTailscaleFullTunnel(vpnInterfaces: List<VpnIface>, probe: () -> Boolean): Boolean {
        val looksLikeTailscale = vpnInterfaces.any { iface ->
            VpnKind.fromInterfaces(listOf(iface.name)) == VpnKind.TAILSCALE ||
                iface.addresses.any(::isTailscaleAddress)
        }
        return if (looksLikeTailscale) probe() else false
    }

    /**
     * True if [address] (textual IPv4/IPv6, optional `%scope`) is in
     * 100.64.0.0/10 (CGNAT range Tailscale assigns) or fd7a:115c:a1e0::/48.
     */
    fun isTailscaleAddress(address: String): Boolean {
        val addr = address.trim().substringBefore('%').lowercase()
        if (addr.startsWith("fd7a:115c:a1e0:")) return true
        val octets = addr.split('.')
        if (octets.size != 4) return false
        val first = octets[0].toIntOrNull() ?: return false
        val second = octets[1].toIntOrNull() ?: return false
        return first == 100 && second in 64..127
    }
}

/** A VPN-pattern interface and its textual addresses (no android types). */
data class VpnIface(val name: String, val addresses: List<String>)
