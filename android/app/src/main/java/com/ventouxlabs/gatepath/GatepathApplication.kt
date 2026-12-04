package com.ventouxlabs.gatepath

import android.app.Application
import android.util.Log
import androidx.lifecycle.ProcessLifecycleOwner
import com.ventouxlabs.gatepath.audit.AuditLog
import com.ventouxlabs.gatepath.di.ProcessBindingEntryPoint
import com.ventouxlabs.gatepath.network.AndroidProcessBinding
import dagger.hilt.android.EntryPointAccessors
import dagger.hilt.android.HiltAndroidApp

@Suppress("unused") // Application class referenced from AndroidManifest.

private const val TAG = "GatepathApp"

@HiltAndroidApp
class GatepathApplication : Application() {

    private val processBinding: AndroidProcessBinding by lazy {
        EntryPointAccessors.fromApplication(this, ProcessBindingEntryPoint::class.java).processBinding()
    }

    override fun onCreate() {
        super.onCreate()
        AuditLog.init(filesDir)
        // Watchdog: force-bind null (keeping the owners' leases) when the
        // WHOLE app goes to background. ProcessLifecycleOwner debounces across
        // per-Activity pause/resume transitions (rotation, single-task switch,
        // intent-launched activity), so routine in-app navigation does NOT
        // trigger a clear. See SECURITY_MODEL.md "Caveat — bindProcessToNetwork
        // is process-wide" for the leak class this defends against, and
        // ProcessBinding's KDoc for why suspendBinding() is safe to call even with
        // a borrow (the monitor's probe) in flight. On foreground it re-applies
        // the top lease; a refused re-bind drops the leases on that network and
        // tells their holders (onDropped), and the process stays unbound. The
        // owners do not rely on the order of these callbacks: GatepathWebView
        // requests a blank of its page on its own screen's ON_STOP (before the
        // suspend; possibly with no gap, and not guaranteed committed), refuses
        // requests while its lease is not bound, and reloads once it is bound
        // again — whether its screen's ON_START re-check runs before or after
        // the resume (issue #189).
        ProcessLifecycleOwner.get().lifecycle.addObserver(
            BindWatchdog(
                onAppBackgrounded = {
                    runCatching { processBinding.suspendBinding() }
                        .onSuccess {
                            if (it) {
                                Log.d(TAG, "Process binding suspended (app backgrounded)")
                            } else {
                                Log.w(TAG, "Process binding suspended but the unbind was refused (app backgrounded)")
                            }
                        }
                        .onFailure { Log.w(TAG, "Failed to suspend process binding: ${it.message}") }
                },
                onAppForegrounded = {
                    runCatching { processBinding.resumeBinding() }
                        .onSuccess { if (!it) Log.w(TAG, "Resume: re-bind refused; that network's leases dropped, process left unbound") }
                        .onFailure { Log.w(TAG, "Failed to resume process binding: ${it.message}") }
                },
            )
        )
    }

    override fun onTerminate() {
        // Belt-and-braces: clear the binding on orderly shutdown. Android
        // rarely calls this, but when it does we want the process to leave
        // a clean kernel state.
        clearProcessNetworkBinding("onTerminate")
        super.onTerminate()
    }

    private fun clearProcessNetworkBinding(reason: String) {
        runCatching {
            if (processBinding.releaseAll()) {
                Log.d(TAG, "Released all process-binding leases ($reason)")
            } else {
                Log.w(TAG, "Released all process-binding leases but the unbind was refused ($reason)")
            }
        }.onFailure { ex ->
            Log.w(TAG, "Failed to release process-binding leases ($reason): ${ex.message}")
        }
    }
}
