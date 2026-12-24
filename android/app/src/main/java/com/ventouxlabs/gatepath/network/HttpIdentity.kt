package com.ventouxlabs.gatepath.network

import android.net.Network
import java.net.HttpURLConnection
import java.net.URL

/**
 * What Gatepath's own requests say they are. Without this Android adds a
 * default naming the phone model and OS build, which would tell Google,
 * Cloudflare and the captive gateway more than the check needs. The value is
 * the one AOSP's own captive-portal check sends, so a gateway answers both
 * alike and Gatepath does not stand out.
 */
internal const val GENERIC_USER_AGENT =
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/60.0.3112.32 Safari/537.36"

/**
 * The only place a connection is made (guarded by `HttpIdentityTest`): over
 * [network], or the default route when it is null.
 */
internal fun openGatepathConnection(network: Network?, url: URL): HttpURLConnection {
    val conn = (if (network != null) network.openConnection(url) else url.openConnection()) as HttpURLConnection
    conn.setRequestProperty("User-Agent", GENERIC_USER_AGENT)
    return conn
}
