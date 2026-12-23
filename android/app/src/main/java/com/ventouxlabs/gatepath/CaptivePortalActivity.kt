package com.ventouxlabs.gatepath

import android.content.Intent
import android.net.CaptivePortal
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.provider.Settings
import android.util.Log
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.viewModels
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.ventouxlabs.gatepath.diag.LogRedaction
import com.ventouxlabs.gatepath.diag.SignInTimeline
import com.ventouxlabs.gatepath.diag.SignInTimelineStore
import com.ventouxlabs.gatepath.network.AndroidProcessBinding
import com.ventouxlabs.gatepath.network.CONNECTIVITY_CHECK_URL
import com.ventouxlabs.gatepath.network.CaptivePortalMonitor
import com.ventouxlabs.gatepath.network.CaptivePortalReply
import com.ventouxlabs.gatepath.network.ClassificationInputs
import com.ventouxlabs.gatepath.network.ConfinementState
import com.ventouxlabs.gatepath.network.Lease
import com.ventouxlabs.gatepath.network.PortalProbe
import com.ventouxlabs.gatepath.network.ProbeResult
import com.ventouxlabs.gatepath.network.SignInWatcher
import com.ventouxlabs.gatepath.network.VpnDetector
import com.ventouxlabs.gatepath.network.VpnKind
import com.ventouxlabs.gatepath.network.androidPortalVerdict
import com.ventouxlabs.gatepath.network.classify
import com.ventouxlabs.gatepath.network.handoffNetwork
import com.ventouxlabs.gatepath.share.DiagnosticsSharer
import com.ventouxlabs.gatepath.ui.ConfinementAction
import com.ventouxlabs.gatepath.ui.ConfinementCard
import com.ventouxlabs.gatepath.ui.ConfinementStateText
import com.ventouxlabs.gatepath.ui.PortalScreen
import com.ventouxlabs.gatepath.ui.VpnAppLauncher
import com.ventouxlabs.gatepath.ui.theme.GatepathTheme
import dagger.hilt.android.AndroidEntryPoint
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.net.URI
import javax.inject.Inject

/**
 * System captive-portal handler.
 *
 * Launched by Android when the user taps the "Sign in to Wi-Fi network"
 * notification AND picks Gatepath in the chooser. The intent carries:
 *
 *   - [ConnectivityManager.EXTRA_CAPTIVE_PORTAL] — a [CaptivePortal] token
 *     used to report sign-in completion or dismissal back to the system.
 *
 *   - [ConnectivityManager.EXTRA_NETWORK] — the captive [Network]. The
 *     activity acquires a [Lease] on this network so the WebView's traffic
 *     routes via the captive interface — see [ProcessBinding] for the
 *     owner/borrower model this participates in.
 *
 *   - [ConnectivityManager.EXTRA_CAPTIVE_PORTAL_URL] — the URL the captive
 *     portal redirected to (the actual sign-in page). Available API 28+.
 *
 * Arriving here is not proof that the traffic can reach the gateway: a
 * secure VPN still covers this UID, so the bind can still fail with EPERM.
 * The activity therefore classifies the network first ([ConfinementState])
 * and shows a WebView only from [ConfinementState.Confined]; every other
 * state gets the confinement card instead of a page that cannot load.
 *
 * Every exit that destroys this screen answers
 * [CaptivePortal.reportCaptivePortalDismissed] (the Dismiss button, the back
 * gesture, swiping the task away), which makes Android re-check the network:
 * signed in, it validates; still captive, the sign-in notification comes back.
 * A fold, unfold or rotation does not rebuild this screen (the manifest's
 * `configChanges`), so the lease, the classification and the page all stay.
 * Backgrounding the whole app (a fold that locks the phone, a screen timeout,
 * a switch to another app) suspends the bind but keeps [lease] on the owner
 * stack, and foregrounding re-applies it; a re-bind refused then drops it.
 * This activity's lease only feeds classification, read through [leaseBound]
 * so a suspended, dropped or unbound lease is not counted as held. The page's
 * own lease is what matters: `GatepathWebView` requests a blank of its page
 * when this screen stops, refuses requests while its lease is not bound, and
 * reloads once it is bound again, or fails closed (issue #189).
 * A configuration change it does not handle in place (a language or font-size
 * switch) still rebuilds it; that rebuild answers nothing and leaves it to the
 * rebuilt screen.
 *
 * While the login page is showing for a venue whose first probe was a real
 * portal redirect (and only while this screen is STARTED, so never in the
 * background) a [SignInWatcher] re-probes the network every ~2 s (every 5 s
 * after the first minute, at most 10 minutes of watching in total) with the same probe
 * `onCreate` uses. Once it has seen the portal, two 204s in a row mean the
 * portal let the user through (a sign-in that clears while the screen is
 * stopped is still detected on return, within the limit below): the screen reports
 * [CaptivePortal.reportCaptivePortalDismissed] once (Dismiss, back and
 * `onDestroy` then see it as already answered), shows a short "Signed in"
 * confirmation and finishes. Android does not re-check on its own for minutes,
 * so without this the user had to tap Dismiss. A venue that answers the probe
 * with 204 before login (a walled garden allowlisting the probe host) is never
 * handed off by this watcher, and neither is the Unknown "try signing in
 * anyway" page, whose own probe already saw a 204; the user taps Dismiss there.
 * The page also has the same limit as one opened inside the app: 10 minutes
 * after it is first ready to be shown the session ends, Android is asked to re-check the
 * network and the screen closes. Every session that got that far writes one
 * audit entry when it ends, unless the process is killed first; a screen that
 * only ever showed a card opened no session and writes none. See
 * [HandoffSessionViewModel].
 * If the process dies before `onDestroy` runs, nothing is answered and Android
 * re-checks on its own schedule. This activity never sends
 * [CaptivePortal.ignoreNetwork] ("the user rejects this network" — Android drops
 * the Wi-Fi and disables auto-join); see [CaptivePortalReply].
 */
@AndroidEntryPoint
class CaptivePortalActivity : ComponentActivity() {

    @Inject
    lateinit var connectivityManager: ConnectivityManager

    @Inject
    lateinit var processBinding: AndroidProcessBinding

    @Inject
    lateinit var probe: PortalProbe

    /**
     * Injected only for [CaptivePortalMonitor.probeUrl]. This entry point must
     * probe the same endpoint the monitor does — in debug builds `AppModule`
     * resolves that from `Settings.Global.captive_portal_http_url`, so a
     * hardcoded gstatic URL here would answer 204 over the emulator's real NAT
     * and classify a genuinely captive network as Unknown. See
     * `tests/e2e-android/HARNESS_NOTES.md` §2.
     */
    @Inject
    lateinit var monitor: CaptivePortalMonitor

    /** The portal session: time limit, counters and audit entry. Survives a rebuild. */
    private val sessionModel: HandoffSessionViewModel by viewModels()

    /** True while [onStart] checks the limit; see [onSessionTimedOut]. */
    private var returning = false

    private var captivePortal: CaptivePortal? = null
    private var reported = false
    private var signedIn by mutableStateOf(false)
    private var watchJob: Job? = null
    private var signInWatcher: SignInWatcher? = null

    /**
     * The lease this activity acquired in [onCreate], so [onDestroy] can
     * release exactly that lease — see [ProcessBinding] for the owner-stack
     * model this participates in. Null until acquired (or if acquisition was
     * refused). Non-null does not mean still pinned once the app has been in
     * the background: see the class KDoc and [ProcessBinding.isLive].
     */
    private var lease: Lease<Network>? = null

    /**
     * Whether [lease] is on the owner stack **and** the process is bound to
     * its network right now ([ProcessBinding.isBound]), not merely granted
     * once or still listed. Classification can take tens of seconds and
     * [render] can run after the app has been in the background, by which
     * time the watchdog may have suspended the bind or a refused resume may
     * have dropped it (issue #189), or a borrow may pin another network;
     * `lease != null` or `isLive` would then
     * still claim the pin is held.
     */
    private fun leaseBound(): Boolean = lease?.let(processBinding::isBound) == true

    /**
     * This sign-in's log, exported by the "Log" button. Shared through
     * [SignInTimelineStore] so a rebuild or a reopen from the
     * notification keeps appending to one record. Null before the network is
     * known (the early-exit paths have nothing to record).
     */
    private var timeline: SignInTimeline? = null
    private var exportInFlight = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()

        // Android was already told this sign-in is done, then a configuration
        // change rebuilt the screen inside the "Signed in" window: just close.
        if (savedInstanceState?.getBoolean(STATE_REPORTED) == true) {
            finish()
            return
        }

        captivePortal = readCaptivePortalExtra(intent)
        // Nullable on purpose. Substituting the constant here would make the
        // system's absent URL indistinguishable from a real one, and the
        // probe's own discovered location — a better answer — would never be
        // consulted. Resolution happens after classification, below.
        val intentPortalUrl = intent.getStringExtra(ConnectivityManager.EXTRA_CAPTIVE_PORTAL_URL)

        if (captivePortal == null) {
            Log.w(TAG, "CAPTIVE_PORTAL intent missing CaptivePortal extra; finishing")
            finish()
            return
        }

        // The captive portal Network is delivered via EXTRA_NETWORK; without
        // it, the currently-bound or active network is considered. Either is
        // adopted only while it is a Wi-Fi, not a VPN, that Android itself
        // flags captive (see handoffNetwork): never cellular or a VPN taken
        // for the captive Wi-Fi, even when the intent names one.
        val network: Network? = handoffNetwork(
            fromIntent = readNetworkExtra(intent),
            fallback = runCatching { processBinding.current() }.getOrNull() ?: connectivityManager.activeNetwork,
            isCaptiveWifi = { candidate ->
                val caps = connectivityManager.getNetworkCapabilities(candidate)
                caps != null &&
                    caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) &&
                    !caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN) &&
                    caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_CAPTIVE_PORTAL)
            },
        )

        if (network == null) {
            // Not "the user rejects this network": onDestroy answers
            // DISMISSED, so Android re-checks and re-posts its sign-in
            // notification instead of dropping the Wi-Fi.
            Log.w(TAG, "No captive Wi-Fi found (the intent's network, or the fallback without one, is not a Wi-Fi Android flags captive); finishing")
            finish()
            return
        }

        val signInLog = SignInTimelineStore.shared.forNetwork(network.toString())
        timeline = signInLog
        signInLog.record(
            if (savedInstanceState == null) {
                "Sign-in screen opened by Android for network $network (Android's URL: ${LogRedaction.origin(intentPortalUrl)})"
            } else {
                "Sign-in screen rebuilt (a configuration change it does not handle in place, or an app restart; network $network)"
            },
        )

        // Acquire a lease on the captive network so the WebView's traffic
        // routes via that interface. A refused acquire (e.g. EPERM under a
        // secure VPN — the Tunnelled/Blocked path) returns null and claims
        // nothing; classification below still runs and explains why.
        // Opened from the notification while the app was in the background,
        // the binding may still be suspended: the lease is then granted but
        // its bind is deferred to the resume, so it is not logged as bound.
        lease = processBinding.acquire(network)
        if (lease == null) {
            Log.w(TAG, "processBinding.acquire($network) refused; not claiming the binding")
            signInLog.record("Wi-Fi pin refused (a VPN covering Gatepath refuses it)")
        } else if (leaseBound()) {
            signInLog.record("Wi-Fi pin granted: Gatepath's traffic is bound to this network")
        } else {
            signInLog.record("Wi-Fi pin requested: the bind waits until Gatepath is back in the foreground")
        }

        Log.i(
            TAG,
            "Handling captive portal for network $network at ${intentPortalUrl?.let { urlForLog(it) } ?: "(no url in intent)"}",
        )

        // Classification below can take tens of seconds against a gateway that
        // black-holes the probe (5s connect + 5s read, plus the VPN detector's
        // 2s+2s Tailscale localapi call). Put something on screen first: the
        // system just handed this activity the foreground, and a blank window
        // reads as a crash.
        setContent { GatepathTheme { ConfinementProbePlaceholder() } }

        // Not repeatOnLifecycle: the limit also closes a screen in the background.
        lifecycleScope.launch {
            sessionModel.timedOut.first { it }
            onSessionTimedOut()
        }

        lifecycleScope.launch {
            val bound = withContext(Dispatchers.IO) { probe.probe(network, testUrl = monitor.probeUrl) }
            val vpn = withContext(Dispatchers.IO) { VpnDetector.detect() }
            val strict = connectivityManager.getLinkProperties(network)?.privateDnsServerName != null
            // Android's own verdict: the sign-in URL it handed us, trusted only
            // while it still flags this network captive. Another app can launch
            // this activity with any URL, but cannot fake that system state.
            val systemFlagsCaptive = connectivityManager.getNetworkCapabilities(network)
                ?.hasCapability(NetworkCapabilities.NET_CAPABILITY_CAPTIVE_PORTAL) == true
            val androidPortalUrl = androidPortalVerdict(intentPortalUrl, systemFlagsCaptive)
            // The host the WebView will load: the probe's redirect, or Android's
            // URL when our probe got a 204 (a venue walled garden; see classify).
            // Skip the lookup when classify could not take that branch anyway.
            val urlToResolve = (bound as? ProbeResult.Portal)?.locationUrl
                ?: androidPortalUrl?.takeIf { bound is ProbeResult.Validated && leaseBound() }
            val resolved = urlToResolve?.let { url ->
                val host = runCatching { URI(url).host }.getOrNull()
                if (host == null || host.all { it.isDigit() || it == '.' } || host.contains(':')) null
                else withContext(Dispatchers.IO) { runCatching { network.getAllByName(host).isNotEmpty() }.getOrDefault(false) }
            }
            val state = classify(
                ClassificationInputs(
                    bound, null, vpn.interfaces, strict, resolved,
                    systemPortalUrl = intentPortalUrl,
                    systemFlagsCaptive = systemFlagsCaptive,
                    processBindHeld = leaseBound(),
                ),
            )
            Log.i(
                TAG,
                "System handoff confinement: ${state.schemaName} " +
                    "(probe=${probeLabel(bound)}, androidSaysPortal=${androidPortalUrl != null}, " +
                    "bindHeld=${leaseBound()}, vpn=${vpn.interfaces})",
            )
            signInLog.record("Probe of ${LogRedaction.origin(monitor.probeUrl)} over the Wi-Fi: ${probeDetail(bound)}")
            signInLog.record(
                "Android flags the network captive: ${if (systemFlagsCaptive) "yes" else "no"}; " +
                    "VPN interfaces: ${vpn.interfaces.ifEmpty { listOf("none") }.joinToString()}; " +
                    "strict Private DNS: ${if (strict) "yes" else "no"}",
            )
            signInLog.record(
                "Classified: ${state.schemaName}" +
                    ((state as? ConfinementState.Unknown)?.let { " (${it.reason})" } ?: ""),
            )
            // Best available sign-in URL, in descending order of authority:
            // Android's verdict (the intent's URL, only while Android flags the
            // network captive, so a spoofed intent cannot pick the page on a
            // normal network), then the location the probe actually found,
            // then the check URL itself — which the gateway is intercepting
            // anyway, so loading it yields the same login page.
            val handoffUrl = androidPortalUrl
                ?: (state as? ConfinementState.Confined)?.portalUrl
                ?: CONNECTIVITY_CHECK_URL
            val vpnKind = VpnKind.fromInterfaces(vpn.interfaces)
            render(
                state,
                if (state is ConfinementState.Confined) handoffUrl else null,
                network,
                handoffUrl,
                vpnKind,
                // Only a probe that was itself redirected proves the venue intercepts it.
                watchSignIn = state is ConfinementState.Confined && bound is ProbeResult.Portal,
            )
        }
    }

    /**
     * Show the sign-in page when [url] is non-null, otherwise the one action
     * this confinement state allows. "Share evidence" is absent on purpose:
     * the evidence bundle belongs to the ViewModel in `MainActivity`. What this
     * entry point offers instead is its own sign-in log ([exportLog]), on both
     * the page view and every card.
     *
     * **Unknown is rendered with this entry point's own copy**
     * ([ConfinementStateText.handoffUnknown]), because the default Unknown
     * action is "share evidence" and there is nothing here to share:
     *
     * - With no VPN interface up, the card offers to open the WebView at
     *   [handoffUrl] anyway. Reaching this activity at all means the system
     *   handed Gatepath a `CaptivePortal` token because *its* probe saw a
     *   portal, which outranks our own inconclusive one — so the honest
     *   offer is "try anyway", not a dead end.
     * - With a VPN interface up ([vpnKind] is not `NONE`), the card offers
     *   "Open VPN app" instead, exactly as [ConfinementState.Tunnelled] does.
     *   `Unknown` means the probe's failure had no typed errno
     *   ([com.ventouxlabs.gatepath.network.probeErrorReason]), and under a
     *   VPN an inconclusive probe is far more likely a tunnelled bind the
     *   platform did not surface than a real portal. Offering "try signing
     *   in anyway" there would hand a tunnelled user the one action this
     *   feature exists to withhold; offering nothing would leave a button
     *   that does nothing. A bound probe that actually returned 204 is told
     *   apart from a genuine probe error by
     *   [com.ventouxlabs.gatepath.network.UnknownReason.BOUND_VALIDATED] on
     *   the state, but that alone only proves the probe's own socket routed
     *   correctly — not that [lease] (the process-wide bind the WebView
     *   actually depends on) was granted. The sign-in offer under a VPN is
     *   kept only when [lease] is also still bound ([leaseBound]); see
     *   [ConfinementStateText.handoffUnknown].
     *
     * [ConfinementState.Tunnelled], [ConfinementState.Blocked] and
     * [ConfinementState.DnsStrict] keep their existing actions and never open
     * the WebView: for those we know *why* the page cannot load, and opening
     * it would reproduce the blank screen this flow exists to prevent.
     */
    private fun render(
        state: ConfinementState,
        url: String?,
        network: Network,
        handoffUrl: String,
        vpnKind: VpnKind,
        watchSignIn: Boolean = false,
    ) {
        if (url != null) sessionModel.open(url, confined = state is ConfinementState.Confined)
        timeline?.record(if (url != null) "Showing the login page: ${LogRedaction.origin(url)}" else "Showing the '${state.schemaName}' card")
        if (url != null && watchSignIn) watchForSignIn(network)
        setContent {
            GatepathTheme {
                if (signedIn) {
                    SignedInConfirmation()
                } else if (url != null) {
                    PortalScreen(
                        portalUrl = url,
                        network = network,
                        processBinding = processBinding,
                        onDismiss = ::reportSignedIn,
                        onBlockedNavigation = sessionModel.session::recordNavigation,
                        onBlockedResource = sessionModel.session::recordResource,
                        onTlsCertErrorBypassed = sessionModel.session::recordTlsCertErrorBypassed,
                        // No evidence record on this entry point — see render's KDoc.
                        onCertSummary = {},
                        // No IncidentTracker on this entry point either — see
                        // render's KDoc. The console capture from a session
                        // opened here is simply untagged.
                        incidentId = null,
                        timeline = timeline,
                        onExportLog = ::exportLog,
                        // A session that ended while this screen was stopped
                        // must not load its page again before the screen goes.
                        sessionActive = { sessionModel.session.isActive },
                    )
                } else {
                    val kind = when (state) {
                        is ConfinementState.Tunnelled -> state.vpnKind
                        is ConfinementState.Blocked -> state.vpnKind
                        is ConfinementState.Unknown -> vpnKind
                        is ConfinementState.Confined, is ConfinementState.DnsStrict -> VpnKind.NONE
                    }
                    val (label, launch) = VpnAppLauncher.resolve(this, kind)
                    // Unknown gets this entry point's own sentence and action;
                    // see this function's KDoc. Null for every other state.
                    val handoffUnknown = (state as? ConfinementState.Unknown)
                        ?.let { ConfinementStateText.handoffUnknown(it.reason, vpnKind, label, processBindHeld = leaseBound()) }
                    // Scaffold, not a bare card: enableEdgeToEdge() is active,
                    // so without innerPadding the card draws under the status
                    // and navigation bars.
                    Scaffold { innerPadding ->
                        ConfinementCard(
                            state = state,
                            vpnAppLabel = label,
                            onAction = { action ->
                                // The card dispatches the state's default
                                // action (SHARE_EVIDENCE for Unknown); on
                                // this entry point that means the handoff
                                // copy's action instead.
                                val effective = handoffUnknown?.action ?: action
                                timeline?.record("Tapped card action: $effective")
                                when (effective) {
                                    ConfinementAction.OPEN_VPN_APP -> startActivity(launch)
                                    ConfinementAction.OPEN_NETWORK_SETTINGS ->
                                        startActivity(Intent(Settings.ACTION_WIRELESS_SETTINGS))
                                    ConfinementAction.SIGN_IN_HERE ->
                                        render(state, handoffUrl, network, handoffUrl, vpnKind, watchSignIn = false)
                                    // Unreachable here: Unknown is the only
                                    // state whose default action is sharing,
                                    // and it is remapped above.
                                    ConfinementAction.SHARE_EVIDENCE -> Unit
                                }
                            },
                            onShareEvidence = {},
                            modifier = Modifier.padding(innerPadding),
                            actionLabelOverride = handoffUnknown?.actionLabel,
                            sentenceOverride = handoffUnknown?.sentence,
                            // No bundle on this entry point — MainActivity owns
                            // sharing. Rendering the button here would show a
                            // control that silently does nothing.
                            showShareEvidence = false,
                            onExportLog = ::exportLog,
                        )
                    }
                }
            }
        }
    }

    /**
     * What the user looks at while the network is being classified. Deliberately
     * says nothing about the outcome — at this point Gatepath does not yet know
     * whether it can reach the gateway.
     */
    @Composable
    private fun ConfinementProbePlaceholder() {
        Scaffold { innerPadding ->
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(innerPadding)
                    .padding(24.dp),
                verticalArrangement = Arrangement.Center,
                horizontalAlignment = Alignment.CenterHorizontally,
            ) {
                CircularProgressIndicator()
                Text(
                    text = "Checking this network…",
                    style = MaterialTheme.typography.bodyLarge,
                    textAlign = TextAlign.Center,
                    modifier = Modifier.padding(top = 16.dp),
                )
            }
        }
    }

    /** What the user sees for the moment between auto-detection and [finish]. */
    @Composable
    private fun SignedInConfirmation() {
        Scaffold { innerPadding ->
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .padding(innerPadding)
                    .padding(24.dp),
                verticalArrangement = Arrangement.Center,
                horizontalAlignment = Alignment.CenterHorizontally,
            ) {
                Text(
                    text = stringResource(R.string.signin_detected),
                    style = MaterialTheme.typography.headlineSmall,
                    textAlign = TextAlign.Center,
                )
            }
        }
    }

    /**
     * Poll for sign-in while STARTED; [repeatOnLifecycle] cancels the probe loop
     * when the screen stops and restarts it when it returns. The watcher keeps
     * its progress (portal seen, time budget) across those restarts, so a
     * sign-in that clears while the screen is stopped is still detected on
     * return, and the 10-minute budget is total, not per stint. A second call
     * while a watch is running, or after reporting, does nothing.
     */
    private fun watchForSignIn(network: Network) {
        if (reported || watchJob?.isActive == true) return
        val watcher = signInWatcher ?: SignInWatcher(
            probe = { withContext(Dispatchers.IO) { probe.probe(network, testUrl = monitor.probeUrl) } },
            clock = SystemClock::elapsedRealtime,
        ).also { signInWatcher = it }
        watchJob = lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                if (watcher.awaitSignIn()) {
                    onSignInDetected(watcher)
                } else {
                    timeline?.record("Stopped watching for sign-in after 10 minutes in total")
                    // Cancelling the job (not just returning) stops
                    // repeatOnLifecycle from re-entering this block on the next
                    // START; the exhausted watcher would refuse anyway.
                    watchJob?.cancel()
                }
            }
        }
    }

    private fun onSignInDetected(watcher: SignInWatcher) {
        // Runs inside watchJob; cancelling it only takes effect at the next
        // suspension point, so everything below still runs to completion. It
        // stops repeatOnLifecycle from re-running the watcher on a later START.
        watchJob?.cancel()
        // Integers only: no URL, header or response text goes in this line.
        val portalAt = watcher.portalSeenAtProbe
        if (!reportOnce(
                "Sign-in detected after ${watcher.probeCount} probes (portal seen at probe $portalAt): " +
                    "told Android to re-check the network",
            )
        ) {
            return
        }
        sessionModel.session.signedIn()
        signedIn = true
        // A rebuild during this window (config change) cancels this scope;
        // the rebuilt screen sees the saved `reported` flag and finishes itself.
        lifecycleScope.launch {
            delay(SIGNED_IN_DISPLAY_MS)
            finish()
        }
    }

    /** Answers Android exactly once; false when something already did. */
    private fun reportOnce(logLine: String): Boolean {
        if (reported) return false
        reported = true
        tellAndroidToRecheck()
        timeline?.record(logLine)
        return true
    }

    /** The token comes from whoever launched this screen, so it may be unusable. */
    private fun tellAndroidToRecheck() {
        runCatching { captivePortal?.reportCaptivePortalDismissed() }
            .onFailure { Log.w(TAG, "Could not answer Android: ${it.javaClass.simpleName}") }
    }

    /**
     * Tell the system the user signed in. The system re-validates the network
     * and clears the captive-portal flag. Subsequent connectivity goes
     * through the normal validated path.
     */
    private fun reportSignedIn() {
        reportOnce("Dismiss tapped: told Android to re-check the network")
        sessionModel.session.dismiss()
        finish()
    }

    /**
     * The session limit passed. Android re-checks the network and, if it is
     * still captive, posts its sign-in notification again.
     */
    private fun onSessionTimedOut() {
        watchJob?.cancel()
        reportOnce("Closed after the 10-minute limit: told Android to re-check the network")
        // In onStart the lifecycle is not STARTED yet, but the user is looking.
        if (returning || lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED)) {
            Toast.makeText(this, R.string.signin_timed_out, Toast.LENGTH_LONG).show()
        }
        finish()
    }

    override fun onStart() {
        // Before the page's own ON_START, which would otherwise reload it. The
        // limit's timer does not run while the device sleeps.
        returning = true
        sessionModel.session.expireIfDue()
        returning = false
        super.onStart()
    }

    /**
     * Writes this sign-in's log (hostnames only, see SignInTimeline) to the
     * FileProvider cache and opens the share sheet, like MainActivity's
     * "Share diagnostics".
     */
    private fun exportLog() {
        val log = timeline ?: return
        // A double tap would write the same file twice and open two share sheets.
        if (exportInFlight) return
        exportInFlight = true
        lifecycleScope.launch {
            try {
                val uri = DiagnosticsSharer.writeSignInLog(this@CaptivePortalActivity, log)
                val sendIntent = DiagnosticsSharer.sendIntent(uri, getString(R.string.share_signin_log_subject))
                startActivity(Intent.createChooser(sendIntent, getString(R.string.share_signin_log_chooser)))
                log.record("Log exported")
            } catch (e: CancellationException) {
                throw e // cooperative cancellation is not a failure — never swallow it
            } catch (e: Exception) {
                Log.e(TAG, "Sign-in log export failed", e)
                log.record("Log export failed: ${e.javaClass.simpleName}")
                Toast.makeText(this@CaptivePortalActivity, R.string.share_signin_log_error, Toast.LENGTH_LONG).show()
            } finally {
                exportInFlight = false
            }
        }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putBoolean(STATE_REPORTED, reported)
    }

    override fun onDestroy() {
        super.onDestroy()
        // Leaving without the Dismiss button (back gesture, swipe-away) still
        // asks Android to re-check the network; a configuration-change rebuild
        // says nothing because the rebuilt screen gets the same token. See
        // CaptivePortalReply for why this is never ignoreNetwork.
        val reply = CaptivePortalReply.onDestroy(
            alreadyReported = reported,
            changingConfigurations = isChangingConfigurations,
        )
        when (reply) {
            CaptivePortalReply.DISMISSED -> tellAndroidToRecheck()
            CaptivePortalReply.NONE -> Unit
        }
        timeline?.record(
            when {
                isChangingConfigurations -> "Screen rebuilding for a configuration change: nothing told to Android"
                reply == CaptivePortalReply.DISMISSED -> "Screen closed: told Android to re-check the network"
                else -> "Screen closed (Android already answered)"
            },
        )
        // Release this activity's own lease, if it holds one. This is safe
        // under MainActivity's live WebView (which holds its own lease on the
        // owner stack) precisely because ProcessBinding tracks owners by
        // lease, not by comparing the process-wide slot's current value —
        // see ProcessBinding's KDoc for the full owner/borrower model this
        // replaced the old per-caller compare-and-null with.
        // Forget it before releasing, so nothing reads a lease mid-release;
        // ProcessBinding.release never throws.
        val held = lease
        lease = null
        held?.let(processBinding::release)
    }

    /** One line for the sign-in log. Error text is masked by LogRedaction.redact on the way in. */
    private fun probeDetail(result: ProbeResult): String = when (result) {
        ProbeResult.Validated -> "204, so this probe saw no portal"
        is ProbeResult.Portal -> "portal at ${LogRedaction.origin(result.locationUrl)} (HTTP ${result.capture?.httpStatus ?: "?"})"
        is ProbeResult.Error -> "error ${result.reason}: ${result.message}"
    }

    /** Explicit labels: release builds are minified, so class names would read as `c`. */
    private fun probeLabel(result: ProbeResult): String = when (result) {
        ProbeResult.Validated -> "validated"
        is ProbeResult.Portal -> "portal"
        is ProbeResult.Error -> "error"
    }

    /**
     * Portal URLs carry MAC addresses and session tokens in their query
     * strings, so release builds log only the host (as GatepathWebView does).
     */
    private fun urlForLog(url: String): String =
        if (BuildConfig.DEBUG) url else runCatching { URI(url).host }.getOrNull() ?: "(no host)"

    @Suppress("DEPRECATION")
    private fun readCaptivePortalExtra(intent: Intent): CaptivePortal? {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent.getParcelableExtra(
                ConnectivityManager.EXTRA_CAPTIVE_PORTAL,
                CaptivePortal::class.java,
            )
        } else {
            intent.getParcelableExtra(ConnectivityManager.EXTRA_CAPTIVE_PORTAL)
        }
    }

    @Suppress("DEPRECATION")
    private fun readNetworkExtra(intent: Intent): Network? {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent.getParcelableExtra(
                ConnectivityManager.EXTRA_NETWORK,
                Network::class.java,
            )
        } else {
            intent.getParcelableExtra(ConnectivityManager.EXTRA_NETWORK)
        }
    }

    companion object {
        private const val TAG = "GatepathCaptive"
        private const val SIGNED_IN_DISPLAY_MS = 1_500L
        private const val STATE_REPORTED = "reported"
    }
}
