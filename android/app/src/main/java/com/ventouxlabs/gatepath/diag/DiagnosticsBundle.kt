package com.ventouxlabs.gatepath.diag

import com.ventouxlabs.gatepath.audit.AuditEntry
import com.ventouxlabs.gatepath.audit.UNKNOWN_PORTAL_DOMAIN
import com.ventouxlabs.gatepath.network.PortalProbeCapture
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json

/** Metadata header for a diagnostics bundle. Pure data — no android.* deps. */
data class BundleMeta(
    val generatedUtc: String,
    val appVersionName: String,
    val appVersionCode: Long,
    val androidRelease: String,
    val androidSdkInt: Int,
)

/**
 * Builds the human-readable diagnostics bundle a user shares from the app
 * (audit log + latest [DiagnosisResult]).
 *
 * Deliberately pure — no `android.*` imports — so the bundle assembly and, more
 * importantly, the redaction contract are exercised by the no-Android-SDK JVM
 * test suite (run-jvm-tests.sh). The Android glue that reads the real audit
 * file, gathers [BundleMeta], writes the file and fires `ACTION_SEND` lives in
 * `com.ventouxlabs.gatepath.share.DiagnosticsSharer`.
 *
 * ### Redaction (`redact = true`)
 * Scope: the network-identifying fields the desktop
 * `gatepath-netns-helper/packaging/collect-diagnostics.sh --redact` scrubs —
 * SSID, gateway IP, and portal domain — plus the certificate fingerprint and
 * validity window in the evidence section (see point 3). Applied in passes so
 * an identifier can't slip through a free-text field:
 * 1. **Audit entries** are scrubbed object-level ([redactEntry]) — a `null`
 *    identifier stays `null` (nothing to reveal), matching the desktop sed which
 *    only rewrites quoted string values; [AuditEntry.portalDomain] is always a
 *    string, so it is always replaced.
 * 2. The **diagnosis, evidence and console renders** are scrubbed of any
 *    identifier we know — from the audit log *and* from the current
 *    [IncidentEvidence]'s resolver answers, [IncidentEvidence.resolverWifi] /
 *    [IncidentEvidence.resolverDoh], and its [IncidentEvidence.portalHost]
 *    when it has a `.` in it — and have bare IP literals masked
 *    unconditionally. The evidence-sourced half is defence in depth, not
 *    solely a live leak fix: a Tunnelled, Blocked, DnsStrict, or Unknown
 *    incident never opens a session and so never writes an audit entry,
 *    leaving the audit half of the set empty; [IncidentEvidence.portalHost]
 *    is exactly the identifier that closes that gap for a session-less
 *    DnsStrict incident (previously tracked in issue #169 — the host never
 *    reached the evidence record at all). The resolver fields hold IP
 *    literals today, which the unconditional IP pass already masks, but
 *    harvesting them (and a dotted [IncidentEvidence.portalHost]) means any
 *    non-literal value they ever carry (and its echo in
 *    [IncidentEvidence.bindError] / [IncidentEvidence.fallbackError]) is
 *    scrubbed too, instead of depending on that pass. See
 *    [redactDiagnosisText].
 *
 *    The `.` requirement on [IncidentEvidence.portalHost] exists because
 *    captive portals routinely use a single-label host (`login`, `wifi`,
 *    `gateway`) — harvesting that as a substring-replace target would scrub
 *    every occurrence of an ordinary word across the whole bundle, e.g.
 *    inside `portal_completed`. A single-label host is still redacted, just
 *    structurally rather than by substring: its own `portal_host:` line in
 *    [renderEvidence] becomes `REDACTED` outright under `redact = true`,
 *    the same way the certificate fields in point 3 are.
 * 3. **Certificate fields** in the evidence section are redacted structurally,
 *    not by text substitution: [CertSummary.sha256Fingerprint] and the two
 *    validity epochs are replaced outright under `redact = true`, because a
 *    venue's certificate fingerprint and validity window identify it about as
 *    precisely as its SSID. [CertSummary.primaryError] and
 *    [CertSummary.selfSigned] are kept — low-cardinality and diagnostically
 *    essential. See [renderEvidence].
 *
 * The **probe capture** needs no pass of its own: [PortalProbeCapture] only
 * admits values that are safe to share, enforced at construction rather than
 * scrubbed here.
 *
 * ### WebView console capture (see docs/SECURITY_MODEL.md "Off-device
 * diagnostics: WebView console capture")
 * The console section is tagged with the incident id the capture was
 * recorded under ([consoleIncidentId]), so a reader never mistakes a stale
 * capture from an earlier session for the incident evidence rendered above
 * it. A capture with no id (the system-handoff activity, a debug session that
 * bypassed classification, or a file predating this field) is rendered as
 * "incident unknown", and when an incident is current a
 * `console_capture_incident_unknown` line says the pairing cannot be decided.
 * When both [consoleIncidentId] and [currentIncidentId] are known and differ,
 * a `console_capture_incident_mismatch` line makes the discrepancy explicit
 * instead of leaving a reader to assume they match. The id itself is a
 * process-local counter, not an identifier, so neither line is redacted.
 */
object DiagnosticsBundle {

    /** Replacement token for scrubbed values — matches the desktop script. */
    const val REDACTED = "REDACTED"

    // Same Json config as AuditLogWriter so re-serialized lines are byte-for-byte
    // the audit.jsonl schema a reader would expect.
    private val json = Json { encodeDefaults = true }

    // Bare IPv4 literal — probe errors / DNS answers echo these verbatim.
    // Also used by LogRedaction for the sign-in log. Digit lookarounds rather
    // than \b, so an address glued to a letter or underscore (`SIP_172.…`) is
    // still masked. \p{Nd} (any decimal digit) rather than \d, which is ASCII
    // on the JVM but Unicode on Android's ICU: the two engines then agree
    // (except for a digit outside the BMP right before the address, where
    // Java's lookbehind sees one surrogate), and ICU masks everything the old
    // \d did. The rest of a longer dotted run is
    // masked with it, so no octet survives next to the mask; it is matched as
    // one character class, not a repeated group, which Java's engine recurses
    // into once per repetition (a run of a few thousand octets overflowed the
    // stack).
    internal val IPV4 = Regex("""(?<!\p{Nd})(?:\p{Nd}{1,3}\.){3}\p{Nd}{1,3}(?:[.\p{Nd}]*\p{Nd})?(?!\p{Nd})""")

    // Bare IPv6 literal — resolver answers can be v6 too. Grammar-accurate: a
    // full form of exactly eight 1-to-4-hex groups, or a compressed form that
    // contains `::`. Lookarounds (rather than \b) reject a match glued to a
    // surrounding hex/colon/dot/hyphen run. A timestamp like `12:34:56` or
    // `T00:00:00Z` has neither eight groups nor `::`, so it can't match.
    internal val IPV6 = Regex(
        """(?<![0-9A-Za-z:.-])(?:(?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}""" +
            """|(?:[0-9a-fA-F]{1,4}:){1,7}:(?:[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{1,4}){0,6})?""" +
            """|::(?:[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{1,4}){0,6})?)(?![0-9A-Za-z:.-])""",
    )

    fun build(
        meta: BundleMeta,
        entries: List<AuditEntry>,
        diagnosis: DiagnosisResult?,
        probeCapture: PortalProbeCapture? = null,
        evidence: IncidentEvidence? = null,
        unreadableEntries: Int = 0,
        consoleEntries: List<ConsoleCaptureEntry> = emptyList(),
        consoleUnreadable: Int = 0,
        consoleIncidentId: Long? = null,
        currentIncidentId: Long? = null,
        redact: Boolean,
    ): String = buildString {
        appendLine("=== Gatepath diagnostics ===")
        appendLine("generated_utc: ${meta.generatedUtc}")
        appendLine("app_version: ${meta.appVersionName} (${meta.appVersionCode})")
        appendLine("android: ${meta.androidRelease} (API ${meta.androidSdkInt})")
        appendLine("redacted: $redact")
        appendLine("audit_entries: ${entries.size}")
        // Silence here would let a reader mistake a dropped line for an event
        // that never happened, so an incomplete log says so on its face.
        if (unreadableEntries > 0) {
            appendLine("audit_entries_unreadable: $unreadableEntries")
        }
        appendLine()

        appendLine("--- Latest diagnosis ---")
        val diagText = renderDiagnosis(diagnosis, redact)
        appendLine(if (redact) redactDiagnosisText(diagText, entries, evidence) else diagText)
        appendLine()

        appendLine("--- Latest portal probe capture ---")
        appendLine(renderProbeCapture(probeCapture))
        appendLine()

        appendLine("--- Incident evidence ---")
        val evidenceText = renderEvidence(evidence, redact)
        appendLine(if (redact) redactDiagnosisText(evidenceText, entries, evidence) else evidenceText)
        appendLine()

        appendLine("--- Audit log (audit.jsonl) ---")
        if (entries.isEmpty()) {
            appendLine("(no entries)")
        } else {
            for (entry in entries) {
                val e = if (redact) redactEntry(entry) else entry
                appendLine(json.encodeToString(e))
            }
        }
        appendLine()

        appendLine(renderConsoleHeader(consoleIncidentId))
        // Reported before the empty/non-empty split: a file whose every line
        // is corrupt has no entries, and must not read as "no capture" —
        // ConsoleCaptureReadResult promises a corrupt line is counted, not
        // silently dropped, and this is where that count surfaces.
        if (consoleUnreadable > 0) {
            appendLine("console_messages_unreadable: $consoleUnreadable")
        }
        if (consoleEntries.isEmpty()) {
            appendLine(
                if (consoleUnreadable > 0) "(no readable console messages)" else "(no console messages captured)",
            )
        } else {
            // A reader must never pair this section with the wrong incident's
            // evidence by assumption — see the class doc's console paragraph.
            renderConsoleIncidentNote(consoleIncidentId, currentIncidentId)?.let(::appendLine)
            for (c in consoleEntries) {
                val line = "[${c.level}] ${c.sourceHost}:${c.lineNumber} ${c.message}"
                appendLine(if (redact) redactConsoleText(line, entries, evidence) else line)
            }
        }
    }

    // Session tokens, API keys, and hashes a portal's JS might accidentally
    // log have no fixed shape, unlike the known identifiers scrubbed below —
    // this is a best-effort heuristic, not a guarantee (see SECURITY_MODEL.md
    // "Off-device diagnostics: WebView console capture"). JWT is applied
    // first so its three segments collapse to one REDACTED token instead of
    // three separate ones joined by dots; any further dotted parts (a
    // five-part JWE) go with it, matched as one character class rather than a
    // repeated group, which Java's engine recurses into once per repetition.
    // Both match whole runs of token characters, bounded by
    // lookarounds rather than \b: a word boundary sits inside `a-a-a…` before
    // every letter, and retrying JWT from each one was quadratic; ICU's \b
    // also differs from the JVM's next to non-ASCII text. `{8}[…]*` rather
    // than `{8,}`: ICU pushes a backtrack frame per character of an open count
    // and overflows its stack on a few hundred thousand, and a page controls
    // the console line's source host, which has no length cap.
    private val JWT = Regex(
        """(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{8}[A-Za-z0-9_-]*\.[A-Za-z0-9_-]{8}[A-Za-z0-9_-]*""" +
            """\.[A-Za-z0-9_-]{8}[A-Za-z0-9_-]*""" +
            """(?:[.A-Za-z0-9_-]*[A-Za-z0-9_-])?(?![A-Za-z0-9_-])""",
    )
    private val LONG_TOKEN = Regex("""(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{20}[A-Za-z0-9_-]*(?![A-Za-z0-9_-])""")

    private val MAC_COLON_OR_DOT = Regex(
        """(?<![0-9A-Fa-f])[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}(?![0-9A-Fa-f])|""" +
            """(?<![0-9A-Fa-f.])[0-9A-Fa-f]{4}(?:\.[0-9A-Fa-f]{4}){2}(?![0-9A-Fa-f.])""",
    )

    /**
     * MAC addresses [LogRedaction] leaves alone: any run of exactly 12 hex
     * digits (in JSON, or after a key such as `client_mac=`), groups of four or
     * six (`aabb-ccdd-eeff`, `aabbcc-ddeeff`), underscores, and one right
     * after an escape such as `%20`. It can hide an ordinary 12-digit id, which
     * a file the user is told is redacted can afford.
     */
    private val MAC_LOOSE = Regex(
        """(?:(?<![0-9A-Za-z])|(?<=%[0-9A-Fa-f]{2}))""" +
            """(?:[0-9A-Fa-f]{2}(?:[:_-][0-9A-Fa-f]{2}){5}|[0-9A-Fa-f]{4}(?:[._-][0-9A-Fa-f]{4}){2}|""" +
            """[0-9A-Fa-f]{6}[_-][0-9A-Fa-f]{6}|[0-9A-Fa-f]{12})(?![0-9A-Za-z])""",
    )

    /**
     * Console text gets the known-identifier/IPv4 scrub first, then the
     * generic token pass. Order matters: LONG_TOKEN matches any 20+ char
     * alphanumeric run, so running it first could eat *part* of a known
     * identifier (e.g. a long portal subdomain) before the known-identifier
     * pass gets a chance to recognize and mask the whole thing, leaking a
     * fragment. Running known-identifier first is safe because its
     * replacement is the literal "REDACTED" (8 chars), below the 20-char
     * LONG_TOKEN threshold, so it isn't re-matched by the generic pass.
     * [maskAddresses] comes last for the same reason: a MAC address with
     * dashes, or an escape it decodes, can sit inside a token, and what is left
     * on either side would be too short to be masked. A MAC with colons or dots
     * goes first instead, or a token in front would take its first digits.
     */
    private fun redactConsoleText(text: String, entries: List<AuditEntry>, evidence: IncidentEvidence?): String {
        val knownMasked = maskKnown(text, entries, evidence).replace(MAC_COLON_OR_DOT, "[mac]")
        return maskAddresses(knownMasked.replace(JWT, REDACTED).replace(LONG_TOKEN, REDACTED))
    }

    private fun redactEntry(entry: AuditEntry): AuditEntry = entry.copy(
        ssid = entry.ssid?.let { REDACTED },
        gatewayIp = entry.gatewayIp?.let { REDACTED },
        portalDomain = REDACTED,
    )

    /**
     * Scrubs the diagnosis free-text so redaction stays honest there too:
     * replaces every identifier we can name — from the audit log *and* from
     * the current incident's [IncidentEvidence] — (longest-first, so a domain
     * isn't half-masked by a substring) and masks bare IP literals.
     *
     * The evidence-sourced half is not optional: a Tunnelled, Blocked,
     * DnsStrict, or Unknown incident never opens a session and so never
     * writes an audit entry, leaving `entries` empty. Without also reading
     * [IncidentEvidence.resolverWifi] / [IncidentEvidence.resolverDoh], a
     * resolver-answer hostname that [IncidentEvidence.bindError] or
     * [IncidentEvidence.fallbackError] independently echoes would have
     * nothing in `known` to match against and would leak.
     */
    private fun redactDiagnosisText(text: String, entries: List<AuditEntry>, evidence: IncidentEvidence? = null): String =
        maskAddresses(maskKnown(text, entries, evidence))

    /** Line by line: MAC addresses, and whatever URL a message quotes, cut to its origin. */
    private fun maskAddresses(text: String): String =
        text.split('\n').joinToString("\n") { LogRedaction.redact(cutUrls(it)).replace(MAC_LOOSE, "[mac]") }

    /** `\u002F` and the other escapes of a URL's delimiters, then any backslashes in front of a slash. */
    private fun unescapeJson(line: String): String {
        var text = line
        for (c in "/:?#") {
            val escape = "\\u00" + c.code.toString(16)
            text = text.replace(escape, c.toString(), ignoreCase = true)
        }
        val out = StringBuilder(text.length)
        for (c in text) {
            if (c == '/') while (out.endsWith('\\')) out.setLength(out.length - 1)
            out.append(c)
        }
        return out.toString()
    }

    /**
     * Drops everything after the host of each URL, and every other query or
     * fragment, up to a space, a double quote or an angle bracket.
     * [LogRedaction] also stops at quotes and parentheses, which a URL may
     * contain, and does not know the `http:\/\/` that JSON encoders write.
     * Escapes are decoded first, so that an encoded URL is cut the same way.
     */
    private fun cutUrls(line: String): String {
        val text = LogRedaction.decodeDelimiterEscapes(unescapeJson(line))
        val out = StringBuilder(text.length)
        var inHost = false
        var cutting = false
        var i = 0
        while (i < text.length) {
            val c = text[i]
            if (c.isWhitespace() || c == '"' || c == '<' || c == '>') {
                inHost = false
                cutting = false
            } else if (cutting) {
                i++
                continue
            } else if (!inHost && text.startsWith("://", i)) {
                out.append("://")
                inHost = true
                i += 3
                continue
            } else if (c == '?' || c == '#' || (inHost && c in "/'()")) {
                cutting = true
                continue
            }
            out.append(c)
            i++
        }
        return out.toString()
    }

    /** The named identifiers and bare IP literals of [redactDiagnosisText]. */
    private fun maskKnown(text: String, entries: List<AuditEntry>, evidence: IncidentEvidence?): String {
        val known = buildSet {
            for (e in entries) {
                e.ssid?.takeIf { it.isNotBlank() }?.let { add(it) }
                e.gatewayIp?.takeIf { it.isNotBlank() }?.let { add(it) }
                e.portalDomain.takeIf { it.isNotBlank() && it != UNKNOWN_PORTAL_DOMAIN }?.let { add(it) }
            }
            evidence?.resolverWifi?.forEach { it.takeIf { v -> v.isNotBlank() }?.let { add(it) } }
            evidence?.resolverDoh?.forEach { it.takeIf { v -> v.isNotBlank() }?.let { add(it) } }
            // A single-label host (see the class doc's point 2) is deliberately
            // excluded here — it is redacted structurally in renderEvidence's
            // `portal_host:` line instead, so it doesn't scrub that word
            // wherever else it appears in the bundle.
            evidence?.portalHost?.takeIf { it.isNotBlank() && it.contains('.') }?.let { add(it) }
        }.sortedByDescending { it.length }

        var out = text
        for (value in known) {
            out = out.replace(value, REDACTED)
        }
        return out.replace(IPV4, REDACTED).replace(IPV6, REDACTED)
    }

    /**
     * `(incident N)` when the capture is tagged, or `(most recent capture;
     * incident unknown)` for a capture written before this field existed (or
     * a debug session with no incident at all) — never silently rendered as
     * if it belonged to whichever incident is current.
     */
    private fun renderConsoleHeader(consoleIncidentId: Long?): String =
        if (consoleIncidentId != null) {
            "--- WebView console (incident $consoleIncidentId) ---"
        } else {
            "--- WebView console (most recent capture; incident unknown) ---"
        }

    /**
     * The line that keeps a reader from pairing the console capture with the
     * evidence above it by assumption, or null when there is nothing to say.
     *
     * Two cases speak, one stays silent. Both ids known and different is a
     * `mismatch`. Capture untagged while an incident is current is
     * `unknown`: the capture came from a session that had no incident id (the
     * system-handoff activity, the debug force-active path, or a file written
     * before tagging existed), so whether it belongs to the incident above
     * cannot be decided either way — saying nothing here would let "incident
     * unknown" in the header read as "presumably this one". When no incident
     * is current there is no evidence above to be paired with, so no line.
     */
    private fun renderConsoleIncidentNote(consoleIncidentId: Long?, currentIncidentId: Long?): String? =
        when {
            currentIncidentId == null -> null
            consoleIncidentId == null ->
                "console_capture_incident_unknown: capture is untagged, evidence above is incident " +
                    "$currentIncidentId; do not assume they describe the same incident"
            consoleIncidentId != currentIncidentId ->
                "console_capture_incident_mismatch: captured during incident $consoleIncidentId, " +
                    "evidence above is incident $currentIncidentId"
            else -> null
        }

    private fun renderDiagnosis(diagnosis: DiagnosisResult?, redact: Boolean): String {
        if (diagnosis == null) return "(no diagnosis captured)"
        return buildString {
            appendLine("top_finding: ${renderReport(diagnosis.top, redact)}")
            appendLine("recommended_action: ${renderAction(diagnosis.recommended)}")
            append("all_findings:")
            for (check in diagnosis.checks) {
                append("\n  - ${check.probeName}: ${renderReport(check.report, redact)}")
            }
        }
    }

    /**
     * No redaction branch, deliberately: [PortalProbeCapture] only admits
     * values that are safe to share, so there is nothing here to scrub. It
     * carries no body-derived field for the same reason — a gateway controls
     * its own response, so a length or a digest is an identifier channel it
     * can vary per device.
     */
    private fun renderProbeCapture(capture: PortalProbeCapture?): String =
        renderCaptureLines(capture, prefix = "")

    /**
     * Shared by [renderProbeCapture] and [renderEvidence] so the standalone
     * "latest capture" section and the capture embedded per-incident render
     * identically, just under a different key prefix.
     */
    private fun renderCaptureLines(capture: PortalProbeCapture?, prefix: String): String {
        if (capture == null) return "${prefix}capture: (no intercepted response captured)"
        return buildString {
            appendLine("${prefix}http_status: ${capture.httpStatus}")
            appendLine("${prefix}content_type: ${capture.contentType ?: "(absent)"}")
            append("${prefix}redirect_signal: ${capture.redirectSignal}")
        }
    }

    private fun renderEvidence(e: IncidentEvidence?, redact: Boolean): String {
        if (e == null) return "(no incident evidence captured)"
        return buildString {
            appendLine("confinement: ${e.confinement}")
            appendLine("portal_host: ${renderPortalHost(e.portalHost, redact)}")
            appendLine("probe_path: ${e.probePath}")
            appendLine("vpn_kind: ${e.vpnKind}")
            appendLine("vpn_interfaces: ${if (e.vpnInterfaces.isEmpty()) "(none)" else e.vpnInterfaces.joinToString(", ")}")
            appendLine("private_dns_strict: ${e.privateDnsStrict}")
            appendLine(renderCaptureLines(e.probeCapture, prefix = "probe_"))
            appendLine("resolver_wifi: ${if (e.resolverWifi.isEmpty()) "(none)" else e.resolverWifi.joinToString(", ")}")
            appendLine("resolver_doh: ${if (e.resolverDoh.isEmpty()) "(none)" else e.resolverDoh.joinToString(", ")}")
            val c = e.certSummary
            if (c == null) {
                appendLine("cert: (no certificate error observed)")
            } else {
                // primaryError and selfSigned are low-cardinality and
                // diagnostically essential, so they survive redaction; the
                // fingerprint and validity window identify the venue about as
                // precisely as its SSID, so both are replaced outright rather
                // than left to a text-substitution pass over the render.
                appendLine("cert_primary_error: ${c.primaryError}")
                appendLine("cert_not_before_epoch_ms: ${renderCertEpoch(c.notBeforeEpochMillis, redact)}")
                appendLine("cert_not_after_epoch_ms: ${renderCertEpoch(c.notAfterEpochMillis, redact)}")
                appendLine("cert_self_signed: ${c.selfSigned}")
                appendLine("cert_sha256: ${renderCertFingerprint(c.sha256Fingerprint, redact)}")
            }
            appendLine("bind_error: ${e.bindError ?: "(none)"}")
            append("fallback_error: ${e.fallbackError ?: "(none)"}")
        }
    }

    /**
     * `portal_host:` is redacted structurally, not by the substring pass in
     * [redactDiagnosisText] — that pass only harvests a dotted host (see the
     * class doc's point 2), so a single-label host like `login` would
     * otherwise render unredacted here even though it's exactly the
     * identifier this line exists to hide. An absent host has nothing to
     * reveal, so it stays `(absent)` even under redaction.
     */
    private fun renderPortalHost(host: String?, redact: Boolean): String = when {
        host == null -> "(absent)"
        redact -> REDACTED
        else -> host
    }

    /** An absent epoch has nothing to reveal, so it stays `(absent)` even under redaction. */
    private fun renderCertEpoch(epochMillis: Long?, redact: Boolean): String = when {
        epochMillis == null -> "(absent)"
        redact -> REDACTED
        else -> epochMillis.toString()
    }

    /** An absent fingerprint has nothing to reveal, so it stays `(absent)` even under redaction. */
    private fun renderCertFingerprint(fingerprint: String, redact: Boolean): String = when {
        fingerprint.isEmpty() -> "(absent)"
        redact -> REDACTED
        else -> fingerprint
    }

    private fun renderReport(r: DiagnosticReport, redact: Boolean): String = when (r) {
        is DiagnosticReport.Healthy ->
            "Healthy"
        is DiagnosticReport.VpnBlocking ->
            "VpnBlocking(interface=${r.interfaceName}, fullTunnel=${r.isFullTunnel}, confirmed=${r.confirmed})"
        is DiagnosticReport.DnsHijack ->
            "DnsHijack(host=${r.hostProbed}, system=${r.systemAnswer}, doh=${r.doHAnswer})"
        is DiagnosticReport.PrivateDnsBlocking ->
            "PrivateDnsBlocking(resolver=${r.resolverHost ?: "auto"})"
        is DiagnosticReport.HttpProxyBlocking ->
            "HttpProxyBlocking(${r.description})"
        is DiagnosticReport.SandboxedWebView ->
            "SandboxedWebView(code=${r.errorCode}, desc=${r.errorDescription})"
        is DiagnosticReport.HttpsOnlyCaptive ->
            "HttpsOnlyCaptive(${r.httpsErrorMessage})"
        is DiagnosticReport.CellularFallback ->
            "CellularFallback(validated=${r.cellularValidated})"
        is DiagnosticReport.NoDnsServers ->
            "NoDnsServers"
        is DiagnosticReport.PortalRedirectLoop ->
            "PortalRedirectLoop(chain=${renderChain(r.chain, redact)})"
        is DiagnosticReport.ClockSkew ->
            "ClockSkew(skewSeconds=${r.skewSeconds})"
        is DiagnosticReport.Inconclusive ->
            "Inconclusive(errors=${r.probeErrors.joinToString("; ")})"
    }

    /**
     * Never the URLs: a portal's carry the MAC address and session token in
     * their path and query. Origins are enough to follow the loop; with
     * [redact] each host becomes `hostN`, the same number for the same host.
     */
    private fun renderChain(chain: List<String>, redact: Boolean): String {
        val origins = chain.map { LogRedaction.origin(it) }
        val hops = if (!redact) origins else {
            val hosts = origins.mapNotNull(::hostOfOrigin).distinct()
            origins.map { origin ->
                // A placeholder such as "(relative URL)" names no host.
                val host = hostOfOrigin(origin) ?: return@map origin
                val (scheme, authority) = origin.split("://", limit = 2)
                "$scheme://host${hosts.indexOf(host) + 1}${authority.drop(host.length)}"
            }
        }
        val repeats = chain.indexOf(chain.lastOrNull())
        return hops.joinToString(" -> ") + if (repeats in 0 until chain.lastIndex) " (back to hop ${repeats + 1})" else ""
    }

    /** The host in a [LogRedaction.origin] result, lowercase and without the port; null if there is none. */
    private fun hostOfOrigin(origin: String): String? {
        if ("://" !in origin) return null
        val authority = origin.substringAfter("://").lowercase()
        // An IPv6 host has colons of its own, inside brackets.
        return if (authority.startsWith("[")) authority.substringBefore("]") + "]" else authority.substringBefore(":")
    }

    private fun renderAction(a: RecommendedAction): String = when (a) {
        is RecommendedAction.NoActionAvailable -> "none"
        is RecommendedAction.UserAction -> "[${a.id}] ${a.instruction}"
    }
}
