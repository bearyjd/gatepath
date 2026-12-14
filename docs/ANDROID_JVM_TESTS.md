# Android JVM test runner caveats

Android unit tests run two ways: Gradle (`./gradlew :app:test`, from
`android/`) and the no-SDK fallback, `android/run-jvm-tests.sh`. These are
the "two paths" below.

**The two paths can disagree on `android.*` values.** Under Gradle, unit tests
link the real `android.jar` stubs: `android.system.OsConstants` fields are
filled in natively and read as **0**, and stub constructors are no-ops, so a
`new ErrnoException("connect", 1).errno` is also **0**. A stub the JVM runner
generates would carry real values and hide both. So: never reference a
natively-initialised `android.*` constant from code the unit tests exercise,
and never construct an `android.*` type in a test expecting its fields to hold
what you passed. `network/ProbeErrorReason.kt` carries its own `LinuxErrno`
constants and takes an errno-reader function (production reads
`ErrnoException.errno`; tests pass their own throwable) for exactly this
reason, and there is deliberately no `OsConstants` stub in the runner.
`android.net.Network`'s android.jar stub has a package-private constructor
and a stub `equals`/`hashCode`, so tests never construct one either:
`ProcessBinding` and `IncidentTracker` are generic over the network type, and
their tests use a plain data class with real equality instead.

**`run-jvm-tests.sh` enumerates its sources by hand.** `MAIN_SOURCES` and `TEST_SOURCES` are
explicit lists, not globs — add a new SDK-free source or test file to the
matching list or this path silently skips it (`--fail-if-no-tests` only catches
an empty run, not a missing file). Gradle globs, so it will not warn you.

**Do not drop `-Xfriend-paths` from the test compile.** It makes the main output
a friend module, which is what the Kotlin Gradle plugin does for test source
sets. Without it the two paths disagree about what compiles, in both directions:
`internal` declarations become untestable, and a smart cast on a main-module
property fails with "declared in different module". Neither is a real problem
with the code. `DnsHijackProbeTest`, `ProbeContextTest` and `BindWatchdogTest`
call `internal` declarations on purpose, so removing the flag breaks the build
rather than silently re-diverging.
