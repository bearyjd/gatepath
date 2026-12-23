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
//! through such a process's `/proc/<pid>/root`. It needs no bus for that: a
//! drop-in written to `/run/user/<uid>/systemd/user` is run, unconfined, when
//! the user's own systemd next loads that unit. A user who points `XDG_*` into
//! `/tmp` or `/run/user/<uid>` puts those files inside an exception, and so is
//! anything mounted there, such as the document portal's
//! `/run/user/<uid>/doc`. A filesystem mounted under the home *after* launch is
//! not read-only.
//!
//! `/proc` and `/sys` keep their normal permissions, which include write access
//! to the user's own cgroups. Reading is not restricted, and an exclusive `flock` needs only a readable
//! file: the WebView can hold the MAC-pin journal's locks while it runs.

/// Where every portal unit sees its private cache, a tmpfs in the unit's own
/// mount namespace. Overlapping units share the path but not the contents. On
/// the host it is only an empty root-owned directory, created by systemd as
/// the mount point.
const CACHE_DIR: &str = "/run/gatepath-portal-cache";

/// Sandboxing properties for the portal unit. `caller_uid` is the
/// bus-authenticated UID. Nothing here comes from the client.
///
/// - `ProtectSystem=strict` **and** `ProtectHome=read-only`: both are needed.
///   `strict` on its own leaves `/home`, `/root` and `/run/user` writable, and
///   `ProtectHome=` on its own misses homes that live anywhere else.
/// - `ReadWritePaths=-/run/user/<uid>`: display and `WebKit` sockets, and the
///   observation counts handed back to the app. `-` because it is missing when
///   the caller has no login session; it then simply stays read-only.
/// - `ReadWritePaths=/tmp`: the runner's per-session `WebKit` data directory.
///   Not `PrivateTmp=`, which would hide the X11 socket in `/tmp/.X11-unix`.
/// - `TemporaryFileSystem=`: a private, caller-owned tmpfs for caches
///   ([`cache_env_arg`]) that disappears with the unit. Size and file count are
///   capped. Not `RuntimeDirectory=`: that is a plain directory on the host's
///   `/run`, which a compromised WebView could fill, and systemd cannot start
///   units while `/run` is full.
pub(crate) fn property_args(caller_uid: u32) -> Vec<String> {
    vec![
        "--property=ProtectSystem=strict".to_string(),
        "--property=ProtectHome=read-only".to_string(),
        format!("--property=ReadWritePaths=-/run/user/{caller_uid}"),
        "--property=ReadWritePaths=/tmp".to_string(),
        format!(
            "--property=TemporaryFileSystem={CACHE_DIR}:\
             size=64M,nr_inodes=16k,mode=0700,uid={caller_uid},nosuid,nodev"
        ),
    ]
}

/// Point caches (Mesa shaders, `WebKit`) at the unit's private tmpfs, since
/// `~/.cache` is read-only.
pub(crate) fn cache_env_arg() -> String {
    format!("--setenv=XDG_CACHE_HOME={CACHE_DIR}")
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
                "--property=TemporaryFileSystem=/run/gatepath-portal-cache:\
                 size=64M,nr_inodes=16k,mode=0700,uid=1234,nosuid,nodev",
            ]
        );
    }

    #[test]
    fn cache_env_points_into_the_private_tmpfs() {
        assert_eq!(
            cache_env_arg(),
            "--setenv=XDG_CACHE_HOME=/run/gatepath-portal-cache"
        );
    }
}
