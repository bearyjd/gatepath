package com.ventouxlabs.gatepath.audit

import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.serialization.encodeToString
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.io.File

private const val TAG = "GatepathAudit"

/**
 * How many entries a diagnostics bundle carries. Matches `AUDIT_TAIL` in
 * `desktop/gatepath-netns-helper/packaging/collect-diagnostics.sh`, which bounds
 * the desktop bundle the same way. `AuditTailParityTest` fails if they drift:
 * the two sides already agreed on *which* fields to scrub and disagreed on *how
 * much* to send, which is the gap this constant closes.
 */
const val BUNDLE_TAIL_LIMIT = 5000

/**
 * Outcome of reading the audit log for a bundle.
 *
 * [unreadable] is reported rather than swallowed. Dropping bad lines silently
 * would let someone debug a gap in the timeline without being able to tell a
 * missing event from a dropped line.
 */
data class AuditReadResult(
    val entries: List<AuditEntry>,
    val unreadable: Int,
)

/**
 * Coroutine-safe, append-only JSONL audit log writer.
 *
 * The [AuditLogWriter] inner class accepts a [File] and is usable in plain JVM tests.
 * [AuditLog] is the Android-aware singleton that resolves [filesDir] at runtime.
 *
 * Both share the same [AuditLogWriter] implementation to guarantee schema parity.
 */
class AuditLogWriter(private val file: File) {

    private val mutex = Mutex()
    private val json = Json { encodeDefaults = true }

    // Reading is deliberately lenient where writing stays strict. A log written
    // by a newer build can carry keys this one has never heard of, and kotlinx
    // rejects unknown keys by default — which would take the whole diagnostics
    // bundle down over a field nobody needed to read. Writing is untouched, so
    // the desktop schema parity this class exists to guarantee is unaffected.
    private val readerJson = Json { encodeDefaults = true; ignoreUnknownKeys = true }

    /** Append one [AuditEntry] to the JSONL file. Coroutine-safe via [Mutex]. */
    suspend fun append(entry: AuditEntry) {
        val line = json.encodeToString(entry)
        mutex.withLock {
            file.appendText(line + "\n", Charsets.UTF_8)
        }
    }

    /**
     * Read at most [limit] most recent entries, in chronological (file) order.
     *
     * Bounded two ways, both of which matter on a phone whose log has been
     * accumulating for a year:
     *
     * 1. Only [limit] lines are ever held, via a ring buffer over a streaming
     *    read. Reading the whole file first and truncating afterwards would
     *    still spike the heap on the read itself.
     * 2. A line that fails to parse is counted and skipped, never thrown. This
     *    log is appended to by a process the OS can kill mid-write, so a
     *    truncated final line is an ordinary state — and it must not cost the
     *    user every other entry at the moment they are trying to report a
     *    problem.
     */
    fun readRecent(limit: Int = BUNDLE_TAIL_LIMIT): AuditReadResult {
        if (limit <= 0 || !file.exists()) return AuditReadResult(emptyList(), 0)

        val tail = ArrayDeque<String>()
        file.useLines(Charsets.UTF_8) { lines ->
            for (line in lines) {
                if (line.isBlank()) continue
                if (tail.size == limit) tail.removeFirst()
                tail.addLast(line)
            }
        }

        var unreadable = 0
        val entries = tail.mapNotNull { line ->
            runCatching { readerJson.decodeFromString<AuditEntry>(upgradeV1(line)) }
                // Counted, not logged: AuditLogWriter is deliberately free of
                // android.* so it stays JVM-testable, and the count reaches the
                // user in the bundle itself rather than in a logcat line nobody
                // reads. (Calling Log here also throws "not mocked" under the
                // Gradle unit-test runtime, which is how this was caught.)
                .onFailure { unreadable++ }
                .getOrNull()
        }
        return AuditReadResult(entries, unreadable)
    }

    /**
     * v1 lines carry `blocked_*` counters; v2 renamed them to `observed_*`
     * (the semantics changed in PR #33, the names could not until a version
     * bump). Rewrite the keys so a v1 line decodes with its counts intact.
     * Names are duplicated from docs/audit_log_schema.json `v1_key_renames`;
     * AuditSchemaParityTest pins them.
     */
    private fun upgradeV1(line: String): String {
        val obj = runCatching { Json.parseToJsonElement(line).jsonObject }.getOrNull() ?: return line
        if (obj["schema_version"]?.jsonPrimitive?.intOrNull != 1) return line
        val renamed = obj.entries.associate { (k, v) -> (V1_RENAMES[k] ?: k) to v }
        return JsonObject(renamed).toString()
    }

    internal companion object {
        private val V1_RENAMES = mapOf(
            "blocked_navigation_attempts" to "observed_navigation_attempts",
            "blocked_resource_requests" to "observed_resource_requests",
        )

        /** Visible to tests via `-Xfriend-paths`; do not widen to public. */
        internal fun v1KeyRenamesForTest(): Map<String, String> = V1_RENAMES
    }
}

/**
 * Android-aware audit log singleton.
 * Initialised by [GatepathApplication] with the app's [filesDir].
 */
object AuditLog {

    @Volatile
    private var writer: AuditLogWriter? = null

    private val detachedScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    /** Must be called once from Application.onCreate before any [append] call. */
    fun init(filesDir: File) {
        writer = AuditLogWriter(File(filesDir, "audit.jsonl"))
    }

    suspend fun append(entry: AuditEntry) {
        val w = writer
        if (w == null) {
            Log.e(TAG, "AuditLog.append called before init()")
            return
        }
        w.append(entry)
    }

    /**
     * [append] for a caller that is going away, such as a screen being closed:
     * neither [entry], which runs on an IO thread, nor the write is tied to the
     * caller's scope. A failure is logged, not thrown, because nobody is left to
     * catch it.
     */
    fun appendDetached(entry: () -> AuditEntry) {
        detachedScope.launch {
            runCatching { append(entry()) }
                .onFailure { Log.e(TAG, "Audit entry not written: ${it.javaClass.simpleName}") }
        }
    }

    fun readRecent(limit: Int = BUNDLE_TAIL_LIMIT): AuditReadResult =
        writer?.readRecent(limit) ?: AuditReadResult(emptyList(), 0)
}
