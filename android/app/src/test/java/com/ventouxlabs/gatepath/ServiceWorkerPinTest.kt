package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.ui.BlankUrl
import com.ventouxlabs.gatepath.ui.ServiceWorkerPin
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** Pure-JVM tests for [ServiceWorkerPin]: service-worker fetches get the page's pin decision. */
class ServiceWorkerPinTest {

    private val portal = "https://portal.example/sw-fetch"

    @Test
    fun `with no screen registered every fetch but a blank is refused`() {
        val pin = ServiceWorkerPin()

        assertFalse(pin.allows(portal))
        assertTrue(pin.allows(BlankUrl.ABOUT_BLANK))
    }

    @Test
    fun `a fetch passes only while a registered screen's pin is held`() {
        val pin = ServiceWorkerPin()
        var held = true
        val screen = { held }
        pin.register(screen)

        assertTrue(pin.allows(portal))
        held = false
        assertFalse(pin.allows(portal))
        assertFalse(pin.allows(null))
    }

    @Test
    fun `an unregistered screen no longer lets fetches through`() {
        val pin = ServiceWorkerPin()
        val screen = { true }
        pin.register(screen)

        pin.unregister(screen)

        assertFalse(pin.allows(portal))
    }
}
