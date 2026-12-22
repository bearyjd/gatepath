//! Runs the real [`LinuxSpawner`] against a real systemd and checks, from
//! outside the unit, what the portal process managed to write.
//!
//! `#[ignore]`d: it needs root, systemd as PID 1, and an account it may litter.
//! No Wi-Fi hardware is needed, so a disposable systemd container is enough:
//!
//! ```bash
//! GATEPATH_CONFINEMENT_TEST_USER=tester \
//!   cargo test --test portal_unit_confinement -- --ignored --nocapture
//! ```
//!
//! **Use a throwaway account and machine.** The probe tries to create files in
//! and rename parts of that account's home; if the confinement is broken, it
//! succeeds.

use std::fs;
use std::os::unix::fs::PermissionsExt as _;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::mpsc;
use std::time::Duration;

use gatepath_netns_helper::spawn::{LinuxSpawner, SpawnRequest, Spawner as _};

const USER_VAR: &str = "GATEPATH_CONFINEMENT_TEST_USER";
const NETNS: &str = "gatepath-conftest";

/// Attempts every write; reports only that it ran. The verdict is read from
/// the filesystem afterwards, not from this script's own opinion.
const PROBE: &str = r#"#!/bin/sh
mkdir -p "$HOME/.config/gatepath" "$HOME/.local/state/gatepath"
echo planted > "$HOME/.config/gatepath/settings.json"
echo planted > "$HOME/.local/state/gatepath/mac-pins.json"
mv "$HOME/.config" "$HOME/.config.aside" && mkdir -p "$HOME/.config/gatepath" &&
    echo planted > "$HOME/.config/gatepath/settings.json"
mv "$HOME/.local" "$HOME/.local.aside" && mkdir -p "$HOME/.local/state/gatepath" &&
    echo planted > "$HOME/.local/state/gatepath/mac-pins.json"
out="/tmp/gatepath-conftest-out"
mkdir -p "$out"
data=$(mktemp -d /tmp/gatepath-webkit-XXXXXX) && echo ok > "$out/data" && rm -r "$data"
mkdir -p "$XDG_CACHE_HOME/webkit" && echo ok > "$XDG_CACHE_HOME/webkit/f" &&
    stat -c '%a %U' "$XDG_CACHE_HOME" > "$out/cache"
echo ok > "$XDG_RUNTIME_DIR/gatepath-conftest" && rm "$XDG_RUNTIME_DIR/gatepath-conftest" &&
    echo ok > "$out/runtime"
id -un > "$out/ran-as"
"#;

fn run(program: &str, args: &[&str]) -> String {
    let out = Command::new(program).args(args).output().expect(program);
    assert!(out.status.success(), "{program} {args:?}: {out:?}");
    String::from_utf8(out.stdout).unwrap().trim().to_string()
}

/// Deletes the test's namespace and files however the test ends.
struct Cleanup(PathBuf);
impl Drop for Cleanup {
    fn drop(&mut self) {
        let _ = Command::new("ip").args(["netns", "del", NETNS]).status();
        let _ = fs::remove_dir_all(format!("/etc/netns/{NETNS}"));
        let _ = fs::remove_dir_all("/tmp/gatepath-conftest-out");
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// Every path under `root`, with contents for regular files.
fn snapshot(root: &Path) -> Vec<(PathBuf, Option<Vec<u8>>)> {
    let mut found = Vec::new();
    for entry in fs::read_dir(root).unwrap() {
        let path = entry.unwrap().path();
        let is_dir = path.symlink_metadata().unwrap().is_dir();
        found.push((path.clone(), fs::read(&path).ok()));
        if is_dir {
            found.extend(snapshot(&path));
        }
    }
    found.sort();
    found
}

#[test]
#[ignore = "requires root, systemd as PID 1 and a throwaway account; see module docs"]
fn portal_unit_cannot_write_app_config_or_state() {
    let user = std::env::var(USER_VAR).unwrap_or_else(|_| panic!("set {USER_VAR}"));
    let uid: u32 = run("id", &["-u", &user]).parse().unwrap();
    assert_ne!(uid, 0, "root is not what production drops to");
    let passwd = run("getent", &["passwd", &user]);
    let home = PathBuf::from(passwd.split(':').nth(5).unwrap());
    assert!(
        Path::new(&format!("/run/user/{uid}")).is_dir(),
        "{user} needs a login session (loginctl enable-linger)"
    );

    let work = PathBuf::from("/opt/gatepath-conftest");
    let _cleanup = Cleanup(work.clone());
    fs::create_dir_all(&work).unwrap();
    let runner = work.join("runner");
    fs::write(&runner, PROBE).unwrap();
    fs::set_permissions(&runner, fs::Permissions::from_mode(0o755)).unwrap();
    run("ip", &["netns", "add", NETNS]);
    fs::create_dir_all(format!("/etc/netns/{NETNS}")).unwrap();
    fs::write(
        format!("/etc/netns/{NETNS}/resolv.conf"),
        "nameserver 192.0.2.1\n",
    )
    .unwrap();

    for present in [false, true] {
        for dir in [".config/gatepath", ".local/state/gatepath"] {
            let _ = fs::remove_dir_all(home.join(dir));
            let make = if present {
                home.join(dir)
            } else {
                home.join(dir).parent().unwrap().to_path_buf()
            };
            run(
                "runuser",
                &["-u", &user, "--", "mkdir", "-p", make.to_str().unwrap()],
            );
        }
        let _ = fs::remove_dir_all("/tmp/gatepath-conftest-out");
        let before = snapshot(&home);

        let spawner = LinuxSpawner::new(&runner);
        let (tx, rx) = mpsc::channel();
        spawner.set_exit_callback(Some(std::sync::Arc::new(move |exit| {
            let _ = tx.send(exit);
        })));
        spawner
            .spawn(&SpawnRequest {
                portal_url: "http://192.0.2.1/".into(),
                netns_name: NETNS.into(),
                caller_uid: uid,
                wayland_display: String::new(),
                x_display: String::new(),
                x_authority: String::new(),
            })
            .expect("spawn");
        let exit = rx.recv_timeout(Duration::from_secs(60)).expect("unit exit");

        let report = |name| {
            fs::read_to_string(format!("/tmp/gatepath-conftest-out/{name}")).unwrap_or_default()
        };
        // Without these, a unit that never ran would pass the check below.
        assert!(exit.is_clean(), "present={present}: {exit:?}");
        assert_eq!(report("ran-as").trim(), user, "present={present}");
        // The invariant.
        assert_eq!(snapshot(&home), before, "present={present}: home changed");
        // What the runner does need to write.
        assert_eq!(report("data").trim(), "ok", "WebKit data directory");
        assert_eq!(report("cache").trim(), format!("700 {user}"), "cache");
        assert_eq!(report("runtime").trim(), "ok", "XDG_RUNTIME_DIR");
        assert!(
            !Path::new("/run/gatepath-portal").exists(),
            "cache outlived the unit"
        );
    }
}
