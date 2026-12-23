package com.ventouxlabs.gatepath.network

import java.net.HttpURLConnection

/**
 * What Gatepath's own requests say they are. Without this Android adds a
 * default naming the phone model and OS build, which would tell Google,
 * Cloudflare and the captive gateway more than the check needs. The value is
 * the one AOSP's own captive-portal check sends, so a gateway answers both
 * alike and Gatepath does not stand out.
 */
internal const val GENERIC_USER_AGENT =
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/60.0.3112.32 Safari/537.36"

/** Call on every connection before it is opened (guarded by `HttpIdentityTest`). */
internal fun HttpURLConnection.useGenericUserAgent() = setRequestProperty("User-Agent", GENERIC_USER_AGENT)
