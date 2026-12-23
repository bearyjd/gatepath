package com.ventouxlabs.gatepath.diag

import com.ventouxlabs.gatepath.network.ProbeResult
import kotlinx.coroutines.CoroutineScope

/** Below the engine's own per-probe budget, so a slow Wi-Fi still gets a verdict. */
internal const val BOUND_RECHECK_TIMEOUT_MS = 1_500L

/**
 * [ProbeContext.boundProbe] for the captive [network].
 *
 * [N] is `android.net.Network` in the app. It is non-null on purpose: a null
 * network means the default route, which says nothing about whether a VPN keeps
 * Gatepath off the Wi-Fi.
 */
internal fun <N : Any> boundCaptiveProbe(
    scope: CoroutineScope,
    network: N,
    testUrl: String,
    probe: suspend (N, String) -> ProbeResult,
): suspend () -> ProbeResult? = {
    awaitAtMost(scope, BOUND_RECHECK_TIMEOUT_MS) { probe(network, testUrl) }
}
