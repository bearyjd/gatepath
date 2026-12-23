package com.ventouxlabs.gatepath.diag

import com.ventouxlabs.gatepath.network.ConfinementState

/**
 * When the diagnostic battery runs without being asked. Not while a sign-in
 * page is about to open: most sign-ins just work, and the battery can tell
 * Cloudflare that this device is behind a portal. README, the store text and
 * SECURITY_MODEL.md all promise this.
 */
object DiagnosisTrigger {
    fun onIncident(state: ConfinementState): Boolean = state !is ConfinementState.Confined

    /** The sign-in page did not load. Once per incident, and only for the one the session belongs to. */
    fun onLoadFailure(sessionIncidentId: Long, currentIncidentId: Long, diagnosed: Boolean, running: Boolean): Boolean =
        sessionIncidentId != 0L && sessionIncidentId == currentIncidentId && !diagnosed && !running
}
