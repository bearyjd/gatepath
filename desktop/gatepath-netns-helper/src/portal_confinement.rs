//! Filesystem confinement of the portal WebView's transient unit.
//!
//! The WebView renders pages from an untrusted network as the calling user, so
//! without this it could write anything that user can: in particular
//! `~/.config/gatepath` (the app's settings) and `~/.local/state/gatepath` (the
//! MAC-pin journal), which the app trusts on its next start.
//!
//! ## Why the whole tree, not the two directories
//!
//! Protecting just the two paths (`ReadOnlyPaths=-~/.config/gatepath`) does not
//! hold: systemd skips a path that is missing at launch, so the WebView can
//! create it, and even when it exists the WebView can rename `~/.config` aside
//! and build a new one. It would also need the caller's home and any `XDG_*`
//! override, which only the caller could tell us.
//!
//! So everything is read-only except a fixed list of exceptions. The helper
//! never looks up the home directory, so there is no lookup that can fail: a
//! home outside `/home`, a symlinked `~/.config`, an `XDG_CONFIG_HOME` on
//! another disk and a directory that does not exist yet are all read-only.
//!
//! ## What it does not cover
//!
//! This blocks *direct* filesystem writes. The WebView still runs under the
//! caller's UID with the caller's session bus, so code execution in it can ask
//! another process of that user to write (`systemd --user` over the bus) or go
//! through such a process's `/proc/<pid>/root`. A user who points `XDG_*` into
//! `/tmp` or `/run/user/<uid>` puts those files inside an exception.

/// Name of the unit's private runtime directory, relative to `/run`.
const RUNTIME_DIRECTORY: &str = "gatepath-portal";

/// Sandboxing properties for the portal unit. `caller_uid` is the
/// bus-authenticated UID and the only input.
///
/// - `ProtectSystem=strict` **and** `ProtectHome=read-only`: both are needed.
///   `strict` on its own leaves `/home`, `/root` and `/run/user` writable, and
///   `ProtectHome=` on its own misses homes that live anywhere else.
/// - `ReadWritePaths=-/run/user/<uid>`: display and `WebKit` sockets, and the
///   observation counts handed back to the app. `-` because it is missing when
///   the caller has no login session; it then simply stays read-only.
/// - `ReadWritePaths=/tmp`: the runner's per-session `WebKit` data directory.
///   Not `PrivateTmp=`, which would hide the X11 socket in `/tmp/.X11-unix`.
/// - `RuntimeDirectory=`: a private, caller-owned directory for caches
///   ([`cache_env_arg`]) that systemd deletes when the unit stops.
pub(crate) fn property_args(caller_uid: u32) -> Vec<String> {
    vec![
        "--property=ProtectSystem=strict".to_string(),
        "--property=ProtectHome=read-only".to_string(),
        format!("--property=ReadWritePaths=-/run/user/{caller_uid}"),
        "--property=ReadWritePaths=/tmp".to_string(),
        format!("--property=RuntimeDirectory={RUNTIME_DIRECTORY}"),
        "--property=RuntimeDirectoryMode=0700".to_string(),
    ]
}

/// Point caches (Mesa shaders, `WebKit`) at the unit's runtime directory, since
/// `~/.cache` is read-only.
pub(crate) fn cache_env_arg() -> String {
    format!("--setenv=XDG_CACHE_HOME=/run/{RUNTIME_DIRECTORY}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn property_args_are_pinned() {
        assert_eq!(
            property_args(1234),
            [
                "--property=ProtectSystem=strict",
                "--property=ProtectHome=read-only",
                "--property=ReadWritePaths=-/run/user/1234",
                "--property=ReadWritePaths=/tmp",
                "--property=RuntimeDirectory=gatepath-portal",
                "--property=RuntimeDirectoryMode=0700",
            ]
        );
    }

    #[test]
    fn cache_env_points_into_the_unit_runtime_directory() {
        assert_eq!(
            cache_env_arg(),
            "--setenv=XDG_CACHE_HOME=/run/gatepath-portal"
        );
    }
}
