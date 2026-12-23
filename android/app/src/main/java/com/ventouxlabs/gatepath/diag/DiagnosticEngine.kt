package com.ventouxlabs.gatepath.diag

import kotlinx.coroutines.Deferred
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.withTimeout
import kotlinx.coroutines.withTimeoutOrNull

/** One probe's named outcome from an engine run. */
data class ProbeCheck(
    val probeName: String,
    val report: DiagnosticReport,
)

/** Result of one engine run — top finding + every probe's named outcome. */
data class DiagnosisResult(
    val top: DiagnosticReport,
    val checks: List<ProbeCheck>,
    val recommended: RecommendedAction,
)

/** How long the engine waits for one probe before calling it inconclusive. */
internal const val PER_PROBE_BUDGET_MS = 2_000L

/**
 * Orchestrator. Runs a battery of [DiagnosticProbe]s in parallel under a
 * total wall-clock budget (D3, confirmed 2026-05-08: 5s total, 2s per probe),
 * then ranks the non-`Healthy` reports and returns the top finding plus a
 * [RecommendedAction] descriptor.
 *
 * Engine is pure — no Android dependencies — so its ranking and
 * deadline-enforcement logic is JVM-testable directly. The platform glue lives
 * in `MainViewModel`, which calls [run] on each `CaptiveIncident`
 * event from `CaptivePortalMonitor`.
 *
 * Single source of truth for severity ordering: [rankOf]. UI rendering MUST
 * NOT re-rank — if priority changes, change it here.
 */
class DiagnosticEngine(
    private val probes: List<DiagnosticProbe>,
    private val totalBudgetMs: Long = 5_000,
    private val perProbeBudgetMs: Long = PER_PROBE_BUDGET_MS,
) {

    @OptIn(ExperimentalCoroutinesApi::class)
    suspend fun run(ctx: ProbeContext): DiagnosisResult = coroutineScope {
        val deferred: List<Deferred<DiagnosticReport>> = probes.map { probe ->
            async {
                runCatching {
                    withTimeout(perProbeBudgetMs) { probe.run(ctx) }
                }.getOrElse { ex ->
                    DiagnosticReport.Inconclusive(
                        listOf("${probe.name}: ${ex.message ?: ex.javaClass.simpleName}"),
                    )
                }
            }
        }

        val reports = withTimeoutOrNull(totalBudgetMs) { deferred.awaitAll() }
            ?: deferred.mapIndexed { i, d ->
                if (d.isCompleted) {
                    d.getCompleted()
                } else {
                    d.cancel()
                    DiagnosticReport.Inconclusive(listOf("${probes[i].name}: total budget exceeded"))
                }
            }

        val checks = probes.mapIndexed { i, probe -> ProbeCheck(probe.name, reports[i]) }
        val nonHealthy = reports.filterNot { it is DiagnosticReport.Healthy }
        val ranked = nonHealthy.sortedByDescending(::rankOf)
        val top = ranked.firstOrNull() ?: DiagnosticReport.Healthy

        DiagnosisResult(
            top = top,
            checks = checks,
            recommended = recommendedActionFor(top),
        )
    }

    private fun rankOf(report: DiagnosticReport): Int = when (report) {
        // Unconfirmed: below every specific finding that could be the real
        // cause, above the ones a VPN itself tends to produce.
        is DiagnosticReport.VpnBlocking -> if (report.confirmed) 100 else 52
        is DiagnosticReport.DnsHijack -> 90
        is DiagnosticReport.NoDnsServers -> 85
        is DiagnosticReport.PrivateDnsBlocking -> 80
        is DiagnosticReport.HttpProxyBlocking -> 70
        is DiagnosticReport.PortalRedirectLoop -> 65
        is DiagnosticReport.SandboxedWebView -> 60
        is DiagnosticReport.ClockSkew -> 55
        is DiagnosticReport.CellularFallback -> 50
        is DiagnosticReport.HttpsOnlyCaptive -> 40
        is DiagnosticReport.Inconclusive -> 10
        is DiagnosticReport.Healthy -> 0
    }

    private fun recommendedActionFor(report: DiagnosticReport): RecommendedAction = when (report) {
        is DiagnosticReport.VpnBlocking -> RecommendedAction.UserAction(
            id = RecommendedAction.Ids.PAUSE_VPN,
            instruction = if (report.confirmed) {
                "Your VPN (${report.interfaceName}) is blocking captive sign-in. " +
                    "Exclude Gatepath in your VPN app. It stays outside the VPN until you undo that. " +
                    "If it is still blocked, turn off \"Block connections without VPN\", sign in, then turn it back on."
            } else {
                "Your VPN (${report.interfaceName}) may be blocking captive sign-in. " +
                    "If Gatepath is not excluded in your VPN app yet, exclude it and reconnect to this Wi-Fi. " +
                    "If it already is, turn off \"Block connections without VPN\", sign in, then turn it back on."
            },
        )
        is DiagnosticReport.PrivateDnsBlocking -> RecommendedAction.UserAction(
            id = RecommendedAction.Ids.OPEN_PRIVATE_DNS_SETTINGS,
            instruction = buildString {
                append("Private DNS is blocking captive sign-in")
                if (report.resolverHost != null) append(" (${report.resolverHost})")
                append(". Set Private DNS to Off (or Automatic) for this network in Settings.")
            },
        )
        is DiagnosticReport.HttpProxyBlocking -> RecommendedAction.UserAction(
            id = RecommendedAction.Ids.DISABLE_HTTP_PROXY,
            instruction = "An HTTP proxy (${report.description}) is intercepting the captive redirect. Disable it for this network.",
        )
        is DiagnosticReport.CellularFallback -> RecommendedAction.UserAction(
            id = RecommendedAction.Ids.DISABLE_CELLULAR,
            instruction = "Cellular is masking the captive WiFi state. Turn off mobile data temporarily, then retry.",
        )
        is DiagnosticReport.SandboxedWebView -> RecommendedAction.UserAction(
            id = RecommendedAction.Ids.APPLY_WEBVIEW_BRIDGE,
            instruction = "WebView routing didn't reach the captive interface. The bridge fix is queued for Phase 3.5.",
        )
        is DiagnosticReport.NoDnsServers -> RecommendedAction.UserAction(
            id = RecommendedAction.Ids.RECONNECT_NETWORK,
            instruction = "This network gave no DNS servers — the connection is half-broken. Forget or reconnect to the network in Wi-Fi settings.",
        )
        is DiagnosticReport.PortalRedirectLoop -> RecommendedAction.UserAction(
            id = RecommendedAction.Ids.RECONNECT_NETWORK,
            instruction = "The sign-in page is stuck in a redirect loop (${report.chain.size} hops). Forget or reconnect to the network in Wi-Fi settings.",
        )
        is DiagnosticReport.ClockSkew -> RecommendedAction.UserAction(
            id = RecommendedAction.Ids.OPEN_DATE_TIME_SETTINGS,
            instruction = "Your clock is off by about ${report.skewSeconds / 60} minutes, which breaks secure connections to the portal. Enable automatic date & time in Settings.",
        )
        is DiagnosticReport.DnsHijack,
        is DiagnosticReport.HttpsOnlyCaptive,
        is DiagnosticReport.Inconclusive,
        is DiagnosticReport.Healthy -> RecommendedAction.NoActionAvailable
    }
}
