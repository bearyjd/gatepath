package com.ventouxlabs.gatepath.ui

import android.content.Context
import android.net.Network
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.view.ContextThemeWrapper
import android.view.ViewGroup
import android.webkit.ConsoleMessage
import android.webkit.CookieManager
import android.webkit.JsResult
import android.webkit.WebChromeClient
import android.webkit.WebSettings
import android.webkit.WebStorage
import android.webkit.WebView
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.viewinterop.AndroidView
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.ProcessLifecycleOwner
import androidx.lifecycle.compose.LocalLifecycleOwner
import com.ventouxlabs.gatepath.BuildConfig
import com.ventouxlabs.gatepath.diag.CONSOLE_CAPTURE_FILE_NAME
import com.ventouxlabs.gatepath.diag.CertSummary
import com.ventouxlabs.gatepath.diag.ConsoleCaptureBuffer
import com.ventouxlabs.gatepath.diag.ConsoleCaptureEntry
import com.ventouxlabs.gatepath.diag.ConsoleCaptureFile
import com.ventouxlabs.gatepath.diag.SignInTimeline
import com.ventouxlabs.gatepath.network.AndroidProcessBinding
import com.ventouxlabs.gatepath.network.PortalLeaseGate
import java.io.File
import java.net.URI
import java.util.concurrent.atomic.AtomicReference

private const val TAG = "GatepathWebView"

/**
 * Composable that hosts a security-hardened [WebView] bound to the captive-portal [Network].
 *
 * Security guarantees (per docs/SECURITY_MODEL.md):
 * - Traffic bound to [network] via a [ProcessBinding] lease — see that class's
 *   KDoc for the owner/borrower model this WebView participates in. A refused
 *   lease fails closed: no `loadUrl` call runs (every load goes through
 *   [PinLifecycle.loadPortal]), and [onLoadError] is invoked with
 *   [PortalLoadErrorKind.BIND_REFUSED] instead. This matters beyond the
 *   ordinary in-app flow — `CaptivePortalActivity`'s system-handoff entry
 *   point also composes this WebView, from `ConfinementState.Unknown`'s
 *   `BOUND_VALIDATED` carve-out, where a validated probe does not by itself
 *   guarantee the process-wide bind succeeded.
 * - The lease is held through a [PortalLeaseGate], and the pin sequencing
 *   lives in [PinLifecycle] (pure Kotlin, unit-tested): every load and every
 *   acquire needs a started screen and the current, published gate, and a
 *   load needs its pin held right now, not merely granted once (the
 *   whole-app-background watchdog suspends the binding without telling its
 *   holder, issue #189). The same check gates every request the page makes:
 *   `shouldInterceptRequest` answers an empty 503 to everything but a blank
 *   page while the pin is not held ([PinnedRequestPolicy]; check-then-connect,
 *   and WebSockets and redirect hops are not individually covered), and
 *   service-worker fetches get the same answer ([PinServiceWorkerClient]).
 *   When this screen stops, the blank is requested before the background
 *   watchdog can suspend the binding (requested, not guaranteed committed), and
 *   the portal URL is reloaded when the screen comes back with the pin held
 *   (form state is lost). On ON_START/ON_RESUME the lease is re-checked
 *   ([PinRecovery]): a borrow of another network, or a binding not yet
 *   resumed, keeps the page blank and retries (capped); a refusal blanks the page and then [onLoadError] gets
 *   [PortalLoadErrorKind.BIND_REFUSED]. Disposal and a network replacement
 *   blank the page before the lease is released, and a replacement's gate is
 *   not consulted until the latest blank commits ([GateSlot]), or fails
 *   closed after a deadline.
 * - JavaScript enabled (required for most portal pages); all other risky settings disabled.
 * - Cookies and DOM storage ENABLED for the session (portals require them for
 *   sign-in), but session-scoped: wiped on dispose along with cache and history.
 * - No persistent cache (LOAD_NO_CACHE); file/content access disabled.
 * - Off-domain navigations allowed (captive vendors POST sign-in forms
 *   cross-host) but observed and counted via [onBlockedNavigation].
 * - Tracker/analytics sub-requests observed and counted via [BlockedDomains] /
 *   [onBlockedResource].
 * - TLS certificate errors are proceeded past **on the portal host only**
 *   (see [SslErrorPolicy] and `onReceivedSslError` below), since gateways'
 *   local login pages routinely fail chain/hostname validation. Off-domain
 *   hosts keep normal certificate enforcement.
 */
@Composable
fun GatepathWebView(
    url: String,
    network: Network,
    processBinding: AndroidProcessBinding,
    onBlockedNavigation: () -> Unit,
    onBlockedResource: () -> Unit,
    onTlsCertErrorBypassed: () -> Unit,
    onCertSummary: (CertSummary) -> Unit,
    onLoadStarted: () -> Unit,
    onLoadError: (PortalLoadError) -> Unit,
    reloadToken: Int,
    // The incident this session's console capture should be tagged with, or
    // null when there is none (no classified incident opened this session —
    // e.g. the debug force-active-session path). See ConsoleCaptureEntry.incidentId.
    incidentId: Long? = null,
    // The sign-in log (system handoff only); null elsewhere. URLs are reduced
    // with LogRedaction.origin here, and every line is redacted again inside
    // SignInTimeline.record.
    timeline: SignInTimeline? = null,
    // Whether the portal session is still active; loads stop once it is not,
    // before the screen is removed. Default true: no session to end.
    sessionActive: () -> Boolean = { true },
    modifier: Modifier = Modifier,
) {
    val context = LocalContext.current
    val currentSessionActive by rememberUpdatedState(sessionActive)
    val portalHost = remember(url) { runCatching { URI(url).host }.getOrNull() ?: "" }

    // The WebView itself survives URL changes on the same Network, but its
    // client makes TLS and origin decisions from portalHost. Recreate that
    // client when the URL host changes; retaining the first client would let a
    // later portal inherit the earlier portal's TLS allow-list.
    val blockedNavigation by rememberUpdatedState(onBlockedNavigation)
    val blockedResource by rememberUpdatedState(onBlockedResource)
    val tlsCertErrorBypassed by rememberUpdatedState(onTlsCertErrorBypassed)
    val certSummary by rememberUpdatedState(onCertSummary)
    val loadStarted by rememberUpdatedState(onLoadStarted)
    val loadError by rememberUpdatedState(onLoadError)
    val currentTimeline by rememberUpdatedState(timeline)
    val currentUrl by rememberUpdatedState(url)
    // Read live by the pin events below, so a fail-closed report after a URL
    // change names the current portal host, not the one first composed.
    val currentPortalHost by rememberUpdatedState(portalHost)
    val lifecycleOwner = LocalLifecycleOwner.current

    val consoleCapture = remember { ConsoleCaptureBuffer() }
    var sessionStartElapsedMs by remember { mutableStateOf(SystemClock.elapsedRealtime()) }
    // `incidentId` is captured by value inside the keyless `remember` below,
    // DELIBERATELY — do not wrap it in rememberUpdatedState the way
    // sessionStartElapsedMs reads live. One WebView lifetime therefore tags
    // every entry in its buffer with one id, and ConsoleCaptureReadResult
    // relies on that: it takes the first non-null id as the whole file's. A
    // live read would let two incidents' entries share one buffer (the
    // network-change dispose flushes without clearing) and the older id would
    // silently label both. The value is also correct as captured: the
    // ViewModel sets the id before the portal opens and this composable
    // leaves composition on every session end, so no live composition ever
    // sees it change. Making it live means also clearing the buffer on the
    // network-change path and rendering mixed ids explicitly.

    val webView = remember {
        // Debug-only: lets `chrome://inspect` attach to this WebView so the
        // live DOM/CSS of a captive portal page can be inspected instead of
        // guessed at from logcat. No-op / not compiled into release builds.
        if (BuildConfig.DEBUG) {
            WebView.setWebContentsDebuggingEnabled(true)
        }
        // Keep the light prefers-color-scheme for portal pages in either app theme.
        WebView(ContextThemeWrapper(context, android.R.style.Theme_Material_Light_NoActionBar)).apply {
            // Without this Compose gives the view WRAP_CONTENT, and WebView then
            // tells the page that 100vh is 0: a portal laid out by screen height
            // collapses.
            layoutParams = ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            )
            settings.apply {
                javaScriptEnabled = true
                allowFileAccess = false
                allowContentAccess = false
                // domStorageEnabled is REQUIRED by many captive portals
                // (Cisco Meraki, Aruba, Sky Admin) — they stash session
                // nonces in sessionStorage/localStorage during the
                // sign-in flow. Cleared on dispose below.
                domStorageEnabled = true
                // databaseEnabled / saveFormData: deprecated no-ops (WebSQL removed
                // from Chromium in API 33; saveFormData superseded by autofill in
                // API 26). Kept set to false to preserve the explicit-defaults intent.
                @Suppress("DEPRECATION")
                databaseEnabled = false
                @Suppress("DEPRECATION")
                saveFormData = false
                cacheMode = WebSettings.LOAD_NO_CACHE
                // Many captive portals (Meraki splash flows in particular)
                // call window.open(...) from the Continue handler. With
                // javaScriptCanOpenWindowsAutomatically=true and
                // setSupportMultipleWindows=false (the WebView default),
                // window.open replaces the current page — which is what
                // the captive flow expects.
                //
                // Setting setSupportMultipleWindows=true would route every
                // window.open through WebChromeClient.onCreateWindow; if
                // that's not overridden the default returns false and the
                // new window is silently blocked. Don't set it without
                // adding the handler.
                javaScriptCanOpenWindowsAutomatically = true
                setSupportMultipleWindows(false)
                // Captive splash pages frequently mix HTTP and HTTPS
                // resources (the splash is HTTPS, included scripts are
                // sometimes HTTP). Default NEVER_ALLOW silently drops
                // those scripts → page renders but JS handlers don't
                // bind. COMPATIBILITY_MODE matches stock browser.
                mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
            }
            // Cookies are REQUIRED for almost every captive portal —
            // sign-in pages set a session cookie on the redirect, then
            // expect it back on form submit. Disabling cookies caused
            // sign-in attempts to fail with the portal's own
            // "bad request — error parsing required information" 4xx
            // (server side couldn't find the session). We clear all
            // cookies on dispose so nothing persists past the session.
            val cookieManager = CookieManager.getInstance()
            cookieManager.setAcceptCookie(true)
            cookieManager.setAcceptThirdPartyCookies(this, true)
            // Diagnostic-only WebChromeClient: forward console.log / console.error
            // from the captive portal page into logcat. Captive portal sign-in
            // pages frequently break in unexpected ways (CSP, missing JS frameworks,
            // sandbox issues) — without this we're flying blind.
            //
            // In release builds we drop the message body and source URL since
            // portal-page JS sometimes echoes tokens or session data; we keep
            // only the level + line number, which is enough to know "the page
            // logged an error at line 42" without revealing what it said.
            webChromeClient = object : WebChromeClient() {
                // "Leave this page?" is always answered yes, with no dialog.
                // Blanking is a navigation like any other, so a page could
                // otherwise veto it and stay alive after the Wi-Fi pin is
                // released, on whatever route the phone uses next.
                override fun onJsBeforeUnload(view: WebView, url: String, message: String, result: JsResult): Boolean {
                    result.confirm()
                    return true
                }

                override fun onConsoleMessage(msg: ConsoleMessage): Boolean {
                    val level = when (msg.messageLevel()) {
                        ConsoleMessage.MessageLevel.ERROR -> Log.ERROR
                        ConsoleMessage.MessageLevel.WARNING -> Log.WARN
                        else -> Log.DEBUG
                    }
                    val detail = if (BuildConfig.DEBUG) {
                        "${msg.sourceId()}:${msg.lineNumber()} ${msg.message()}"
                    } else {
                        "(line ${msg.lineNumber()})"
                    }
                    Log.println(level, TAG, "console: [${msg.messageLevel()}] $detail")

                    // Unconditional, unlike the logcat line above: this goes to
                    // an app-private file (files/, not world-readable), never
                    // to logcat, which any app holding READ_LOGS could read.
                    // Redaction happens at bundle-build time (DiagnosticsBundle),
                    // not by dropping the message here.
                    consoleCapture.record(
                        ConsoleCaptureEntry(
                            level = msg.messageLevel().name,
                            sourceHost = runCatching { Uri.parse(msg.sourceId()).host }
                                .getOrNull() ?: "(unknown)",
                            lineNumber = msg.lineNumber(),
                            message = msg.message(),
                            offsetMs = SystemClock.elapsedRealtime() - sessionStartElapsedMs,
                            incidentId = incidentId,
                        ),
                    )
                    return true
                }
            }
        }
    }

    // The pin sequencing (issue #189): every load, every acquire and the
    // blank/replacement/deadline ordering live in PinLifecycle, which is
    // unit-tested. This only adapts the WebView, the main Handler and the
    // reporting to it.
    val handler = remember(webView) { Handler(Looper.getMainLooper()) }
    // Started here, before anything can load: see WipeBeforeLoad.
    val wipeBeforeLoad = remember(webView) {
        WipeBeforeLoad { webView.loadUrl(it) }.also { clearPortalSessionState(webView, handler, it) }
    }
    // First effect, so disposed last: after the page is blanked and its lease
    // closed below. PageCloser has the rest of the order, on its own Handler
    // because the one above is emptied when the screen goes.
    val latestBlank = remember(webView) { AtomicReference<String?>(null) }
    DisposableEffect(webView) {
        openSignInPages++
        onDispose {
            openSignInPages--
            (webView.parent as? ViewGroup)?.removeView(webView)
            val closing = Handler(Looper.getMainLooper())
            val closer = PageCloser(
                latestBlank = latestBlank.get(),
                schedule = { delayMs, action -> closing.postDelayed(Runnable(action), delayMs) },
                destroy = webView::destroy,
                wipe = { clearPortalStores() },
                anotherOpen = { openSignInPages > 0 },
            )
            webView.webViewClient = closingWebViewClient(closer::pageFinished)
            closer.start()
        }
    }
    val pin = remember(webView, handler) {
        fun bindRefused(detail: String) = loadError(
            PortalLoadError(kind = PortalLoadErrorKind.BIND_REFUSED, host = currentPortalHost, technicalDetail = detail),
        )
        PinLifecycle(
            page = object : PinPage {
                // Timers are process-global and may still be paused from the
                // last time the whole app left the foreground; a load only
                // runs with the pin held, so the page may run.
                override fun load(url: String) {
                    webView.resumeTimers()
                    wipeBeforeLoad.load(url)
                }

                override fun loadBlank(blankUrl: String) {
                    latestBlank.set(blankUrl)
                    wipeBeforeLoad.cancel()
                    webView.stopLoading()
                    webView.loadUrl(blankUrl)
                }

                override fun stopLoading() {
                    wipeBeforeLoad.cancel()
                    webView.stopLoading()
                }

                override fun pauseTimers() = webView.pauseTimers()
                override fun resumeTimers() = webView.resumeTimers()
            },
            scheduler = { delayMs, action ->
                val runnable = Runnable(action)
                handler.postDelayed(runnable, delayMs)
                val cancel: () -> Unit = { handler.removeCallbacks(runnable) }
                cancel
            },
            sessionActive = { currentSessionActive() },
            events = object : PinEvents {
                override fun openRefused() {
                    Log.w(TAG, "Wi-Fi pin refused at open; not loading: WebView traffic must not follow an unconfirmed route")
                    currentTimeline?.record("WebView: Wi-Fi pin refused, page not loaded (fails closed)")
                    bindRefused("acquire refused")
                }

                override fun failedClosed(detail: String) {
                    Log.w(TAG, "Wi-Fi pin lost and not restored ($detail); page blanked (fails closed)")
                    currentTimeline?.record(
                        "WebView: Wi-Fi pin lost and could not be restored (a VPN refusing it, " +
                            "or the Wi-Fi gone); page blanked (fails closed)",
                    )
                    bindRefused(detail)
                }

                override fun restored(trigger: String) {
                    Log.i(TAG, "Wi-Fi pin restored ($trigger)")
                    currentTimeline?.record("WebView: Wi-Fi pin restored after Gatepath returned to the foreground")
                }

                override fun loadSkipped(reason: String) {
                    Log.d(TAG, "Load skipped: $reason")
                }
            },
            url = { currentUrl },
        )
    }

    // Process-wide service-worker client (installed once) plus this screen's
    // registration: service-worker fetches never reach the client below.
    DisposableEffect(pin) {
        PinServiceWorkerClient.install()
        val pinHeld = { pin.slot.get()?.isHeld == true }
        PinServiceWorkerClient.pin.register(pinHeld)
        onDispose {
            PinServiceWorkerClient.pin.unregister(pinHeld)
            // Queued rechecks and lease-drop callbacks must not outlive the
            // screen. Compose disposes effects in reverse order, so this runs
            // after the network effect's detach.
            handler.removeCallbacksAndMessages(null)
        }
    }

    val webViewClient = remember(portalHost, pin) {
        buildWebViewClient(
            portalHost,
            pin,
            { blockedNavigation() },
            { blockedResource() },
            { tlsCertErrorBypassed() },
            { summary -> certSummary(summary) },
            { loadStarted() },
            { error -> loadError(error) },
            timeline = { currentTimeline },
        )
    }

    // Assign after every composition so a same-network URL change installs
    // its host-bound client before the effects below drive loadUrl.
    SideEffect { webView.webViewClient = webViewClient }

    DisposableEffect(network) {
        // A refused open means ProcessBinding's own bind was refused (e.g.
        // EPERM under a secure VPN). This IS reachable in production: a
        // WebView is not only composed from ConfinementState.Confined — the
        // system-handoff entry point (CaptivePortalActivity.render()) also
        // composes PortalScreen from ConfinementState.Unknown, via the
        // BOUND_VALIDATED "try signing in anyway" carve-out (see
        // ConfinementStateText.handoffUnknown), where a validated probe does
        // not guarantee the process-wide bind itself succeeded. Loading the
        // page anyway would route it over whichever route is currently bound
        // — likely a VPN's default route — which is the exact leak this app
        // exists to prevent, so PinLifecycle fails closed instead: no loadUrl
        // runs, and the caller is told via onLoadError(BIND_REFUSED).
        //
        // Each network gets its own PortalLeaseGate: a replacement never
        // inherits the previous gate's lease. It is opened only on a started
        // screen (here if started, else at ON_START), and when an earlier
        // document exists it stays unpublished until the latest blank commits.
        pin.attachNetwork(PortalLeaseGate(processBinding, network, pin::leaseDropped))

        onDispose {
            // PinLifecycle unpublishes, blanks, then closes the lease (even if
            // blanking throws); the session state is cleared regardless.
            try {
                pin.detachNetwork()
            } finally {
                clearPortalSessionState(webView, handler, wipeBeforeLoad)
                flushConsoleCapture(context, consoleCapture)
            }
        }
    }

    // The background watchdog (GatepathApplication) suspends the binding
    // (keeping every lease) when the whole app leaves the foreground (ProcessLifecycleOwner's ON_STOP,
    // dispatched in the same main-thread message as its ON_PAUSE, about
    // 700 ms after the last activity pauses, or with no delay at all when the
    // last activity has already stopped by then), and binds the process to
    // null: from then on a live page's traffic would follow the default
    // route, a covering VPN or cellular (issue #189). So this screen's own
    // ON_STOP requests the blank (the last point before the suspend; loadUrl
    // is asynchronous, so the blank may not have committed when the suspend
    // runs, and the request interceptor is what refuses the rest); the whole
    // app pausing stops the current load and pauses the page's timers; and
    // ON_START/ON_RESUME re-check the pin (PinLifecycle, PinRecovery), before
    // or after the watchdog's resume re-applies it on foreground. Never
    // on the suspend itself, and never from a stopped screen, so a WebView in
    // an activity below cannot re-bind itself on top.
    DisposableEffect(lifecycleOwner, pin) {
        val screenObserver = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_START -> pin.onStart()
                Lifecycle.Event.ON_RESUME -> pin.onResume()
                Lifecycle.Event.ON_STOP -> pin.onStop()
                else -> Unit
            }
        }
        val appObserver = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_PAUSE) pin.onAppPaused()
        }
        // addObserver replays ON_START/ON_RESUME synchronously when the screen
        // is already started; that is what opens the first network's gate.
        lifecycleOwner.lifecycle.addObserver(screenObserver)
        ProcessLifecycleOwner.get().lifecycle.addObserver(appObserver)
        onDispose {
            lifecycleOwner.lifecycle.removeObserver(screenObserver)
            ProcessLifecycleOwner.get().lifecycle.removeObserver(appObserver)
            pin.onScreenDetached()
        }
    }

    LaunchedEffect(url) {
        // DisposableEffect(network) only re-runs when the Network changes, so
        // it loads `url` once and then never again for as long as the same
        // network stays bound. A caller can still hand us a *new* url on that
        // same network (e.g. MainActivity's debug portal intent firing twice
        // in a row) — without this, the WebView would silently keep showing
        // whatever page it already had, since nothing else re-drives loadUrl.
        //
        // Navigating to a genuinely different URL is a new portal session as
        // far as the user's concerned, so clear the previous page's cookies /
        // DOM storage first — same as the network-change path — rather than
        // letting the old portal's session state bleed into the new one.
        if (url != pin.lastLoadedUrl) {
            clearPortalSessionState(webView, handler, wipeBeforeLoad)
            // Flush the outgoing page's messages before clearing the buffer for
            // the new one, and reset offsetMs's baseline — otherwise the next
            // flush would mix two pages' messages, and the new page's offsets
            // would carry the old session's elapsed time.
            flushConsoleCapture(context, consoleCapture)
            consoleCapture.clear()
            sessionStartElapsedMs = SystemClock.elapsedRealtime()
            // Without a held pin on a started screen nothing loads: a refused
            // pin already reported BIND_REFUSED, and a stopped screen loads
            // the current URL at its ON_START re-check.
            if (!pin.loadPortal()) {
                Log.w(TAG, "skipping loadUrl for url change (${url.urlForLog()}): no held pin on a started screen, or the session ended")
            }
        }
    }

    LaunchedEffect(reloadToken) {
        // Skip the initial composition — DisposableEffect(network) already
        // issued the first load. Re-drive the original portal URL rather than
        // calling reload(), which would re-fetch whatever (often blank)
        // document the failed load left behind. A BIND_REFUSED error is not
        // retryable (see PortalLoadErrorText.isRetryable), so the guard in
        // loadPortal is a defensive backstop here.
        if (reloadToken > 0 && !pin.loadPortal()) {
            Log.w(TAG, "skipping reload (${url.urlForLog()}): no held pin on a started screen, or the session ended")
        }
    }

    AndroidView(factory = { webView }, modifier = modifier)
}

/**
 * Writes the current buffer contents to `files/webview-console.jsonl`,
 * overwriting any prior session. Shared by the same two call sites as
 * [clearPortalSessionState], for the same reason: either one means this
 * portal session is over.
 *
 * Skips the write when the buffer is empty — an unconditional overwrite would
 * let a silent page clobber a previous session's captured messages, so the
 * file always holds the most recent *non-empty* capture rather than the
 * literal last session. See DiagnosticsBundle's "most recent capture" header.
 *
 * The write is wrapped in [runCatching] because both call sites run in
 * Compose `onDispose`/`LaunchedEffect` on the main thread, tearing down a live
 * portal session — an IOException here (e.g. full disk) must not crash the
 * app. A failed capture is the "lost silently" case SECURITY_MODEL.md already
 * documents as an accepted limitation.
 */
private fun flushConsoleCapture(context: Context, buffer: ConsoleCaptureBuffer) {
    val entries = buffer.snapshot()
    if (entries.isEmpty()) return
    runCatching {
        ConsoleCaptureFile.write(File(context.filesDir, CONSOLE_CAPTURE_FILE_NAME), entries)
    }
}

/**
 * Clears the session-scoped state a portal sign-in accumulates: cookies (set
 * by the captive page), DOM storage (sessionStorage / localStorage), cache,
 * history, and saved form data. Shared by the network-dispose path and the
 * same-network URL-change path — either one means "this portal session is
 * over," so neither should let the previous page's state bleed forward. Also
 * run before the first load, for a process killed before it could dispose.
 *
 * Loads wait in [gate] until the cookies are gone, for [WIPE_DEADLINE_MS] at
 * most: a callback that never comes must not leave the user on a blank page.
 * DOM storage has no such callback and is not waited for.
 */
private fun clearPortalSessionState(webView: WebView, handler: Handler, gate: WipeBeforeLoad) {
    webView.clearCache(true)
    webView.clearHistory()
    webView.clearFormData()
    val wiped = gate.wipeStarted()
    handler.postDelayed(wiped, WIPE_DEADLINE_MS)
    clearPortalStores(wiped)
}

/** The stores every WebView in the process shares. [onCookiesGone] runs on the main thread. */
private fun clearPortalStores(onCookiesGone: () -> Unit = {}) {
    // First: it reports nothing, so give it the head start.
    WebStorage.getInstance().deleteAllData()
    val cookies = CookieManager.getInstance()
    cookies.removeAllCookies { onCookiesGone() }
    cookies.flush()
}

/** Sign-in screens in this process that still show a WebView. Main thread only. */
private var openSignInPages = 0

private const val WIPE_DEADLINE_MS = 2_000L
