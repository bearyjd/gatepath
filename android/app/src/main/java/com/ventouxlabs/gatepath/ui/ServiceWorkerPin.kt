package com.ventouxlabs.gatepath.ui

import java.util.concurrent.CopyOnWriteArrayList

/**
 * The pin decision for service-worker fetches, which never reach a WebView's
 * own `shouldInterceptRequest`: Android routes them through one process-wide
 * `ServiceWorkerClient` (see `PinServiceWorkerClient`), not through any one
 * screen. So the live sign-in screens register here, and a fetch is checked
 * with the same [PinnedRequestPolicy] as a page request, held if any live
 * screen's pin is held. With no screen registered nothing is held, and every
 * fetch but a blank page is refused: a service worker that outlives its
 * screen fails closed.
 *
 * Thread-safe: fetches are checked on a WebView background thread while
 * screens register and unregister on the main thread. Pure Kotlin so it runs
 * under `run-jvm-tests.sh`.
 */
class ServiceWorkerPin {
    private val screens = CopyOnWriteArrayList<() -> Boolean>()

    /** Registers a screen's "is my pin held" check; the same instance unregisters it. */
    fun register(pinHeld: () -> Boolean) {
        screens.add(pinHeld)
    }

    fun unregister(pinHeld: () -> Boolean) {
        screens.removeAll { it === pinHeld }
    }

    fun allows(url: String?): Boolean = PinnedRequestPolicy.allows(screens.any { it() }, url)
}
