package com.ventouxlabs.gatepath.ui

/**
 * The sign-in WebView's own blank pages, tagged with a generation.
 *
 * `WebViewClient.onPageFinished` carries a URL but no load identity, so a
 * plain `about:blank` completion cannot be told apart from an older blank
 * still finishing, or from a duplicate. Each blank the screen requests is
 * `about:blank#gatepath-<generation>`; [GateSlot] accepts only the latest
 * generation's completion. A fragment on `about:blank` never touches the
 * network. The one shared spelling of `about:blank` for the request policy,
 * `onPageStarted` and `onPageFinished`.
 */
object BlankUrl {
    const val ABOUT_BLANK = "about:blank"
    private const val TAG = "$ABOUT_BLANK#gatepath-"

    fun forGeneration(generation: Long): String = "$TAG$generation"

    /** The generation of one of [forGeneration]'s URLs, or null for anything else (a plain `about:blank` included). */
    fun generationOf(url: String?): Long? =
        if (url != null && url.startsWith(TAG)) url.substring(TAG.length).toLongOrNull() else null

    /** Exactly `about:blank` (any case), or one of this screen's tagged blanks. */
    fun isBlank(url: String?): Boolean = url.equals(ABOUT_BLANK, ignoreCase = true) || generationOf(url) != null
}
