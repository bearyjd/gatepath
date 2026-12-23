package com.ventouxlabs.gatepath

import android.os.SystemClock
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.ventouxlabs.gatepath.audit.AuditLog
import com.ventouxlabs.gatepath.audit.sessionAuditEntry
import com.ventouxlabs.gatepath.network.VpnDetector
import com.ventouxlabs.gatepath.session.CloseReason
import com.ventouxlabs.gatepath.session.HandoffSession
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import java.time.Instant
import java.time.format.DateTimeFormatter

/**
 * Keeps [CaptivePortalActivity]'s [HandoffSession] across a configuration-change
 * rebuild, so a rebuild neither restarts the time limit nor writes a second
 * audit entry. Cleared when the screen really closes, which ends a session that
 * nothing else ended. If the process is killed first, no entry is written.
 */
class HandoffSessionViewModel : ViewModel() {

    private val _timedOut = MutableStateFlow(false)

    /** True once the limit closed the session; the screen then has to go. */
    val timedOut: StateFlow<Boolean> = _timedOut.asStateFlow()

    val session = HandoffSession(
        clock = SystemClock::elapsedRealtime,
        utcNow = { DateTimeFormatter.ISO_INSTANT.format(Instant.now()) },
        onCompleted = { completed, confined ->
            // VPNs as they are at close, like MainViewModel. Detected off the
            // main thread: it can make a network request.
            AuditLog.appendDetached { sessionAuditEntry(completed, VpnDetector.detect(), confined) }
            if (completed.closeReason == CloseReason.TIMEOUT) _timedOut.value = true
        },
    )

    /** See [HandoffSession.open]. */
    fun open(portalUrl: String, confined: Boolean) {
        if (session.open(portalUrl, confined)) viewModelScope.launch { session.awaitLimit() }
    }

    override fun onCleared() {
        session.dismiss()
    }
}
