package com.ventouxlabs.gatepath.diag

import com.ventouxlabs.gatepath.network.ConfinementState
import com.ventouxlabs.gatepath.network.VpnKind
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class DiagnosisTriggerTest {
    @Test
    fun `an incident whose sign-in page can open runs nothing`() {
        assertFalse(DiagnosisTrigger.onIncident(ConfinementState.Confined("http://p.example/", null)))
        assertTrue(DiagnosisTrigger.onIncident(ConfinementState.Blocked(VpnKind.NONE)))
    }

    @Test
    fun `a load failure runs once, for the session's own incident`() {
        assertTrue(DiagnosisTrigger.onLoadFailure(3, 3, diagnosed = false, running = false))
        assertFalse("no incident", DiagnosisTrigger.onLoadFailure(0, 0, diagnosed = false, running = false))
        assertFalse("superseded", DiagnosisTrigger.onLoadFailure(3, 4, diagnosed = false, running = false))
        assertFalse("already diagnosed", DiagnosisTrigger.onLoadFailure(3, 3, diagnosed = true, running = false))
        assertFalse("already running", DiagnosisTrigger.onLoadFailure(3, 3, diagnosed = false, running = true))
    }
}
