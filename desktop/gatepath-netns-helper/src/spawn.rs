//! Privileged subprocess spawn into the gatepath netns (Phase 5b.7, DESK-003 C4).
//!
//! The portal WebView must run (a) inside the gatepath netns, (b) as the
//! unprivileged calling user, and (c) with `MemoryDenyWriteExecute` (W^X)
//! relaxed — WebKitGTK JITs JavaScript and needs writable+executable pages.
//!
//! ## Why a transient systemd unit (C4)
//!
//! The helper proper runs with `MemoryDenyWriteExecute=yes` so the long-lived,
//! root, D-Bus-facing process cannot be coerced into mapping W+X memory. systemd
//! enforces that with a **seccomp filter that is inherited by every descendant
//! and can never be lifted** (seccomp is one-way by design). A WebView forked
//! directly from the helper would therefore inherit the filter and its JIT would
//! crash. We cannot "drop" W^X in the child.
//!
//! The fix is to not make the WebView a *descendant* of the helper at all.
//! [`LinuxSpawner`] launches it as a **transient systemd `.service`** via
//! `systemd-run`: PID 1 forks and exec's it, so it is born a *sibling* of the
//! helper without the helper's seccomp filter, and we set
//! `MemoryDenyWriteExecute=no` on that unit alone. The relaxation is scoped to
//! the one process that needs it; the privileged helper keeps W^X.
//!
//! A transient `.service` (not a `.scope`) is required: a scope wraps a process
//! the caller already forked, so PID 1 cannot apply exec-time settings
//! (`MemoryDenyWriteExecute=`, `NetworkNamespacePath=`, user switching) to it. A
//! `.service` is forked+exec'd by PID 1, which applies the full exec context.
//!
//! ## Trust surface
//!
//! Delegating to systemd also moves the namespace entry and privilege drop out
//! of hand-rolled post-fork syscalls and into PID 1's audited exec path:
//!
//! - **Netns entry** is declarative: `NetworkNamespacePath=` *joins* the
//!   already-created `/var/run/netns/gatepath`. It never creates a new netns,
//!   so a missing netns fails the unit rather than silently isolating the child.
//! - **Privilege drop** is `--uid`/`--gid` to the caller's identity; systemd
//!   resets supplementary groups too (the old in-process `setresuid` did not).
//! - **Build-fixed exec path** ([`PORTAL_RUNNER_PATH`]) — baked into the binary
//!   at compile time (packagers may relocate it via a build-time env var, but no
//!   *runtime* or caller input reaches the command path); only the validated
//!   portal URL is passed, after `--` so it can never be mistaken for a
//!   `systemd-run` option.
//! - **Read-only filesystem** apart from a fixed list of exceptions, so the
//!   WebView cannot directly write the app's config or state
//!   ([`crate::portal_confinement`], including what that does not cover).
//! - **One controlled argument**: the portal URL, validated against [`url::Url`]
//!   (RFC 3986) — `http`/`https` only, no control bytes, length-bounded.
//! - **Fail-closed**: any error spawning `systemd-run` aborts the launch; the
//!   audit log records the failure.
//!
//! ## Test strategy
//!
//! The `systemd-run` argument vector is built by the pure [`systemd_run_args`]
//! and pinned by unit tests (the same "pin the privileged argv" approach as
//! `netns.rs`'s `phy_set_netns_args`). The actual exec — `systemd-run` joining
//! the netns, dropping privilege, and the WebKit JIT running under
//! `MemoryDenyWriteExecute=no` — requires root + a real netns and is covered by
//! the `--ignored` suite in `tests/dbus_integration.rs` / on-hardware validation
//! (BLOCKER-DESK-003). Service-level tests use [`FakeSpawner`].

use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use thiserror::Error;

/// Exec path for the portal WebView runner. The helper refuses to start if this
/// file is missing — installers must place the runner here regardless of how
/// they ship the rest of the app. Flatpak users do not get isolation; the system
/// path is set up by the distro-packaged helper, not by the Flatpak.
///
/// Overridable **at compile time only** via the `GATEPATH_PORTAL_RUNNER_PATH`
/// build env var, so packagers — and the `mac80211_hwsim` test harness, which
/// can't install into a read-only `/usr` on an immutable host — can relocate the
/// runner. This is baked into the binary at build time, never read at runtime
/// and never caller-supplied, so the spawn path still carries no caller input
/// (see the trust-surface note above).
pub const PORTAL_RUNNER_PATH: &str = match option_env!("GATEPATH_PORTAL_RUNNER_PATH") {
    Some(path) => path,
    None => "/usr/lib/gatepath/portal-webview-runner",
};

/// Default `systemd-run` binary. Resolved via the unit's pinned `PATH`
/// (`/usr/sbin:/usr/bin:/sbin:/bin`), exactly like the helper's other execs
/// (`ip`, `iw`, `wpa_supplicant`, `kill`). Overridable on [`LinuxSpawner`] for
/// integration tests that point at a stub.
pub const SYSTEMD_RUN_BINARY: &str = "systemd-run";

/// Failure modes for the privileged spawn. Each variant maps to an
/// audit-log refusal reason and a D-Bus error name in the wire protocol.
#[derive(Debug, Error)]
pub enum SpawnError {
    #[error("portal URL invalid: {0}")]
    InvalidUrl(String),
    #[error("display env invalid: {0}")]
    InvalidDisplayEnv(String),
    #[error("netns '{name}' is not present at {path:?}")]
    NetnsMissing { name: String, path: PathBuf },
    #[error("could not look up caller UID: {0}")]
    CallerUidUnavailable(String),
    #[error("launching systemd-run failed: {0}")]
    SyscallFailed(String),
}

/// Outcome of an exited child process. Delivered asynchronously via the
/// callback registered with [`Spawner::set_exit_callback`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SpawnExit {
    pub pid: u32,
    /// `Some` if the child exited normally; `None` if it was killed by a
    /// signal (in which case [`signal`] holds the signal number).
    pub exit_code: Option<i32>,
    pub signal: Option<i32>,
}

impl SpawnExit {
    #[must_use]
    pub fn is_clean(self) -> bool {
        matches!(self.exit_code, Some(0))
    }
}

/// Inputs to a single spawn. The helper assembles this from the validated
/// D-Bus request plus the caller's resolved UID.
#[derive(Debug, Clone)]
pub struct SpawnRequest {
    pub portal_url: String,
    pub netns_name: String,
    pub caller_uid: u32,
    /// Graphical-session display identifiers, forwarded from the unprivileged
    /// UI so the WebView can reach the compositor/X server. Empty = unset. Only
    /// these three are trusted-from-client (and validated); `XDG_RUNTIME_DIR`
    /// and `DBUS_SESSION_BUS_ADDRESS` are derived helper-side from `caller_uid`
    /// (see [`setenv_args`]). DESK-004.
    pub wayland_display: String,
    pub x_display: String,
    pub x_authority: String,
}

/// Privileged spawn surface. Real impl ([`LinuxSpawner`]) launches a transient
/// systemd unit; tests use [`FakeSpawner`].
pub trait Spawner: Send + Sync + 'static {
    /// Validate the request and launch the runner in a transient systemd unit
    /// joined to the netns and dropped to the caller's UID. Returns the
    /// controlling `systemd-run` PID on success.
    ///
    /// Implementations MUST:
    /// 1. Re-validate the portal URL (the trait is the privileged surface;
    ///    don't trust prior validation).
    /// 2. Fail closed if the target netns is absent.
    /// 3. Relax W^X for the child only — never for the helper.
    /// 4. Keep the child's filesystem read-only except for the exceptions in
    ///    [`crate::portal_confinement`].
    /// 5. Spawn a wait-thread that reaps the child and invokes the
    ///    exit callback, if registered.
    ///
    /// # Errors
    ///
    /// Returns the corresponding [`SpawnError`] variant on each failure
    /// mode. Caller maps to a [`crate::RefusalReason`] for the wire.
    fn spawn(&self, request: &SpawnRequest) -> Result<u32, SpawnError>;

    /// Register a callback invoked when the most recent spawned child
    /// exits. Replaces any prior callback. Set to `None` to disable.
    ///
    /// The callback runs on the spawner's wait-thread, NOT the calling
    /// thread. It must not block; orchestrators should forward the event
    /// onto a channel and process it elsewhere.
    fn set_exit_callback(&self, cb: Option<ExitCallback>);
}

pub type ExitCallback = Arc<dyn Fn(SpawnExit) + Send + Sync + 'static>;

// ── Production impl ────────────────────────────────────────────────────

use std::os::unix::process::ExitStatusExt as _;
use std::path::Path;
use std::process::Command;
use std::thread;

use crate::portal_confinement::RuntimeDirectory;

/// Production spawner. Holds the runner path and the `systemd-run` binary so
/// tests can substitute stubs; production wiring uses [`PORTAL_RUNNER_PATH`]
/// and [`SYSTEMD_RUN_BINARY`].
pub struct LinuxSpawner {
    runner_path: PathBuf,
    systemd_run_binary: PathBuf,
    exit_callback: Mutex<Option<ExitCallback>>,
}

impl LinuxSpawner {
    pub fn new(runner_path: impl Into<PathBuf>) -> Self {
        Self {
            runner_path: runner_path.into(),
            systemd_run_binary: PathBuf::from(SYSTEMD_RUN_BINARY),
            exit_callback: Mutex::new(None),
        }
    }

    /// Override the `systemd-run` binary. For integration tests that point at
    /// a stub; production uses the [`SYSTEMD_RUN_BINARY`] default.
    #[must_use]
    pub fn with_systemd_run_binary(mut self, binary: impl Into<PathBuf>) -> Self {
        self.systemd_run_binary = binary.into();
        self
    }
}

impl Spawner for LinuxSpawner {
    fn spawn(&self, request: &SpawnRequest) -> Result<u32, SpawnError> {
        validate_portal_url(&request.portal_url)?;
        validate_display_env(request)?;

        // Fail closed if the netns isn't present. `systemd-run` would also
        // fail when `NetworkNamespacePath=` can't be opened, but a clean
        // NetnsMissing here keeps the wire error precise and avoids spawning
        // systemd-run only to have the unit fail.
        let netns_path = netns_mount_path(&request.netns_name);
        if !netns_path.exists() {
            return Err(SpawnError::NetnsMissing {
                name: request.netns_name.clone(),
                path: netns_path,
            });
        }

        let runtime_directory = RuntimeDirectory::unique().map_err(|e| {
            SpawnError::SyscallFailed(format!("naming the runtime directory failed: {e}"))
        })?;
        let args = systemd_run_args(&self.runner_path, request, &runtime_directory);
        let child = Command::new(&self.systemd_run_binary)
            .args(&args)
            .spawn()
            .map_err(|e| SpawnError::SyscallFailed(format!("systemd-run spawn failed: {e}")))?;
        let pid = child.id();

        // Reap the controlling `systemd-run` on a dedicated thread and notify
        // the callback. `--wait` makes systemd-run block until the transient
        // unit exits and propagate its status, so this exit reflects the
        // WebView's outcome. (The reported PID is systemd-run's, not the
        // WebView's; teardown reaps by netns membership, not this PID.)
        let cb_holder = self.exit_callback.lock().unwrap().clone();
        thread::spawn(move || {
            let mut child = child;
            let exit = match child.wait() {
                Ok(status) => SpawnExit {
                    pid,
                    exit_code: status.code(),
                    signal: status.signal(),
                },
                Err(e) => {
                    tracing::error!(error = %e, "waiting on systemd-run failed");
                    SpawnExit {
                        pid,
                        exit_code: None,
                        signal: None,
                    }
                }
            };
            if let Some(cb) = cb_holder {
                cb(exit);
            }
        });

        Ok(pid)
    }

    fn set_exit_callback(&self, cb: Option<ExitCallback>) {
        *self.exit_callback.lock().unwrap() = cb;
    }
}

fn netns_mount_path(name: &str) -> PathBuf {
    Path::new(crate::netns::NETNS_DIR).join(name)
}

/// Build the `systemd-run` argument vector (excluding the binary itself) that
/// launches the portal WebView as a transient `.service`.
///
/// The shape is security-load-bearing and pinned by unit tests:
/// - `--wait --collect --quiet`: block until the unit exits and propagate its
///   status (so the wait-thread can deliver a [`SpawnExit`]); garbage-collect
///   the unit even on failure so repeated launches don't accumulate dead units;
///   suppress systemd-run's own chatter.
/// - `--property=Type=exec`: the unit counts as started only once `execve()`
///   succeeds, so exec-time failures (missing runner, denied W^X, netns-join
///   failure) surface as a clean non-zero `--wait` result instead of a
///   spurious success.
/// - `--property=MemoryDenyWriteExecute=no`: relax W^X for the JIT — this child
///   only. The helper proper keeps `MemoryDenyWriteExecute=yes`.
/// - `--property=NetworkNamespacePath=…`: **join** the existing gatepath netns;
///   never create a new one.
/// - `--property=ProtectSystem=…` and the rest of
///   [`crate::portal_confinement::property_args`]: read-only filesystem with a
///   fixed list of exceptions.
/// - `--uid` (only): drop to the caller's identity. systemd resolves the
///   caller's *real* primary group from the user database and resets
///   supplementary groups via `initgroups(3)`. We deliberately do NOT pass
///   `--gid`: forcing `GID==UID` is wrong on non-user-private-group setups and
///   fails hard if that GID doesn't exist.
/// - `--setenv=KEY=VAL` (see [`setenv_args`]): the graphical-session env the
///   WebView needs to reach the display. Each is one `Command::args` token, so
///   a value can never escape into a `systemd-run` option (no shell).
/// - `--`: terminate option parsing so the runner path and the (validated)
///   portal URL can never be interpreted as `systemd-run` options.
fn systemd_run_args(
    runner_path: &Path,
    request: &SpawnRequest,
    runtime_directory: &RuntimeDirectory,
) -> Vec<String> {
    let netns_path = netns_mount_path(&request.netns_name);
    let mut args = vec![
        "--wait".to_string(),
        "--collect".to_string(),
        "--quiet".to_string(),
        "--property=Type=exec".to_string(),
        "--property=MemoryDenyWriteExecute=no".to_string(),
        format!("--property=NetworkNamespacePath={}", netns_path.display()),
        // NetworkNamespacePath= joins the NETWORK namespace and nothing else.
        // Unlike `ip netns exec`, systemd does no mount-namespace work, so the
        // child would otherwise read the HOST's /etc/resolv.conf — typically
        // `nameserver 127.0.0.53`, which inside the netns resolves to that
        // namespace's own loopback with nothing listening. Every DNS query
        // then fails, and a captive portal reachable only by hostname (most
        // commercial vendors: the splash redirects to n143.network-auth.com or
        // similar) never loads. Bind the per-netns resolver the DHCP lease
        // populated over /etc/resolv.conf so the child resolves through the
        // captive gateway. See #142.
        format!(
            "--property=BindReadOnlyPaths={}:/etc/resolv.conf",
            crate::netns::netns_resolv_conf_path(&request.netns_name).display()
        ),
    ];
    args.extend(crate::portal_confinement::property_args(
        request.caller_uid,
        runtime_directory,
    ));
    args.push(format!("--uid={}", request.caller_uid));
    args.extend(setenv_args(request, runtime_directory));
    args.push("--".to_string());
    args.push(runner_path.to_string_lossy().into_owned());
    args.push(request.portal_url.clone());
    args
}

/// Build the `--setenv=KEY=VAL` tokens for the WebView's graphical-session env.
///
/// Three sources, by trust:
/// - **Generated** by the helper: `XDG_CACHE_HOME`, the unit's private runtime directory (see
///   [`crate::portal_confinement::cache_env_arg`]). Always emitted.
/// - **Derived** from the SO_PEERCRED-authenticated `caller_uid` (never trusted
///   from the client, because they point WebKit's IPC at a socket):
///   `XDG_RUNTIME_DIR=/run/user/<uid>` and
///   `DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/<uid>/bus`. Always emitted.
/// - **From the client**, validated and only when non-empty: `WAYLAND_DISPLAY`,
///   `DISPLAY`, `XAUTHORITY`. These are ephemeral session state that can't be
///   derived; they're interpreted only by the unprivileged child, so a bad
///   value harms only the caller's own session.
///
/// `GDK_BACKEND` is intentionally NOT set — GDK auto-selects Wayland (if
/// `WAYLAND_DISPLAY` is set and reachable) else X11.
fn setenv_args(request: &SpawnRequest, runtime_directory: &RuntimeDirectory) -> Vec<String> {
    let uid = request.caller_uid;
    let mut args = vec![
        format!("--setenv=XDG_RUNTIME_DIR=/run/user/{uid}"),
        format!("--setenv=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus"),
        crate::portal_confinement::cache_env_arg(runtime_directory),
    ];
    if !request.wayland_display.is_empty() {
        args.push(format!(
            "--setenv=WAYLAND_DISPLAY={}",
            request.wayland_display
        ));
    }
    if !request.x_display.is_empty() {
        args.push(format!("--setenv=DISPLAY={}", request.x_display));
    }
    if !request.x_authority.is_empty() {
        args.push(format!("--setenv=XAUTHORITY={}", request.x_authority));
    }
    args
}

/// Max length for any client-supplied display-env value. Nothing legitimate is
/// longer; a bound caps the argv the helper hands to `systemd-run`.
const MAX_DISPLAY_ENV_LEN: usize = 256;

/// Validate all three client-supplied display values on the [`SpawnRequest`].
/// Empty values are allowed (= unset) and skipped.
fn validate_display_env(request: &SpawnRequest) -> Result<(), SpawnError> {
    validate_wayland_display(&request.wayland_display)?;
    validate_display(&request.x_display)?;
    validate_xauthority(&request.x_authority)
}

/// Shared boundary checks: length, no control/NUL bytes, charset allowlist.
/// Whitespace is rejected implicitly — space is not in any allowlist. The
/// length bound is in bytes; every caller's allowlist is ASCII-only, so a
/// multi-byte char is rejected at the charset step and byte-vs-char length can
/// never diverge surprisingly. (Keep allowlists ASCII if you touch this.)
fn check_display_value(
    key: &str,
    raw: &str,
    allowed: impl Fn(char) -> bool,
) -> Result<(), SpawnError> {
    if raw.len() > MAX_DISPLAY_ENV_LEN {
        return Err(SpawnError::InvalidDisplayEnv(format!(
            "{key} exceeds {MAX_DISPLAY_ENV_LEN} bytes"
        )));
    }
    if let Some(bad) = raw.bytes().find(|&b| b < 0x20 || b == 0x7F) {
        return Err(SpawnError::InvalidDisplayEnv(format!(
            "{key} contains control byte 0x{bad:02X}"
        )));
    }
    if let Some(c) = raw.chars().find(|&c| !allowed(c)) {
        return Err(SpawnError::InvalidDisplayEnv(format!(
            "{key} contains disallowed character {c:?}"
        )));
    }
    Ok(())
}

/// `WAYLAND_DISPLAY`: a socket name (`wayland-0`) or an absolute path
/// (`/run/user/1000/wayland-0`), so `/` is allowed.
pub fn validate_wayland_display(raw: &str) -> Result<(), SpawnError> {
    if raw.is_empty() {
        return Ok(());
    }
    check_display_value("WAYLAND_DISPLAY", raw, |c| {
        c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-' | '/')
    })
}

/// `DISPLAY`: `:0`, `:0.0`, or `host:0`. Must contain a `:`.
pub fn validate_display(raw: &str) -> Result<(), SpawnError> {
    if raw.is_empty() {
        return Ok(());
    }
    check_display_value("DISPLAY", raw, |c| {
        c.is_ascii_alphanumeric() || matches!(c, '.' | ':' | '_' | '-')
    })?;
    if !raw.contains(':') {
        return Err(SpawnError::InvalidDisplayEnv(
            "DISPLAY must contain ':'".into(),
        ));
    }
    Ok(())
}

/// `XAUTHORITY`: an absolute path to the caller's X cookie file.
pub fn validate_xauthority(raw: &str) -> Result<(), SpawnError> {
    if raw.is_empty() {
        return Ok(());
    }
    if !raw.starts_with('/') {
        return Err(SpawnError::InvalidDisplayEnv(
            "XAUTHORITY must be an absolute path".into(),
        ));
    }
    // Reject `..` segments: defense in depth. The root helper never opens this
    // path (only the unprivileged child does, as the caller), so traversal
    // grants no privilege — but a normalized, traversal-free path is the
    // least-astonishing thing to hand to a child.
    if raw.split('/').any(|seg| seg == "..") {
        return Err(SpawnError::InvalidDisplayEnv(
            "XAUTHORITY must not contain '..' segments".into(),
        ));
    }
    check_display_value("XAUTHORITY", raw, |c| {
        c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-' | '/')
    })
}

/// Validate a portal URL the helper is about to pass to the runner.
///
/// Constraints:
/// - Parses as RFC 3986 via [`url::Url`].
/// - Scheme is `http` or `https` (only). Captive portals never use
///   anything else; rejecting other schemes closes a class of attacks.
/// - No control bytes (`< 0x20` or `== 0x7F`). `url` accepts these in
///   percent-encoded form already; this catches raw bytes that snuck in.
/// - Length bounded to 4096 bytes; nothing legitimate is longer.
pub fn validate_portal_url(raw: &str) -> Result<(), SpawnError> {
    if raw.len() > 4096 {
        return Err(SpawnError::InvalidUrl("exceeds 4096 bytes".into()));
    }
    if let Some(bad) = raw.bytes().find(|&b| b < 0x20 || b == 0x7F) {
        return Err(SpawnError::InvalidUrl(format!(
            "contains control byte 0x{bad:02X}"
        )));
    }
    let url =
        url::Url::parse(raw).map_err(|e| SpawnError::InvalidUrl(format!("parse failed: {e}")))?;
    match url.scheme() {
        "http" | "https" => Ok(()),
        other => Err(SpawnError::InvalidUrl(format!(
            "scheme '{other}' not allowed"
        ))),
    }
}

#[cfg(test)]
mod validator_proptests {
    //! Property tests for the spawn-boundary validators (ROADMAP P1.2): the
    //! portal URL and the DESK-004 display-env values. All run on arbitrary,
    //! attacker-controlled input. Invariants: "never panics" and "anything
    //! accepted is provably safe" — http(s) only, no control bytes, and the
    //! per-value charset/shape constraints upheld.
    use super::*;
    use proptest::prelude::*;

    /// Arbitrary UTF-8 strings, incl. control bytes and non-ASCII.
    fn arb_string() -> impl Strategy<Value = String> {
        proptest::collection::vec(any::<u8>(), 0..300)
            .prop_map(|b| String::from_utf8_lossy(&b).into_owned())
    }

    /// Wild bytes mixed with plausible URLs (http(s) + disallowed schemes), so
    /// the accept path fires — pure random bytes essentially never parse as a
    /// URL, which would make "accepted ⇒ http(s)" vacuously green.
    fn arb_url() -> impl Strategy<Value = String> {
        prop_oneof![
            arb_string(),
            "https?://[a-z0-9]{1,20}\\.[a-z]{2,4}(/[a-z0-9._-]{0,30})?",
            "(file|ftp|data|javascript|ws|gopher)://[a-z0-9/._-]{1,20}",
        ]
    }

    /// Wild bytes mixed with plausible display-env values (socket names, `:0`
    /// displays, absolute paths, and space-bearing strings that must reject),
    /// so the accept paths of all three display validators actually fire.
    fn arb_display_value() -> impl Strategy<Value = String> {
        prop_oneof![
            arb_string(),
            "[A-Za-z0-9._:/ -]{0,24}",
            "[A-Za-z0-9._-]{0,12}:[0-9.]{0,4}",
            "/[A-Za-z0-9._/-]{0,24}",
        ]
    }

    fn has_control_byte(s: &str) -> bool {
        s.bytes().any(|b| b < 0x20 || b == 0x7F)
    }

    proptest! {
        // ── validate_portal_url ──────────────────────────────────────────
        #[test]
        fn url_never_panics(s in arb_url()) {
            let _ = validate_portal_url(&s);
        }

        /// Anything accepted is bounded, control-byte-free, parses, and is
        /// http/https only — the scheme allowlist is the key boundary.
        #[test]
        fn url_accepted_is_http_or_https_and_clean(s in arb_url()) {
            if validate_portal_url(&s).is_ok() {
                prop_assert!(s.len() <= 4096);
                prop_assert!(!has_control_byte(&s));
                let parsed = url::Url::parse(&s);
                prop_assert!(parsed.is_ok());
                if let Ok(u) = parsed {
                    prop_assert!(
                        matches!(u.scheme(), "http" | "https"),
                        "accepted non-http(s) scheme: {:?}",
                        u.scheme()
                    );
                }
            }
        }

        #[test]
        fn url_non_http_scheme_rejected(
            scheme in "(file|ftp|data|javascript|mailto|chrome|gopher|ws|wss)",
            rest in "[a-z0-9/._-]{1,30}",
        ) {
            let raw = format!("{scheme}://{rest}");
            prop_assert!(
                validate_portal_url(&raw).is_err(),
                "accepted disallowed scheme: {raw:?}"
            );
        }

        #[test]
        fn url_with_control_byte_rejected(
            host in "[a-z]{1,10}\\.[a-z]{2,3}",
            ctl in 0u8..0x20,
            tail in "[a-z0-9/]{0,10}",
        ) {
            let raw = format!("http://{host}{}{tail}", ctl as char);
            prop_assert!(
                validate_portal_url(&raw).is_err(),
                "accepted URL with control byte 0x{ctl:02X}: {raw:?}"
            );
        }

        #[test]
        fn wellformed_http_url_accepted(
            s in "https?://[a-z0-9]{1,20}\\.[a-z]{2,4}(/[a-z0-9._-]{0,30})?",
        ) {
            prop_assert!(
                validate_portal_url(&s).is_ok(),
                "rejected a well-formed URL: {s:?}"
            );
        }

        // ── validate_wayland_display ─────────────────────────────────────
        #[test]
        fn wayland_never_panics(s in arb_display_value()) {
            let _ = validate_wayland_display(&s);
        }

        #[test]
        fn wayland_accepted_is_clean(s in arb_display_value()) {
            if validate_wayland_display(&s).is_ok() {
                prop_assert!(
                    s.is_empty()
                        || (s.len() <= MAX_DISPLAY_ENV_LEN
                            && !has_control_byte(&s)
                            && s.chars().all(|c| c.is_ascii_alphanumeric()
                                || matches!(c, '.' | '_' | '-' | '/')))
                );
            }
        }

        // ── validate_display ─────────────────────────────────────────────
        #[test]
        fn display_never_panics(s in arb_display_value()) {
            let _ = validate_display(&s);
        }

        #[test]
        fn display_accepted_is_clean_and_has_colon(s in arb_display_value()) {
            if validate_display(&s).is_ok() {
                prop_assert!(
                    s.is_empty()
                        || (s.contains(':')
                            && s.len() <= MAX_DISPLAY_ENV_LEN
                            && !has_control_byte(&s)
                            && s.chars().all(|c| c.is_ascii_alphanumeric()
                                || matches!(c, '.' | ':' | '_' | '-')))
                );
            }
        }

        #[test]
        fn display_without_colon_rejected(s in "[a-zA-Z0-9._-]{1,20}") {
            prop_assert!(
                validate_display(&s).is_err(),
                "accepted DISPLAY without ':': {s:?}"
            );
        }

        // ── validate_xauthority ──────────────────────────────────────────
        #[test]
        fn xauthority_never_panics(s in arb_display_value()) {
            let _ = validate_xauthority(&s);
        }

        #[test]
        fn xauthority_accepted_is_safe(s in arb_display_value()) {
            if validate_xauthority(&s).is_ok() {
                prop_assert!(
                    s.is_empty()
                        || (s.starts_with('/')
                            && !s.split('/').any(|seg| seg == "..")
                            && s.len() <= MAX_DISPLAY_ENV_LEN
                            && !has_control_byte(&s)
                            && s.chars().all(|c| c.is_ascii_alphanumeric()
                                || matches!(c, '.' | '_' | '-' | '/')))
                );
            }
        }

        #[test]
        fn xauthority_dotdot_segment_rejected(
            head in "/[a-z]{1,8}",
            tail in "[a-z]{0,8}",
        ) {
            let raw = format!("{head}/../{tail}");
            prop_assert!(
                validate_xauthority(&raw).is_err(),
                "accepted XAUTHORITY with '..' segment: {raw:?}"
            );
        }

        #[test]
        fn xauthority_relative_path_rejected(
            s in "[a-zA-Z0-9._-][a-zA-Z0-9._/-]{0,20}",
        ) {
            prop_assert!(
                validate_xauthority(&s).is_err(),
                "accepted a relative XAUTHORITY: {s:?}"
            );
        }
    }
}

// ── Fake impl for tests ────────────────────────────────────────────────

#[cfg(test)]
pub struct FakeSpawner {
    inner: Arc<Mutex<FakeInner>>,
}

#[cfg(test)]
struct FakeInner {
    /// Every request that came through `spawn`, in order.
    requests: Vec<SpawnRequest>,
    /// Next PID to hand out. Starts at 10_000 so it doesn't collide with
    /// real PIDs in any plausible test env.
    next_pid: u32,
    /// Names that should fail at spawn-time with a SyscallFailed error.
    /// Used to drive the failure path.
    fail_for_url: Option<String>,
    /// Most recent registered exit callback. Tests fire it via
    /// [`FakeSpawner::fire_exit`].
    exit_callback: Option<ExitCallback>,
}

#[cfg(test)]
impl FakeSpawner {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(Mutex::new(FakeInner {
                requests: Vec::new(),
                next_pid: 10_000,
                fail_for_url: None,
                exit_callback: None,
            })),
        }
    }

    pub fn requests(&self) -> Vec<SpawnRequest> {
        self.inner.lock().unwrap().requests.clone()
    }

    pub fn fail_for_url(&self, url: &str) {
        self.inner.lock().unwrap().fail_for_url = Some(url.to_string());
    }

    /// Invoke the registered exit callback synchronously. Mirrors what the
    /// real spawner's wait-thread would do.
    pub fn fire_exit(&self, exit: SpawnExit) {
        let cb = self.inner.lock().unwrap().exit_callback.clone();
        if let Some(cb) = cb {
            cb(exit);
        }
    }
}

#[cfg(test)]
impl Default for FakeSpawner {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
impl Spawner for FakeSpawner {
    fn spawn(&self, request: &SpawnRequest) -> Result<u32, SpawnError> {
        validate_portal_url(&request.portal_url)?;
        validate_display_env(request)?;
        let mut inner = self.inner.lock().unwrap();
        if let Some(target) = &inner.fail_for_url
            && target == &request.portal_url
        {
            return Err(SpawnError::SyscallFailed("fake forced".into()));
        }
        let pid = inner.next_pid;
        inner.next_pid += 1;
        inner.requests.push(request.clone());
        Ok(pid)
    }

    fn set_exit_callback(&self, cb: Option<ExitCallback>) {
        self.inner.lock().unwrap().exit_callback = cb;
    }
}

/// Lets tests pass an `Arc<FakeSpawner>` as the service's spawner while
/// keeping a separate handle for assertions. Service stores
/// `Box<dyn Spawner>`; both `LinuxSpawner` and `Arc<FakeSpawner>` satisfy
/// it.
impl<T: Spawner> Spawner for Arc<T> {
    fn spawn(&self, request: &SpawnRequest) -> Result<u32, SpawnError> {
        T::spawn(self, request)
    }
    fn set_exit_callback(&self, cb: Option<ExitCallback>) {
        T::set_exit_callback(self, cb);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn req(url: &str) -> SpawnRequest {
        SpawnRequest {
            portal_url: url.into(),
            netns_name: "gatepath".into(),
            caller_uid: 1000,
            wayland_display: String::new(),
            x_display: String::new(),
            x_authority: String::new(),
        }
    }

    // ── URL validation ──────────────────────────────────────────────────

    #[test]
    fn http_url_validates() {
        assert!(validate_portal_url("http://captive.example/login").is_ok());
    }

    #[test]
    fn https_url_validates() {
        assert!(validate_portal_url("https://captive.example/login").is_ok());
    }

    #[test]
    fn ip_literal_with_port_validates() {
        assert!(validate_portal_url("http://192.0.2.1:8080/captive").is_ok());
    }

    #[test]
    fn file_scheme_rejected() {
        let err = validate_portal_url("file:///etc/passwd").unwrap_err();
        assert!(matches!(err, SpawnError::InvalidUrl(_)));
    }

    #[test]
    fn javascript_scheme_rejected() {
        let err = validate_portal_url("javascript:alert(1)").unwrap_err();
        assert!(matches!(err, SpawnError::InvalidUrl(_)));
    }

    #[test]
    fn embedded_newline_rejected() {
        let err = validate_portal_url("http://example.com/\npath").unwrap_err();
        assert!(matches!(err, SpawnError::InvalidUrl(_)));
    }

    #[test]
    fn embedded_null_byte_rejected() {
        let err = validate_portal_url("http://example.com/\0path").unwrap_err();
        assert!(matches!(err, SpawnError::InvalidUrl(_)));
    }

    #[test]
    fn oversized_url_rejected() {
        let huge = format!("http://example.com/{}", "a".repeat(5000));
        let err = validate_portal_url(&huge).unwrap_err();
        assert!(matches!(err, SpawnError::InvalidUrl(_)));
    }

    #[test]
    fn malformed_url_rejected() {
        let err = validate_portal_url("not a url").unwrap_err();
        assert!(matches!(err, SpawnError::InvalidUrl(_)));
    }

    // ── systemd-run argv (C4): pin the privileged command shape ──────────

    fn args_for(runner: &Path, request: &SpawnRequest) -> Vec<String> {
        systemd_run_args(runner, request, &RuntimeDirectory::fixed_for_test())
    }

    #[test]
    fn systemd_run_args_pins_transient_service_shape() {
        let runner = Path::new("/usr/lib/gatepath/portal-webview-runner");
        let args = args_for(runner, &req("http://captive.example/login"));
        assert_eq!(
            args,
            vec![
                "--wait".to_string(),
                "--collect".to_string(),
                "--quiet".to_string(),
                "--property=Type=exec".to_string(),
                "--property=MemoryDenyWriteExecute=no".to_string(),
                "--property=NetworkNamespacePath=/var/run/netns/gatepath".to_string(),
                "--property=BindReadOnlyPaths=/etc/netns/gatepath/resolv.conf:/etc/resolv.conf"
                    .to_string(),
                "--property=ProtectSystem=strict".to_string(),
                "--property=ProtectHome=read-only".to_string(),
                "--property=ReadWritePaths=-/run/user/1000".to_string(),
                "--property=ReadWritePaths=/tmp".to_string(),
                "--property=RuntimeDirectory=gatepath-portal-test".to_string(),
                "--property=RuntimeDirectoryMode=0700".to_string(),
                "--uid=1000".to_string(),
                "--setenv=XDG_RUNTIME_DIR=/run/user/1000".to_string(),
                "--setenv=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus".to_string(),
                "--setenv=XDG_CACHE_HOME=/run/gatepath-portal-test".to_string(),
                "--".to_string(),
                "/usr/lib/gatepath/portal-webview-runner".to_string(),
                "http://captive.example/login".to_string(),
            ]
        );
    }

    #[test]
    fn systemd_run_args_binds_the_netns_resolver_over_etc_resolv_conf() {
        // Issue #142: NetworkNamespacePath= joins the NETWORK namespace only.
        // Unlike `ip netns exec` it does no mount-namespace work, so without
        // this the child reads the HOST's /etc/resolv.conf — typically
        // `nameserver 127.0.0.53`, which inside the netns is that namespace's
        // own loopback with nothing listening. DNS then fails for every
        // hostname, so any captive portal not reachable by bare IP cannot load.
        let runner = Path::new(PORTAL_RUNNER_PATH);
        let args = args_for(runner, &req("http://captive.example/login"));
        assert!(
            args.iter().any(|a| a
                == "--property=BindReadOnlyPaths=/etc/netns/gatepath/resolv.conf:/etc/resolv.conf"),
            "{args:?}"
        );
    }

    #[test]
    fn systemd_run_resolver_bind_follows_the_netns_name() {
        // The bind source must track the namespace, not be hardcoded, or a
        // differently-named netns silently gets the host resolver back.
        let mut request = req("http://captive.example/login");
        request.netns_name = "gatepath-alt".into();
        let args = args_for(Path::new(PORTAL_RUNNER_PATH), &request);
        assert!(
            args.iter().any(|a| a
                == "--property=BindReadOnlyPaths=/etc/netns/gatepath-alt/resolv.conf:/etc/resolv.conf"),
            "{args:?}"
        );
    }

    #[test]
    fn systemd_run_args_relaxes_mdwe_for_child_only() {
        // The W^X relaxation must be expressed as a per-unit property — never
        // a global flag — so it cannot leak to the helper proper.
        let runner = Path::new(PORTAL_RUNNER_PATH);
        let args = args_for(runner, &req("https://captive.example/"));
        assert!(
            args.iter()
                .any(|a| a == "--property=MemoryDenyWriteExecute=no")
        );
    }

    #[test]
    fn systemd_run_args_joins_named_netns_not_a_new_one() {
        // `NetworkNamespacePath=` JOINS the existing netns. `PrivateNetwork=`
        // would create a fresh, empty one — that must never appear.
        let runner = Path::new(PORTAL_RUNNER_PATH);
        let args = args_for(runner, &req("http://captive.example/"));
        assert!(
            args.iter()
                .any(|a| a == "--property=NetworkNamespacePath=/var/run/netns/gatepath")
        );
        assert!(!args.iter().any(|a| a.contains("PrivateNetwork")));
    }

    #[test]
    fn systemd_run_args_drops_to_caller_identity() {
        let runner = Path::new(PORTAL_RUNNER_PATH);
        let mut r = req("http://captive.example/");
        r.caller_uid = 1234;
        let args = args_for(runner, &r);
        assert!(args.iter().any(|a| a == "--uid=1234"));
        // No explicit `--gid`: systemd derives the caller's real primary group
        // from the user database rather than forcing GID==UID.
        assert!(!args.iter().any(|a| a.starts_with("--gid")));
        // The derived env is built from the request UID, never the client.
        assert!(
            args.iter()
                .any(|a| a == "--setenv=XDG_RUNTIME_DIR=/run/user/1234")
        );
        assert!(
            args.iter()
                .any(|a| a == "--setenv=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1234/bus")
        );
    }

    fn pos(args: &[String], needle: &str) -> usize {
        args.iter()
            .position(|a| a == needle)
            .unwrap_or_else(|| panic!("missing {needle:?} in {args:?}"))
    }

    #[test]
    fn systemd_run_args_confines_the_filesystem_before_the_command() {
        // After `--` these would be arguments to the runner, not properties.
        let runner = Path::new(PORTAL_RUNNER_PATH);
        let args = args_for(runner, &req("http://captive.example/"));
        let dashdash = pos(&args, "--");
        let runtime = RuntimeDirectory::fixed_for_test();
        for property in crate::portal_confinement::property_args(1000, &runtime) {
            assert!(pos(&args, &property) < dashdash, "{property} after `--`");
        }
        assert!(pos(&args, &crate::portal_confinement::cache_env_arg(&runtime)) < dashdash);
    }

    #[test]
    fn systemd_run_args_writable_exceptions_ignore_client_input() {
        // Client-supplied paths must never widen what the WebView may write.
        let runner = Path::new(PORTAL_RUNNER_PATH);
        let mut r = req("http://captive.example/");
        r.caller_uid = 1234;
        r.wayland_display = "/home/u/.config/wayland-0".into();
        r.x_authority = "/home/u/.local/state/gatepath".into();
        let args = args_for(runner, &r);
        let writable: Vec<_> = args
            .iter()
            .filter(|a| a.starts_with("--property=ReadWritePaths="))
            .collect();
        assert_eq!(
            writable,
            [
                "--property=ReadWritePaths=-/run/user/1234",
                "--property=ReadWritePaths=/tmp"
            ]
        );
    }

    #[test]
    fn systemd_run_args_emits_validated_display_vars_when_present() {
        let runner = Path::new(PORTAL_RUNNER_PATH);
        let mut r = req("http://captive.example/");
        r.wayland_display = "wayland-0".into();
        r.x_display = ":0".into();
        r.x_authority = "/home/u/.Xauthority".into();
        let args = args_for(runner, &r);

        // All three appear, AFTER the derived vars and BEFORE the `--` terminator.
        let dbus = pos(
            &args,
            "--setenv=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus",
        );
        let wl = pos(&args, "--setenv=WAYLAND_DISPLAY=wayland-0");
        let disp = pos(&args, "--setenv=DISPLAY=:0");
        let xauth = pos(&args, "--setenv=XAUTHORITY=/home/u/.Xauthority");
        let dashdash = pos(&args, "--");
        assert!(dbus < wl);
        assert!(wl < dashdash && disp < dashdash && xauth < dashdash);
    }

    #[test]
    fn systemd_run_args_omits_empty_display_vars() {
        let runner = Path::new(PORTAL_RUNNER_PATH);
        let args = args_for(runner, &req("http://captive.example/"));
        // Derived vars always present; client display vars omitted when empty.
        assert!(
            args.iter()
                .any(|a| a.starts_with("--setenv=XDG_RUNTIME_DIR="))
        );
        assert!(!args.iter().any(|a| a.contains("WAYLAND_DISPLAY")));
        assert!(
            !args
                .iter()
                .any(|a| a.contains("=DISPLAY=") || a.contains("--setenv=DISPLAY"))
        );
        assert!(!args.iter().any(|a| a.contains("XAUTHORITY")));
    }

    #[test]
    fn systemd_run_args_absolute_wayland_path_is_one_token() {
        // An absolute-path WAYLAND_DISPLAY is valid (used verbatim as the socket
        // path) and must land as exactly one argv token — no option escape.
        let runner = Path::new(PORTAL_RUNNER_PATH);
        let mut r = req("http://captive.example/");
        r.wayland_display = "/run/user/1000/wayland-0".into();
        assert!(validate_wayland_display(&r.wayland_display).is_ok());
        let args = args_for(runner, &r);
        assert!(
            args.iter()
                .any(|a| a == "--setenv=WAYLAND_DISPLAY=/run/user/1000/wayland-0")
        );
    }

    // ── display-env validators ──────────────────────────────────────────

    #[test]
    fn empty_display_values_are_allowed() {
        assert!(validate_wayland_display("").is_ok());
        assert!(validate_display("").is_ok());
        assert!(validate_xauthority("").is_ok());
    }

    #[test]
    fn valid_display_values_pass() {
        assert!(validate_wayland_display("wayland-0").is_ok());
        assert!(validate_wayland_display("/run/user/1000/wayland-1").is_ok());
        assert!(validate_display(":0").is_ok());
        assert!(validate_display(":0.0").is_ok());
        assert!(validate_display("somehost:0").is_ok());
        assert!(validate_xauthority("/home/u/.Xauthority").is_ok());
    }

    #[test]
    fn display_without_colon_is_rejected() {
        assert!(matches!(
            validate_display("0").unwrap_err(),
            SpawnError::InvalidDisplayEnv(_)
        ));
    }

    #[test]
    fn relative_xauthority_is_rejected() {
        assert!(matches!(
            validate_xauthority(".Xauthority").unwrap_err(),
            SpawnError::InvalidDisplayEnv(_)
        ));
    }

    #[test]
    fn xauthority_with_dotdot_segment_is_rejected() {
        assert!(matches!(
            validate_xauthority("/home/u/../../etc/shadow").unwrap_err(),
            SpawnError::InvalidDisplayEnv(_)
        ));
        // A filename that merely contains dots is fine — only a `..` *segment*
        // is rejected.
        assert!(validate_xauthority("/run/user/1000/..mit.cookie").is_ok());
    }

    #[test]
    fn display_value_at_exactly_max_length_is_accepted() {
        // Pins the boundary so a `>` → `>=` regression in the length check is
        // caught. `/` + (MAX-1) chars == MAX bytes, all in the XAUTHORITY charset.
        let at_max = "/".to_string() + &"a".repeat(MAX_DISPLAY_ENV_LEN - 1);
        assert_eq!(at_max.len(), MAX_DISPLAY_ENV_LEN);
        assert!(validate_xauthority(&at_max).is_ok());
    }

    #[test]
    fn display_env_with_space_or_control_byte_is_rejected() {
        assert!(matches!(
            validate_wayland_display("wayland 0").unwrap_err(),
            SpawnError::InvalidDisplayEnv(_)
        ));
        assert!(matches!(
            validate_wayland_display("wayland-0\n").unwrap_err(),
            SpawnError::InvalidDisplayEnv(_)
        ));
        assert!(matches!(
            validate_display(":0;rm -rf").unwrap_err(),
            SpawnError::InvalidDisplayEnv(_)
        ));
    }

    #[test]
    fn oversized_display_value_is_rejected() {
        let huge = "/".to_string() + &"a".repeat(MAX_DISPLAY_ENV_LEN);
        assert!(matches!(
            validate_xauthority(&huge).unwrap_err(),
            SpawnError::InvalidDisplayEnv(_)
        ));
    }

    #[test]
    fn spawn_rejects_invalid_display_env() {
        let s = FakeSpawner::new();
        let mut r = req("http://captive.example/");
        r.x_display = "no-colon".into();
        assert!(matches!(
            s.spawn(&r).unwrap_err(),
            SpawnError::InvalidDisplayEnv(_)
        ));
        assert_eq!(s.requests().len(), 0);
    }

    #[test]
    fn systemd_run_args_terminates_options_before_command() {
        // The `--` guard means a portal URL shaped like an option (already
        // rejected by validate_portal_url, but defence in depth) cannot be
        // parsed as a systemd-run flag.
        let runner = Path::new(PORTAL_RUNNER_PATH);
        let args = args_for(runner, &req("http://captive.example/x"));
        let dashdash = args.iter().position(|a| a == "--").expect("`--` present");
        let runner_pos = args
            .iter()
            .position(|a| a == PORTAL_RUNNER_PATH)
            .expect("runner present");
        let url_pos = args
            .iter()
            .position(|a| a == "http://captive.example/x")
            .expect("url present");
        assert!(dashdash < runner_pos);
        assert!(runner_pos < url_pos);
    }

    #[test]
    fn each_spawn_gets_its_own_runtime_directory() {
        // systemd deletes a RuntimeDirectory= when any unit naming it stops, so
        // a shared name lets one portal window delete another's caches.
        let dir = std::env::temp_dir().join(format!("gatepath-spawn-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let stub = dir.join("systemd-run");
        // Written by a child: if this process held it open for writing, another
        // test's concurrent fork could make the exec below fail with ETXTBSY.
        let written = Command::new("sh")
            .args([
                "-c",
                r#"cat > "$1" <<'EOF' && chmod +x "$1"
#!/bin/sh
printf '%s\n' "$@" > "$0.$$"
EOF"#,
                "sh",
            ])
            .arg(&stub)
            .status()
            .unwrap();
        assert!(written.success());

        let spawner = LinuxSpawner::new(PORTAL_RUNNER_PATH).with_systemd_run_binary(&stub);
        let (tx, rx) = std::sync::mpsc::channel();
        spawner.set_exit_callback(Some(Arc::new(move |exit| {
            let _ = tx.send(exit);
        })));
        let mut request = req("http://captive.example/");
        // Joining an absolute path replaces the netns directory, so the
        // "netns exists" check passes without root.
        request.netns_name = dir.to_string_lossy().into_owned();

        let mut names = Vec::new();
        for _ in 0..2 {
            let pid = spawner.spawn(&request).unwrap();
            let exit = rx.recv_timeout(std::time::Duration::from_secs(60)).unwrap();
            assert!(exit.is_clean(), "{exit:?}");
            let argv = std::fs::read_to_string(dir.join(format!("systemd-run.{pid}"))).unwrap();
            let value = |prefix: &str| {
                let found: Vec<_> = argv
                    .lines()
                    .filter_map(|l| l.strip_prefix(prefix))
                    .collect();
                assert_eq!(found.len(), 1, "{prefix} in {argv}");
                found[0].to_string()
            };
            let name = value("--property=RuntimeDirectory=");
            assert_eq!(value("--setenv=XDG_CACHE_HOME="), format!("/run/{name}"));
            names.push(name);
        }
        std::fs::remove_dir_all(&dir).unwrap();
        assert_ne!(names[0], names[1]);
    }

    // ── FakeSpawner behaviour ───────────────────────────────────────────

    #[test]
    fn fake_records_request_and_returns_unique_pid() {
        let s = FakeSpawner::new();
        let pid1 = s.spawn(&req("http://example.com/")).unwrap();
        let pid2 = s.spawn(&req("https://example.com/")).unwrap();
        assert_ne!(pid1, pid2);
        assert_eq!(s.requests().len(), 2);
        assert_eq!(s.requests()[0].portal_url, "http://example.com/");
    }

    #[test]
    fn fake_propagates_url_validation_failure() {
        let s = FakeSpawner::new();
        let err = s.spawn(&req("file:///etc/passwd")).unwrap_err();
        assert!(matches!(err, SpawnError::InvalidUrl(_)));
        assert_eq!(s.requests().len(), 0);
    }

    #[test]
    fn fake_can_force_syscall_failure() {
        let s = FakeSpawner::new();
        s.fail_for_url("http://bad.example/");
        let err = s.spawn(&req("http://bad.example/")).unwrap_err();
        assert!(matches!(err, SpawnError::SyscallFailed(_)));
    }

    #[test]
    fn fake_fires_exit_callback() {
        use std::sync::atomic::{AtomicU32, Ordering};
        let s = FakeSpawner::new();
        let pid = s.spawn(&req("http://example.com/")).unwrap();
        let observed_pid = Arc::new(AtomicU32::new(0));
        let observed_pid_clone = Arc::clone(&observed_pid);
        s.set_exit_callback(Some(Arc::new(move |exit: SpawnExit| {
            observed_pid_clone.store(exit.pid, Ordering::SeqCst);
        })));
        s.fire_exit(SpawnExit {
            pid,
            exit_code: Some(0),
            signal: None,
        });
        assert_eq!(observed_pid.load(Ordering::SeqCst), pid);
    }

    #[test]
    fn spawn_exit_is_clean_only_for_zero_exit() {
        assert!(
            SpawnExit {
                pid: 1,
                exit_code: Some(0),
                signal: None
            }
            .is_clean()
        );
        assert!(
            !SpawnExit {
                pid: 1,
                exit_code: Some(1),
                signal: None
            }
            .is_clean()
        );
        assert!(
            !SpawnExit {
                pid: 1,
                exit_code: None,
                signal: Some(9)
            }
            .is_clean()
        );
    }
}
