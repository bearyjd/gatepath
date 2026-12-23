package com.ventouxlabs.gatepath.ui

import android.graphics.Bitmap
import android.net.Uri
import android.net.http.SslError
import android.util.Log
import android.webkit.SslErrorHandler
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import com.ventouxlabs.gatepath.BuildConfig
import com.ventouxlabs.gatepath.diag.CertSummary
import com.ventouxlabs.gatepath.diag.LogRedaction
import com.ventouxlabs.gatepath.diag.SignInTimeline
import com.ventouxlabs.gatepath.network.BlockedDomains
import java.io.ByteArrayInputStream

// Same tag as the composable: one logcat filter covers the whole sign-in WebView.
private const val TAG = "GatepathWebView"

/**
 * Captive portal URLs commonly carry MAC addresses, gateway/WAN IPs, and
 * session IDs in query params (Sky Admin, Cisco Meraki, Aruba, etc.). In
 * release builds we log only the host so those identifiers don't end up in
 * logcat where any app with READ_LOGS on a rooted/dev device could read them.
 * Debug builds get the full URL since visibility is the whole point.
 */
internal fun Uri.forLog(): String =
    if (BuildConfig.DEBUG) toString() else (host ?: "(no host)")

internal fun String.urlForLog(): String =
    if (BuildConfig.DEBUG) this else runCatching { Uri.parse(this).host ?: "(no host)" }
        .getOrDefault("(unparseable)")

/**
 * Everything about the certificate that is safe to export: the error class,
 * validity window, whether it is self-signed, and a SHA-256 fingerprint. The
 * subject and issuer are gateway-authored text and stay on the device.
 */
private fun summarise(error: SslError): CertSummary {
    val cert = error.certificate
        ?: return CertSummary.of(error.primaryError, null, null, false, null)
    val x509 = runCatching { cert.x509Certificate }.getOrNull()
    val subject = runCatching { cert.issuedTo?.dName }.getOrNull()
    val issuer = runCatching { cert.issuedBy?.dName }.getOrNull()
    return CertSummary.of(
        primaryError = error.primaryError,
        notBefore = cert.validNotBeforeDate?.time,
        notAfter = cert.validNotAfterDate?.time,
        // Two absent names are not evidence of self-signing — only a real
        // subject that equals the issuer is. Comparing nulls would report
        // `selfSigned` for a certificate we learned nothing about.
        subjectEqualsIssuer = subject != null && subject == issuer,
        derEncoded = runCatching { x509?.encoded }.getOrNull(),
    )
}

/**
 * What a request refused by [PinnedRequestPolicy] gets instead of the network:
 * an empty 503. A fresh stream per call; a response body is consumed once.
 */
internal fun pinNotHeldResponse(): WebResourceResponse = WebResourceResponse(
    "text/plain",
    "utf-8",
    503,
    "Wi-Fi pin not held",
    emptyMap(),
    ByteArrayInputStream(ByteArray(0)),
)

/**
 * Replaces the sign-in client once the screen is gone: refuses every request
 * the closing page still makes, and reports when the blank page has committed.
 */
internal fun closingWebViewClient(onBlank: () -> Unit): WebViewClient = object : WebViewClient() {
    override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? =
        if (BlankUrl.isBlank(request.url.toString())) null else pinNotHeldResponse()

    override fun onPageFinished(view: WebView, url: String) {
        if (BlankUrl.isBlank(url)) onBlank()
    }
}

/**
 * The sign-in WebView's client. Every pin decision goes through [pin]
 * ([PinLifecycle]); this only translates WebView callbacks.
 */
internal fun buildWebViewClient(
    portalHost: String,
    pin: PinLifecycle,
    onBlockedNavigation: () -> Unit,
    onBlockedResource: () -> Unit,
    onTlsCertErrorBypassed: () -> Unit,
    onCertSummary: (CertSummary) -> Unit,
    onLoadStarted: () -> Unit,
    onLoadError: (PortalLoadError) -> Unit,
    timeline: () -> SignInTimeline?,
): WebViewClient = object : WebViewClient() {

    private val mainFrame = MainFrameTracker()

    override fun onPageStarted(view: WebView, url: String, favicon: Bitmap?) {
        Log.d(TAG, "Page started: ${url.urlForLog()}")
        timeline()?.record("Page started: ${LogRedaction.origin(url)}")
        mainFrame.started(url)
        // A non-blank page on a stopped screen, or without a held pin, is
        // stopped and blanked here (PinLifecycle.onPageStarted) and must not
        // clear the BIND_REFUSED panel. Otherwise a new main-frame load is
        // underway: clear any error overlay so a successful retry (or a
        // gateway redirect that finally works) shows the page instead of a
        // stale failure.
        if (pin.onPageStarted(url)) onLoadStarted()
    }

    override fun onPageFinished(view: WebView, url: String) {
        Log.d(TAG, "Page finished: ${url.urlForLog()}")
        // A blank is only ever our own blanking, which the sign-in log
        // already records; it is not a page the portal served. The latest
        // blank's commit is what a replacement gate waits for (GateSlot).
        if (BlankUrl.isBlank(url)) pin.onPageFinished(url) else timeline()?.record("Page finished: ${LogRedaction.origin(url)}")
    }

    override fun onReceivedError(
        view: WebView,
        request: WebResourceRequest,
        error: WebResourceError,
    ) {
        // Without this log, captive-portal load failures (DNS, EPERM via the
        // sandboxed WebView process, TLS cert error, redirect loop, etc.)
        // silently produce a blank page.
        Log.w(
            TAG,
            "onReceivedError ${request.url.forLog()}: code=${error.errorCode} desc=${error.description} " +
                "isMainFrame=${request.isForMainFrame}",
        )
        // Subresource failures are routine on captive splash pages (blocked
        // trackers, absent CDNs) and the page still renders — only a
        // main-frame failure means the user is looking at a blank screen.
        if (!request.isForMainFrame) return
        timeline()?.record("Page failed to load: ${LogRedaction.origin(request.url.toString())} (code=${error.errorCode} ${error.description})")
        onLoadError(
            PortalLoadError(
                kind = PortalLoadErrorKind.fromWebViewErrorCode(error.errorCode),
                host = runCatching { request.url.host ?: "" }.getOrDefault(""),
                technicalDetail = "code=${error.errorCode} desc=${error.description}",
            ),
        )
    }

    override fun onReceivedHttpError(
        view: WebView,
        request: WebResourceRequest,
        errorResponse: WebResourceResponse,
    ) {
        Log.w(
            TAG,
            "onReceivedHttpError ${request.url.forLog()}: status=${errorResponse.statusCode} " +
                "reason=${errorResponse.reasonPhrase} isMainFrame=${request.isForMainFrame}",
        )
    }

    // Captive-portal gateways routinely terminate their local login page with
    // a self-signed cert, an expired cert, or a cert whose CN is the gateway's
    // RFC1918 IP rather than a real hostname — none of which chain to a
    // trusted root. The unoverridden WebViewClient default is
    // handler.cancel(), which aborts the load with NO onReceivedError
    // callback and no visible message: the WebView is just left blank. That
    // silent-white-screen failure mode is what this override exists to close.
    //
    // The bypass is scoped to the portal host (and its subdomains) — see
    // [SslErrorPolicy] for why proceeding unconditionally would be unsafe
    // here: off-domain navigation is deliberately unblocked below, so a
    // hostile gateway could otherwise steer the page to any host and MITM it
    // with an untrusted cert.
    override fun onReceivedSslError(
        view: WebView,
        handler: SslErrorHandler,
        error: SslError,
    ) {
        val errorHost = runCatching { Uri.parse(error.url).host ?: "" }.getOrDefault("")
        val proceed = SslErrorPolicy.shouldProceed(errorHost, portalHost)
        Log.w(
            TAG,
            "onReceivedSslError ${error.url.urlForLog()}: primaryError=${error.primaryError} " +
                "— ${if (proceed) "proceeding (portal host, cert errors expected)" else "cancelling (off-domain host=$errorHost, portal host=$portalHost)"}",
        )
        // Recorded whether or not we proceed: a refused certificate is the
        // more interesting one to have in the evidence bundle.
        onCertSummary(summarise(error))
        if (proceed) {
            onTlsCertErrorBypassed()
            handler.proceed()
        } else {
            handler.cancel()
            timeline()?.record("Certificate refused for $errorHost (primaryError=${error.primaryError})")
            // cancel() fires no onReceivedError, so without this the refusal
            // is exactly the silent white screen this whole flow exists to
            // stop — just with a different cause. Only for the page itself:
            // over an embedded image or script the panel would cover a page
            // that works.
            if (mainFrame.isMainFrame(error.url)) {
                onLoadError(
                    PortalLoadError(
                        kind = PortalLoadErrorKind.CERT_REJECTED,
                        host = errorHost,
                        technicalDetail = "primaryError=${error.primaryError}",
                    ),
                )
            }
        }
    }

    override fun shouldOverrideUrlLoading(
        view: WebView,
        request: WebResourceRequest,
    ): Boolean {
        if (request.isForMainFrame) mainFrame.requested(request.url.toString())
        val requestHost = runCatching { request.url.host ?: "" }.getOrDefault("")
        val isSameOrigin = WebViewHostMatching.isSameOriginHost(requestHost, portalHost)
        // Cisco Meraki, UniFi, Cisco ISE, and several other captive
        // vendors POST the "Continue" / sign-in form to a backend on a
        // DIFFERENT host than the splash page (eg splash on the AP IP,
        // grant POST to n143.network-auth.com). Hard-blocking off-domain
        // navigation cancelled those form submits → user saw "nothing
        // happens" on Continue. Stock Android captive handler allows
        // these navigations; we now match that.
        //
        // We still count off-domain navigations so the audit log records
        // them, but we let the WebView follow them. Tracker subresources
        // are handled the same way by shouldInterceptRequest below:
        // observed and counted, not blocked. Nothing here cancels a
        // request — see SECURITY_MODEL.md "Caveat — tracker-resource
        // requests are logged, not blocked, on both platforms".
        if (!isSameOrigin) {
            Log.d(
                TAG,
                "Off-domain main-frame navigation to ${request.url.forLog()} (portal host=$portalHost) — allowing for captive flow",
            )
            onBlockedNavigation()
            timeline()?.record("Followed off-domain navigation to ${LogRedaction.origin(request.url.toString())}")
        }
        return false // always let the WebView load it
    }

    override fun shouldInterceptRequest(
        view: WebView,
        request: WebResourceRequest,
    ): WebResourceResponse? {
        // Fail closed first, before any allow path below: with the Wi-Fi pin
        // not held, a request would leave over whatever route the process is
        // on (issue #189). Runs on a WebView background thread; requestAllowed
        // reads a volatile/atomic, never Compose state. requestRefused only
        // queues a re-check on the main thread; a refused main-frame load is
        // remembered so that re-check blanks its synthetic 503.
        val requestUrl = runCatching { request.url.toString() }.getOrNull()
        if (request.isForMainFrame) mainFrame.requested(requestUrl)
        if (!pin.requestAllowed(requestUrl)) {
            Log.d(TAG, "Refusing ${request.url.forLog()}: Wi-Fi pin not held (fails closed)")
            pin.requestRefused(mainFrame = request.isForMainFrame)
            return pinNotHeldResponse()
        }

        val host = runCatching {
            request.url.host?.lowercase() ?: return null
        }.getOrNull() ?: return null

        // Meraki, Aruba, Sky and many other captive splash pages embed
        // Google Analytics / Tag Manager. Returning an empty 200 for
        // those scripts caused the page's inline init script to throw
        // on the first `gtag(...)` call (ReferenceError), which killed
        // ALL subsequent JS in that <script> block — including the
        // Continue button's click-handler binding. Result: tap did
        // nothing. Stock Android captive handler doesn't intercept
        // these requests at all and works.
        //
        // We log + count the request so the audit log records what
        // would have been blocked, but we let the WebView load it. The
        // captive session is short-lived and we clear cookies +
        // WebStorage on dispose, so persistent tracking is bounded to
        // the sign-in flow.
        if (BlockedDomains.isBlocked(host)) {
            Log.d(TAG, "Tracker subresource ${request.url.forLog()} — allowing for captive flow")
            onBlockedResource()
        }
        return null
    }
}
