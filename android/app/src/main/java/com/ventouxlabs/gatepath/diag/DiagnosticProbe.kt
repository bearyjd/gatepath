package com.ventouxlabs.gatepath.diag

/**
 * One axis of captive-portal diagnosis.
 *
 * Probes are stateless — they receive a [ProbeContext] snapshot and return a
 * single [DiagnosticReport]. They MUST NOT mutate the context, retain state
 * across calls, or run longer than [DiagnosticEngine.perProbeBudgetMs]. Per-D3
 * (confirmed 2026-05-08) the engine enforces the per-probe deadline via
 * `withTimeout`; probes that genuinely need longer should be split.
 *
 * Active probes (those that touch the network) MUST go through a callable on
 * [ProbeContext] rather than calling out directly, because each one has a
 * documented route: [ProbeContext.activeProbe] and [ProbeContext.httpFetch] use
 * the default route, [ProbeContext.boundProbe] is bound to the captive Wi-Fi.
 */
interface DiagnosticProbe {

    /** Stable identifier for the probe; used in audit logs. */
    val name: String

    suspend fun run(ctx: ProbeContext): DiagnosticReport
}
