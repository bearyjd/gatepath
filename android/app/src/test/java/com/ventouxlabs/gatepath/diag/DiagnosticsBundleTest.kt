package com.ventouxlabs.gatepath.diag

import com.ventouxlabs.gatepath.audit.AuditEntry
import com.ventouxlabs.gatepath.network.PortalProbeCapture
import kotlinx.serialization.json.Json
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.lang.reflect.Modifier

/**
 * Pure-JVM tests for [DiagnosticsBundle] — the shareable-bundle builder and its
 * redaction. No Android SDK: runs under run-jvm-tests.sh alongside the other
 * diag/audit tests.
 *
 * The redaction contract mirrors the desktop
 * `gatepath-netns-helper/packaging/collect-diagnostics.sh --redact`
 * (ssid, gateway_ip, portal_domain).
 */
class DiagnosticsBundleTest {

    private val meta = BundleMeta(
        generatedUtc = "2026-07-01T00:00:00Z",
        appVersionName = "1.0.0",
        appVersionCode = 1,
        androidRelease = "14",
        androidSdkInt = 34,
    )

    private fun entry(
        ssid: String? = "HomeWiFi-5G",
        gatewayIp: String? = "192.168.1.1",
        portalDomain: String = "portal.example.com",
    ) = AuditEntry(
        timestampUtc = "2026-07-01T00:01:00Z",
        ssid = ssid,
        gatewayIp = gatewayIp,
        portalDomain = portalDomain,
        vpnInterfacesDetected = emptyList(),
        vpnWarningShown = false,
        sessionOpenedUtc = "2026-07-01T00:00:00Z",
        sessionClosedUtc = "2026-07-01T00:01:00Z",
        closeReason = "portal_completed",
        durationSeconds = 60,
        observedNavigationAttempts = 0,
        observedResourceRequests = 0,
    )

    @Test
    fun `redact removes wifi name, gateway ip and portal domain`() {
        val out = DiagnosticsBundle.build(meta, listOf(entry()), diagnosis = null, redact = true)

        assertFalse("SSID must not leak", out.contains("HomeWiFi-5G"))
        assertFalse("gateway IP must not leak", out.contains("192.168.1.1"))
        assertFalse("portal domain must not leak", out.contains("portal.example.com"))
        assertTrue("redacted fields marked", out.contains("REDACTED"))
    }

    @Test
    fun `no redact preserves the raw identifiers`() {
        val out = DiagnosticsBundle.build(meta, listOf(entry()), diagnosis = null, redact = false)

        assertTrue(out.contains("HomeWiFi-5G"))
        assertTrue(out.contains("192.168.1.1"))
        assertTrue(out.contains("portal.example.com"))
        assertFalse("nothing redacted when redact=false", out.contains("REDACTED"))
    }

    @Test
    fun `null identifiers stay null under redaction`() {
        val out = DiagnosticsBundle.build(
            meta,
            listOf(entry(ssid = null, gatewayIp = null)),
            diagnosis = null,
            redact = true,
        )

        // A null identifier has nothing to reveal, so it is left as null — this
        // matches the desktop sed pattern, which only rewrites quoted values.
        assertTrue(out.contains("\"ssid\":null"))
        assertTrue(out.contains("\"gateway_ip\":null"))
        // portal_domain is always a string, so it is always redacted.
        assertTrue(out.contains("\"portal_domain\":\"REDACTED\""))
    }

    @Test
    fun `audit lines round-trip as valid audit json`() {
        val json = Json { encodeDefaults = true }
        val out = DiagnosticsBundle.build(
            meta,
            listOf(entry(), entry(ssid = "Cafe-Guest")),
            diagnosis = null,
            redact = false,
        )

        val jsonLines = out.lineSequence().filter { it.trimStart().startsWith("{") }.toList()
        assertEquals("one line per audit entry", 2, jsonLines.size)
        // Each line must decode back into an AuditEntry (schema-faithful).
        jsonLines.forEach { line -> json.decodeFromString<AuditEntry>(line) }
    }

    @Test
    fun `header carries app and platform metadata`() {
        val out = DiagnosticsBundle.build(meta, entries = emptyList(), diagnosis = null, redact = false)

        assertTrue(out.contains("1.0.0"))
        assertTrue(out.contains("API 34"))
        assertTrue(out.contains("2026-07-01T00:00:00Z"))
        assertTrue("empty log is stated explicitly", out.contains("(no entries)"))
    }

    @Test
    fun `redact scrubs a portal domain echoed in the diagnosis text`() {
        // A probe error can embed the portal domain (e.g. UnknownHostException);
        // redaction must catch it there too, not only in the audit line.
        val diagnosis = DiagnosisResult(
            top = DiagnosticReport.HttpsOnlyCaptive("TLS handshake failed to portal.example.com"),
            checks = listOf(
                ProbeCheck("https", DiagnosticReport.HttpsOnlyCaptive("TLS handshake failed to portal.example.com")),
            ),
            recommended = RecommendedAction.NoActionAvailable,
        )
        val out = DiagnosticsBundle.build(meta, listOf(entry()), diagnosis, redact = true)

        assertFalse("portal domain must not leak via the diagnosis text", out.contains("portal.example.com"))
    }

    private val portalUrl = "http://login.vendor.example/guest/sid-7f3a?mac=AA-BB-CC-11-22-33&token=s3cr3t"

    /** One of every report type, each text field holding a portal URL and both MAC shapes. */
    private fun reportsQuotingAPortal(): List<DiagnosticReport> {
        val text = "failed at $portalUrl for aa:bb:cc:11:22:33"
        return listOf(
            DiagnosticReport.Healthy,
            DiagnosticReport.VpnBlocking(text, isFullTunnel = true, confirmed = true),
            DiagnosticReport.DnsHijack(text, text, text),
            DiagnosticReport.PrivateDnsBlocking(text),
            DiagnosticReport.HttpProxyBlocking(text),
            DiagnosticReport.SandboxedWebView(1, text),
            DiagnosticReport.HttpsOnlyCaptive(text),
            DiagnosticReport.CellularFallback(true),
            DiagnosticReport.NoDnsServers,
            DiagnosticReport.PortalRedirectLoop(listOf(portalUrl, "https://other.example/x?token=s3cr3t", portalUrl)),
            DiagnosticReport.ClockSkew(5),
            DiagnosticReport.Inconclusive(listOf(text, text)),
        )
    }

    @Test
    fun `no report type leaks a portal url or mac address into a redacted bundle`() {
        // A type added later must be added above.
        assertEquals(DiagnosticReport::class.java.permittedOrNestedNames(), reportsQuotingAPortal().map { it.javaClass.simpleName }.toSet())
        for (report in reportsQuotingAPortal()) {
            val diagnosis = DiagnosisResult(report, listOf(ProbeCheck("p", report)), RecommendedAction.NoActionAvailable)
            val out = DiagnosticsBundle.build(meta, listOf(entry()), diagnosis, redact = true).lowercase()
            for (secret in listOf("aa:bb:cc", "aa-bb-cc", "s3cr3t", "sid-7f3a")) {
                assertFalse("$secret leaked by ${report.javaClass.simpleName}: $out", secret in out)
            }
        }
    }

    private fun Class<*>.permittedOrNestedNames(): Set<String> =
        declaredClasses.filter { isAssignableFrom(it) }.map { it.simpleName }.toSet()

    @Test
    fun `a redirect loop keeps its shape without its urls in both modes`() {
        val loop = DiagnosticReport.PortalRedirectLoop(listOf(portalUrl, "https://other.example/x?token=s3cr3t", portalUrl))
        val diagnosis = DiagnosisResult(loop, emptyList(), RecommendedAction.NoActionAvailable)
        val redacted = DiagnosticsBundle.build(meta, emptyList(), diagnosis, redact = true)
        assertTrue(redacted, "http://host1 -> https://host2 -> http://host1 (back to hop 1)" in redacted)
        assertFalse(redacted, "vendor.example" in redacted || "other.example" in redacted)
        val full = DiagnosticsBundle.build(meta, emptyList(), diagnosis, redact = false)
        assertTrue(full, "http://login.vendor.example -> https://other.example -> http://login.vendor.example" in full)
        assertFalse(full, "s3cr3t" in full || "AA-BB" in full)
    }

    @Test
    fun `a redacted loop numbers hosts, whatever their scheme or port`() {
        fun render(vararg chain: String) = DiagnosticsBundle.build(
            meta, emptyList(),
            DiagnosisResult(DiagnosticReport.PortalRedirectLoop(chain.toList()), emptyList(), RecommendedAction.NoActionAvailable),
            redact = true,
        ).lineSequence().first { it.startsWith("top_finding") }.substringAfter("chain=")
        assertEquals(
            "http://host1 -> https://host1 -> http://host1:8080 -> http://host1 (back to hop 1))",
            render("http://p.example/a", "https://P.example/a", "http://p.example:8080/a", "http://p.example/a"),
        )
        assertEquals("(relative URL) -> http://host1 -> (unparseable URL))", render("/login", "http://p.example/", "http://b.example/y|2"))
    }

    private fun redactedConsole(message: String): String =
        DiagnosticsBundle.build(meta, emptyList(), diagnosis = null, consoleEntries = listOf(consoleEntry(message)), redact = true)

    @Test
    fun `a mac address or an escape inside a token does not expose the rest of it`() {
        for (token in listOf(
            "sid7f3a91c2-AA-BB-CC-11-22-33-1719239911",
            "guest-7f3a9c-AA-BB-CC-11-22-33-k9x2q7",
            "mac=aabbcc112233ghjkmnpq77",
            "0a1b2c3d4e5f6a7b8c9d-AA:BB:CC:11:22:33",
            "AAAAAAAA%2FBBBBBBBBBBBBBBBBBB",
        )) {
            val out = redactedConsole("tok $token")
            for (part in listOf("7f3a", "k9x2q7", "ghjkmnpq77", "BB:CC", "0a1b2c", "BBBBBB")) {
                assertFalse("$token: $out", part in out)
            }
        }
    }

    @Test
    fun `redact masks a mac address without separators, in json, or after an escape`() {
        for (message in listOf(
            "{\"mac\":\"aabbccddeeff\",\"x\":1}", "client_mac=aabbccddeeff", "clientMac: AABBCCDDEEFF",
            "joined aabbccddeeff", "client aabb-ccdd-eeff x", "/guest/aabb-ccdd-eeff", "aabbcc-ddeeff", "aa_bb_cc_dd_ee_ff",
            "/login/aabbccddeeff?t=1", "client%20aa:bb:cc:dd:ee:ff", "client%20aabbccddeeff",
        )) {
            val out = redactedConsole(message).lowercase()
            assertFalse("$message: $out", "aabbccddeeff" in out.filter { it.isLetterOrDigit() })
        }
    }

    @Test
    fun `redact cuts a whole url, whatever it contains`() {
        for (message in listOf(
            "Location: http://p.example/g?x=(tok-9)&t=s3cr3t", "http://p.example/g/John's/s3cr3t",
            "{\"u\":\"http:\\/\\/p.example\\/g\\/s3cr3t\"}", "/g?x=(a)&t=s3cr3t", "http://p.example#(a)s3cr3t",
            "go http%3A%2F%2Fp.example%2Fg%3Fx=(tok)&t=s3cr3t end", "go /r/http%3A%2F%2Fp.example%2Fg%2FJohn's%2Fs3cr3t end",
            "go /g%3Fx=(a)&t=s3cr3t end", "{\"u\":\"http:\\u002F\\u002Fp.example\\u002Fg\\u002Fs3cr3t\"}",
            "{\\\"u\\\":\\\"http:\\\\\\/\\\\\\/p.example\\\\\\/s3cr3t\\\"}",
        )) {
            assertFalse(message, "s3cr3t" in redactedConsole(message))
        }
        val kept = redactedConsole("loading http://p.example/a then \"http://q.example:8080/b\" failed")
        assertTrue(kept, "loading http://p.example then \"http://q.example:8080\" failed" in kept)
    }

    @Test
    fun `redact masks a mac address and cuts a url in a console message`() {
        val message = "client AA-BB-CC-11-22-33 aa:bb:cc:11:22:33 at $portalUrl"
        val out = DiagnosticsBundle.build(meta, emptyList(), diagnosis = null, consoleEntries = listOf(consoleEntry(message)), redact = true)
        assertTrue(out, "client [mac] [mac] at" in out)
        assertFalse(out, "s3cr3t" in out || "sid-7f3a" in out)
    }

    @Test
    fun `an unknown portal domain does not scrub that word elsewhere`() {
        val diagnosis = DiagnosisResult(
            top = DiagnosticReport.Inconclusive(listOf("vpn: tun0 (unknown)")),
            checks = emptyList(),
            recommended = RecommendedAction.NoActionAvailable,
        )
        val out = DiagnosticsBundle.build(meta, listOf(entry(portalDomain = "(unknown)")), diagnosis, redact = true)
        assertTrue(out, out.contains("tun0 (unknown)"))
    }

    @Test
    fun `redact masks ip literals in the diagnosis text`() {
        val diagnosis = DiagnosisResult(
            top = DiagnosticReport.DnsHijack(
                hostProbed = "connectivitycheck.gstatic.example",
                systemAnswer = "10.0.0.7",
                doHAnswer = "93.184.216.34",
            ),
            checks = listOf(
                ProbeCheck(
                    "dns",
                    DiagnosticReport.DnsHijack("connectivitycheck.gstatic.example", "10.0.0.7", "93.184.216.34"),
                ),
            ),
            recommended = RecommendedAction.NoActionAvailable,
        )
        val out = DiagnosticsBundle.build(meta, entries = emptyList(), diagnosis = diagnosis, redact = true)

        assertFalse("gateway/DNS IP must not leak", out.contains("10.0.0.7"))
        assertFalse("resolver IP must not leak", out.contains("93.184.216.34"))
    }

    @Test
    fun `no redact keeps the diagnosis ip literals intact`() {
        val diagnosis = DiagnosisResult(
            top = DiagnosticReport.DnsHijack("host.example", "10.0.0.7", "93.184.216.34"),
            checks = listOf(ProbeCheck("dns", DiagnosticReport.DnsHijack("host.example", "10.0.0.7", "93.184.216.34"))),
            recommended = RecommendedAction.NoActionAvailable,
        )
        val out = DiagnosticsBundle.build(meta, entries = emptyList(), diagnosis = diagnosis, redact = false)

        assertTrue(out.contains("10.0.0.7"))
        assertTrue(out.contains("93.184.216.34"))
    }

    @Test
    fun `latest diagnosis is rendered when present`() {
        val diagnosis = DiagnosisResult(
            top = DiagnosticReport.VpnBlocking(interfaceName = "tun0", isFullTunnel = true, confirmed = true),
            checks = listOf(
                ProbeCheck("vpn", DiagnosticReport.VpnBlocking(interfaceName = "tun0", isFullTunnel = true, confirmed = true)),
                ProbeCheck("ok", DiagnosticReport.Healthy),
            ),
            recommended = RecommendedAction.UserAction(RecommendedAction.PAUSE_VPN, "Pause your VPN"),
        )

        val out = DiagnosticsBundle.build(meta, entries = emptyList(), diagnosis = diagnosis, redact = false)

        assertTrue(out.contains("VpnBlocking"))
        assertTrue(out.contains("confirmed=true"))
        assertTrue(out.contains("tun0"))
        assertTrue(out.contains("Pause your VPN"))
    }

    @Test
    fun `absent diagnosis is stated, not omitted`() {
        val out = DiagnosticsBundle.build(meta, entries = emptyList(), diagnosis = null, redact = false)
        assertTrue(out.contains("no diagnosis captured"))
    }

    @Test
    fun `probe capture exports structural evidence but never a portal url or body`() {
        val capture = captureOf()
        val out = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            probeCapture = capture,
            redact = true,
        )

        assertTrue(out.contains("http_status: 200"))
        assertTrue(out.contains("redirect_signal: SCRIPTED_LOCATION"))
        assertFalse(out.contains("portal.example"))
        assertFalse(out.contains("token=secret"))
    }

    /**
     * A `Content-Type` is arbitrary gateway-controlled text, so a hostile
     * gateway must not be able to route a per-device value into a bundle the
     * user shares by hiding it in a header parameter.
     */
    @Test
    fun `a content-type carrying a session parameter cannot reach the bundle`() {
        val capture = captureOf(rawContentType = "text/html; session=abc123device")
        val out = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            probeCapture = capture,
            redact = true,
        )

        assertEquals("text/html", capture.contentType)
        assertFalse(out.contains("abc123device"))
        assertFalse(out.contains("session="))
    }

    /**
     * The absent-evidence paths. A bundle with no capture, or a capture whose
     * header the gateway never sent, must say so in words rather than printing
     * "null" and leaving a reader to guess whether the probe ran at all.
     */
    @Test
    fun `a missing capture and a missing header both read as prose, not null`() {
        val noCapture = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            probeCapture = null,
            redact = true,
        )
        assertTrue(noCapture.contains("(no intercepted response captured)"))
        assertFalse(noCapture.contains("null"))

        val noHeader = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            probeCapture = captureOf(rawContentType = null),
            redact = true,
        )
        assertTrue(noHeader.contains("content_type: (absent)"))
    }

    /**
     * A damaged log must degrade, not disappear, and must admit that it did.
     */
    @Test
    fun `unreadable entries are reported, and stay silent when there are none`() {
        val damaged = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            unreadableEntries = 3,
            redact = true,
        )
        assertTrue(damaged.contains("audit_entries_unreadable: 3"))

        val clean = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            redact = true,
        )
        assertFalse(clean.contains("audit_entries_unreadable"))
    }

    /**
     * Drift guard on what the probe capture is allowed to export.
     *
     * Every field here reaches a bundle the user shares off-device, in both
     * redaction modes, so each one must be non-identifying *by construction* —
     * a contract the type upholds at capture time, not something the renderer
     * can scrub after the fact.
     *
     * Asserting the field set makes adding one a deliberate decision. Two
     * earlier versions of this guard got that decision wrong in the same way:
     * `contentType` was listed safe because it came from the gateway, and
     * `bodyCharacters` because it was "only a length".
     *
     * The rule that actually separates the survivors from the removals is not
     * "gateway-controlled" — the gateway picks the status code too. It is
     * whether the value's space is **small, enumerated, and conspicuous to
     * vary**. `httpStatus` and `redirectSignal` qualify: a few bits each, and
     * encoding anything in them means returning absurd status codes. A body
     * length or digest does not: effectively unbounded, and a gateway varies
     * it invisibly by padding its own response.
     */
    @Test
    fun `every exported probe-capture field is privacy-safe by construction`() {
        val declared = PortalProbeCapture::class.java.declaredFields
            // A companion object contributes a static `Companion` field.
            .filterNot { Modifier.isStatic(it.modifiers) }
            .map { it.name }
            .toSet()

        val knownPrivacySafe = setOf(
            "httpStatus", // numeric status code
            "contentType", // narrowed to a known media type by the factory
            "redirectSignal", // enum over a closed set
        )

        assertEquals(
            "PortalProbeCapture's fields changed. Every field is written into the " +
                "shared diagnostics bundle unredacted, in both modes, so a new one must " +
                "be safe by construction. A gateway-controlled value is admissible only " +
                "when its space is small, enumerated and conspicuous to vary (httpStatus, " +
                "redirectSignal). A body length or digest is not: effectively unbounded, " +
                "and varied invisibly by padding the response.",
            knownPrivacySafe,
            declared,
        )
    }

    /** A capture whose fields are all unremarkable, so a test varies only what it is about. */
    private fun captureOf(rawContentType: String? = "text/html") = PortalProbeCapture.of(
        httpStatus = 200,
        rawContentType = rawContentType,
        redirectSignal = PortalProbeCapture.RedirectSignal.SCRIPTED_LOCATION,
    )

    private fun consoleEntry(message: String, level: String = "ERROR", sourceHost: String = "portal.example.com") =
        ConsoleCaptureEntry(
            level = level,
            sourceHost = sourceHost,
            lineNumber = 42,
            message = message,
            offsetMs = 100,
        )

    @Test
    fun `console section states there were no messages when empty`() {
        val out = DiagnosticsBundle.build(meta, entries = emptyList(), diagnosis = null, redact = false)
        assertTrue(out.contains("(no console messages captured)"))
    }

    @Test
    fun `console messages are rendered with level, host, line and text`() {
        val out = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            consoleEntries = listOf(consoleEntry("form submitted")),
            redact = false,
        )
        assertTrue(out.contains("[ERROR] portal.example.com:42 form submitted"))
    }

    @Test
    fun `redact masks a long token-shaped string in a console message`() {
        val out = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            consoleEntries = listOf(consoleEntry("session=a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5")),
            redact = true,
        )
        assertFalse(out.contains("a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5"))
        assertTrue(out.contains("REDACTED"))
    }

    @Test
    fun `redact masks a JWT-shaped string as a single token, no fragment surviving`() {
        val jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
        val out = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            consoleEntries = listOf(consoleEntry("auth token: $jwt")),
            redact = true,
        )
        assertFalse(out.contains(jwt))
        assertFalse("no fragment of the JWT should survive", out.contains("eyJhbGciOiJIUzI1NiJ9"))
    }

    @Test
    fun `redact masks a dotted token run longer than three segments whole`() {
        // Like a five-part JWE. Segments under LONG_TOKEN's 20 characters, so only
        // the JWT pattern can mask the fourth and fifth.
        val jwe = "k7Qx2mVb9LpZ.Hn4Rt8Wc1YsA.u6Jd3Fe0Gq5T.Zy2Bn7Mk4Xw1.Pc9Lr6Sd2Vh8"
        val out = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            consoleEntries = listOf(consoleEntry("auth token: $jwe")),
            redact = true,
        )
        for (segment in jwe.split('.')) assertFalse("segment '$segment' survived", out.contains(segment))
    }

    @Test
    fun `redact does not mangle ordinary short portal copy`() {
        val out = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            consoleEntries = listOf(consoleEntry("Please accept the terms and conditions to continue")),
            redact = true,
        )
        assertTrue(out.contains("Please accept the terms and conditions to continue"))
        assertFalse(out.contains("REDACTED"))
    }

    @Test
    fun `redact still scrubs known identifiers inside a console message`() {
        val out = DiagnosticsBundle.build(
            meta,
            listOf(entry(portalDomain = "portal.example.com")),
            diagnosis = null,
            consoleEntries = listOf(consoleEntry("Redirecting to portal.example.com/login")),
            redact = true,
        )
        assertFalse(out.contains("portal.example.com/login"))
    }

    @Test
    fun `redact does not leave a fragment of a known identifier eaten by the generic token pass`() {
        // A domain long enough to trip LONG_TOKEN's 20+ char threshold before
        // the "." — if the generic pass ran first it would mask only the
        // label, leaving ".example.com" behind even though the whole domain
        // is a known identifier from the audit entries.
        val out = DiagnosticsBundle.build(
            meta,
            listOf(entry(portalDomain = "verylongsubdomainlabelxyz.example.com")),
            diagnosis = null,
            consoleEntries = listOf(
                consoleEntry(
                    "Redirecting to verylongsubdomainlabelxyz.example.com/login",
                    sourceHost = "js.example.net",
                ),
            ),
            redact = true,
        )
        assertFalse("no fragment of the known domain should survive", out.contains(".example.com"))
        assertFalse(out.contains("verylongsubdomainlabelxyz"))
    }

    @Test
    fun `redact masks a token at exactly the 20 char threshold but not at 19`() {
        val nineteen = "x".repeat(19)
        val twenty = "x".repeat(20)
        val out = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            consoleEntries = listOf(
                consoleEntry("token19=$nineteen", level = "ERROR"),
                consoleEntry("token20=$twenty", level = "WARNING"),
            ),
            redact = true,
        )
        assertTrue("a 19-char token is below the threshold and must survive", out.contains(nineteen))
        assertFalse("a 20-char token must be masked", out.contains(twenty))
    }

    @Test
    fun `redact masks an ip glued to a letter, digit or underscore`() {
        val out = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            consoleEntries = listOf(consoleEntry("SIP_172.20.9.99 ip172.20.9.98 gw172.20.9.97x")),
            redact = true,
        )
        assertFalse("an IP glued to its neighbours must not leak", out.contains("172.20.9."))
    }

    @Test
    fun `redact masks a dotted run longer than an ip whole, so no octet survives`() {
        val out = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            consoleEntries = listOf(consoleEntry("from 172.20.9.99.250 and _172.20.9.99.9")),
            redact = true,
        )
        assertTrue(out, out.contains("from REDACTED and _REDACTED"))
    }

    @Test(timeout = 2_000)
    fun `redaction stays linear on a long run of token characters`() {
        // The capture buffer caps a message at 500 characters; build() must not depend on that.
        val run = "a-".repeat(32_000)
        val out = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            consoleEntries = listOf(consoleEntry(run)),
            redact = true,
        )
        assertFalse(out.contains("a-a-a-a-a-a-a-a-a-a-a-"))
    }

    @Test(timeout = 2_000)
    fun `a long dotted token run is masked whole without overflowing`() {
        val run = "k7Qx2mVb9L.".repeat(6_000) + "k7Qx2mVb9L"
        val out = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            consoleEntries = listOf(consoleEntry(run)),
            redact = true,
        )
        assertFalse(out.contains("k7Qx2mVb9L"))
    }

    @Test
    fun `no redact preserves console message text verbatim`() {
        val out = DiagnosticsBundle.build(
            meta,
            entries = emptyList(),
            diagnosis = null,
            consoleEntries = listOf(consoleEntry("session=a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5")),
            redact = false,
        )
        assertTrue(out.contains("a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5"))
    }

    @Test
    fun `console_messages_unreadable is reported only when nonzero`() {
        val damaged = DiagnosticsBundle.build(
            meta, entries = emptyList(), diagnosis = null,
            consoleEntries = listOf(consoleEntry("hi")), consoleUnreadable = 2, redact = false,
        )
        assertTrue(damaged.contains("console_messages_unreadable: 2"))

        val clean = DiagnosticsBundle.build(
            meta, entries = emptyList(), diagnosis = null,
            consoleEntries = listOf(consoleEntry("hi")), redact = false,
        )
        assertFalse(clean.contains("console_messages_unreadable"))
    }

    /**
     * A capture file whose every line is corrupt yields no entries, and used
     * to render exactly like no capture at all — the count was only printed
     * inside the non-empty branch. ConsoleCaptureReadResult promises a corrupt
     * line is counted, not silently dropped; the bundle has to honour that.
     */
    @Test
    fun `a fully corrupt console capture is reported as unreadable, not as no capture`() {
        val allCorrupt = DiagnosticsBundle.build(
            meta, entries = emptyList(), diagnosis = null,
            consoleEntries = emptyList(), consoleUnreadable = 3, redact = false,
        )
        assertTrue(allCorrupt.contains("console_messages_unreadable: 3"))
        assertTrue(allCorrupt.contains("(no readable console messages)"))
        assertFalse(allCorrupt.contains("(no console messages captured)"))

        val none = DiagnosticsBundle.build(
            meta, entries = emptyList(), diagnosis = null,
            consoleEntries = emptyList(), consoleUnreadable = 0, redact = false,
        )
        assertTrue(none.contains("(no console messages captured)"))
        assertFalse(none.contains("console_messages_unreadable"))
    }

    @Test
    fun `console header tags the incident id when the capture carries one`() {
        val out = DiagnosticsBundle.build(
            meta, entries = emptyList(), diagnosis = null,
            consoleEntries = listOf(consoleEntry("hi")),
            consoleIncidentId = 7L,
            redact = false,
        )
        assertTrue(out.contains("--- WebView console (incident 7) ---"))
    }

    @Test
    fun `console header says incident unknown when the capture predates tagging`() {
        val out = DiagnosticsBundle.build(
            meta, entries = emptyList(), diagnosis = null,
            consoleEntries = listOf(consoleEntry("hi")),
            consoleIncidentId = null,
            redact = false,
        )
        assertTrue(out.contains("--- WebView console (most recent capture; incident unknown) ---"))
    }

    @Test
    fun `mismatch line appears only when both incident ids are known and differ`() {
        val mismatched = DiagnosticsBundle.build(
            meta, entries = emptyList(), diagnosis = null,
            consoleEntries = listOf(consoleEntry("hi")),
            consoleIncidentId = 3L,
            currentIncidentId = 5L,
            redact = false,
        )
        assertTrue(
            mismatched.contains(
                "console_capture_incident_mismatch: captured during incident 3, evidence above is incident 5",
            ),
        )

        val matched = DiagnosticsBundle.build(
            meta, entries = emptyList(), diagnosis = null,
            consoleEntries = listOf(consoleEntry("hi")),
            consoleIncidentId = 5L,
            currentIncidentId = 5L,
            redact = false,
        )
        assertFalse(matched.contains("console_capture_incident_mismatch"))

        val currentUnknown = DiagnosticsBundle.build(
            meta, entries = emptyList(), diagnosis = null,
            consoleEntries = listOf(consoleEntry("hi")),
            consoleIncidentId = 3L,
            currentIncidentId = null,
            redact = false,
        )
        assertFalse(currentUnknown.contains("console_capture_incident_mismatch"))
        assertFalse(currentUnknown.contains("console_capture_incident_unknown"))
    }

    /**
     * An untagged capture (system-handoff activity, debug force-active path,
     * or a pre-tagging file) shared while an incident is current is exactly
     * the pairing the tag exists to prevent, so it must be called out — not
     * left to read as "presumably this incident". With no incident current
     * there is nothing above to pair with, so nothing is said.
     */
    @Test
    fun `untagged capture under a current incident is called out, and silent when nothing is current`() {
        val consoleUnknown = DiagnosticsBundle.build(
            meta, entries = emptyList(), diagnosis = null,
            consoleEntries = listOf(consoleEntry("hi")),
            consoleIncidentId = null,
            currentIncidentId = 5L,
            redact = false,
        )
        assertTrue(
            consoleUnknown.contains(
                "console_capture_incident_unknown: capture is untagged, evidence above is incident 5",
            ),
        )
        assertFalse(consoleUnknown.contains("console_capture_incident_mismatch"))

        val bothUnknown = DiagnosticsBundle.build(
            meta, entries = emptyList(), diagnosis = null,
            consoleEntries = listOf(consoleEntry("hi")),
            consoleIncidentId = null,
            currentIncidentId = null,
            redact = false,
        )
        assertFalse(bothUnknown.contains("console_capture_incident_unknown"))
        assertFalse(bothUnknown.contains("console_capture_incident_mismatch"))

        val emptyCapture = DiagnosticsBundle.build(
            meta, entries = emptyList(), diagnosis = null,
            consoleEntries = emptyList(),
            consoleIncidentId = null,
            currentIncidentId = 5L,
            redact = false,
        )
        assertTrue(emptyCapture.contains("(no console messages captured)"))
        assertFalse(emptyCapture.contains("console_capture_incident_unknown"))
    }
}
