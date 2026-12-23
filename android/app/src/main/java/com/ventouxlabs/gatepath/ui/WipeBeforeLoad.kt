package com.ventouxlabs.gatepath.ui

/**
 * Holds a page load until the wipe of the previous session's cookies has
 * finished. Closing a sign-in page wipes it, but a process killed in the
 * background never gets there, so what it left behind would go out with the
 * next session's first request.
 *
 * Main thread only.
 */
class WipeBeforeLoad(private val load: (String) -> Unit) {
    private var wipes = 0
    private var pending: String? = null

    /** A wipe began; returns what to call when it is done. Extra calls do nothing. */
    fun wipeStarted(): () -> Unit {
        wipes++
        var done = false
        return {
            if (!done) {
                done = true
                wipes--
                if (wipes == 0) pending?.let { url ->
                    pending = null
                    load(url)
                }
            }
        }
    }

    /** Loads [url] now, or once no wipe is running. The latest request wins. */
    fun load(url: String) {
        if (wipes == 0) load.invoke(url) else pending = url
    }

    /** The load was stopped or blanked: a held one must not go out later, without its pin. */
    fun cancel() {
        pending = null
    }
}
