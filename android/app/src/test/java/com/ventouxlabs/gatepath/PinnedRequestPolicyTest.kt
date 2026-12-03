package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.ui.PinnedRequestPolicy
import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * Pure-JVM tests for [PinnedRequestPolicy]: which sign-in WebView requests may
 * go out, given whether the Wi-Fi pin is held (issue #189).
 */
class PinnedRequestPolicyTest {

    /** url -> (allowed while pinned, allowed while not pinned). */
    private val truthTable: List<Triple<String?, Boolean, Boolean>> = listOf(
        Triple("https://portal.example/login", true, false),
        Triple("http://192.168.1.1/", true, false),
        Triple("HTTPS://PORTAL.EXAMPLE/", true, false),
        Triple("ws://portal.example/socket", true, false),
        Triple("wss://portal.example/socket", true, false),
        Triple("ftp://portal.example/", true, false),
        Triple("intent://x#Intent;end", true, false),
        // Local schemes: only the fail-closed blanking's own about:blank may
        // pass unpinned. data:, blob: and javascript: run page-supplied content
        // and are allowed only while the pin is held.
        Triple("about:blank", true, true),
        Triple("ABOUT:BLANK", true, true),
        Triple("about:srcdoc", true, false),
        Triple("about:blank-not", true, false),
        // The screen's own tagged blanks (BlankUrl) pass; other fragments do not.
        Triple("about:blank#gatepath-7", true, true),
        Triple("about:blank#gatepath-x", true, false),
        Triple("about:blank#other", true, false),
        Triple("data:text/html,<p>hi</p>", true, false),
        Triple("blob:https://portal.example/1234", true, false),
        Triple("javascript:alert(1)", true, false),
        // Missing or malformed: fail closed while unpinned.
        Triple(null, true, false),
        Triple("", true, false),
        Triple("not a url", true, false),
    )

    @Test
    fun `truth table`() {
        for ((url, pinned, unpinned) in truthTable) {
            assertEquals("pinned: $url", pinned, PinnedRequestPolicy.allows(true, url))
            assertEquals("unpinned: $url", unpinned, PinnedRequestPolicy.allows(false, url))
        }
    }
}
