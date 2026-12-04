package com.ventouxlabs.gatepath.ui

import android.util.Log
import android.webkit.ServiceWorkerClient
import android.webkit.ServiceWorkerController
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import java.util.concurrent.atomic.AtomicBoolean

private const val TAG = "GatepathWebView"

/**
 * Thin wiring of [ServiceWorkerPin] into Android's process-wide
 * [ServiceWorkerController] (API 24+; minSdk is 29). Installed once, before a
 * sign-in WebView loads anything, and never cleared: clearing on one screen's
 * dispose would leave another live screen's service workers unchecked, and
 * with no screen registered the client already refuses everything.
 */
object PinServiceWorkerClient {
    val pin = ServiceWorkerPin()
    private val installed = AtomicBoolean(false)

    /** Main thread. Idempotent. */
    fun install() {
        if (!installed.compareAndSet(false, true)) return
        ServiceWorkerController.getInstance().setServiceWorkerClient(
            object : ServiceWorkerClient() {
                override fun shouldInterceptRequest(request: WebResourceRequest): WebResourceResponse? {
                    val requestUrl = runCatching { request.url.toString() }.getOrNull()
                    if (pin.allows(requestUrl)) return null
                    Log.d(TAG, "Refusing service-worker fetch ${request.url.forLog()}: Wi-Fi pin not held (fails closed)")
                    return pinNotHeldResponse()
                }
            },
        )
    }
}
