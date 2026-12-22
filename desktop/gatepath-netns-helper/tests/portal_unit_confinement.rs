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
use std::sync::{Mutex, MutexGuard, PoisonError, mpsc};
use std::thread;
use std::time::{Duration, Instant};

use gatepath_netns_helper::spawn::{LinuxSpawner, SpawnExit, SpawnRequest, Spawner as _};

const USER_VAR: &str = "GATEPATH_CONFINEMENT_TEST_USER";
const NETNS: &str = "gatepath-conftest";
const OUT: &str = "/tmp/gatepath-conftest-out";
const EXIT_TIMEOUT: Duration = Duration::from_secs(60);

/// The tests share one namespace, account and output directory.
static SERIAL: Mutex<()> = Mutex::new(());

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

/// Writes to its cache and reports as the last segment of the portal URL. The
/// one called `survivor` first waits until the test has seen the other exit.
const OVERLAP_PROBE: &str = r#"#!/bin/sh
out="/tmp/gatepath-conftest-out"
name="${1##*/}"
mkdir -p "$out"
if [ "$name" = survivor ]; then
    echo early > "$XDG_CACHE_HOME/early" && echo ok > "$out/survivor-up"
    while [ ! -e "$out/go" ]; do sleep 0.1; done
    cat "$XDG_CACHE_HOME/early" > "$out/survivor-kept"
fi
echo ok > "$XDG_CACHE_HOME/late" && echo ok > "$out/$name"
"#;

fn run(program: &str, args: &[&str]) -> String {
    let out = Command::new(program).args(args).output().expect(program);
    assert!(out.status.success(), "{program} {args:?}: {out:?}");
    String::from_utf8(out.stdout).unwrap().trim().to_string()
}

/// The namespace, account and runner a test needs. Deletes the namespace and
/// files however the test ends.
struct Fixture {
    user: String,
    uid: u32,
    home: PathBuf,
    work: PathBuf,
    _serial: MutexGuard<'static, ()>,
}

impl Fixture {
    fn new(probe: &str) -> Self {
        let serial = SERIAL.lock().unwrap_or_else(PoisonError::into_inner);
        let user = std::env::var(USER_VAR).unwrap_or_else(|_| panic!("set {USER_VAR}"));
        let uid: u32 = run("id", &["-u", &user]).parse().unwrap();
        assert_ne!(uid, 0, "root is not what production drops to");
        let passwd = run("getent", &["passwd", &user]);
        let home = PathBuf::from(passwd.split(':').nth(5).unwrap());
        assert!(
            Path::new(&format!("/run/user/{uid}")).is_dir(),
            "{user} needs a login session (loginctl enable-linger)"
        );

        let fixture = Self {
            user,
            uid,
            home,
            work: PathBuf::from("/opt/gatepath-conftest"),
            _serial: serial,
        };
        let _ = fs::remove_dir_all(OUT);
        fs::create_dir_all(&fixture.work).unwrap();
        fs::write(fixture.runner(), probe).unwrap();
        fs::set_permissions(fixture.runner(), fs::Permissions::from_mode(0o755)).unwrap();
        run("ip", &["netns", "add", NETNS]);
        fs::create_dir_all(format!("/etc/netns/{NETNS}")).unwrap();
        fs::write(
            format!("/etc/netns/{NETNS}/resolv.conf"),
            "nameserver 192.0.2.1\n",
        )
        .unwrap();
        fixture
    }

    fn runner(&self) -> PathBuf {
        self.work.join("runner")
    }

    /// Launch the runner; the receiver yields when its unit has exited.
    fn spawn(&self, portal_url: &str) -> mpsc::Receiver<SpawnExit> {
        let spawner = LinuxSpawner::new(self.runner());
        let (tx, rx) = mpsc::channel();
        spawner.set_exit_callback(Some(std::sync::Arc::new(move |exit| {
            let _ = tx.send(exit);
        })));
        spawner
            .spawn(&SpawnRequest {
                portal_url: portal_url.into(),
                netns_name: NETNS.into(),
                caller_uid: self.uid,
                wayland_display: String::new(),
                x_display: String::new(),
                x_authority: String::new(),
            })
            .expect("spawn");
        rx
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = Command::new("ip").args(["netns", "del", NETNS]).status();
        let _ = fs::remove_dir_all(format!("/etc/netns/{NETNS}"));
        let _ = fs::remove_dir_all(OUT);
        let _ = fs::remove_dir_all(&self.work);
    }
}

/// What a probe wrote to `name`, or nothing.
fn report(name: &str) -> String {
    let text = fs::read_to_string(Path::new(OUT).join(name)).unwrap_or_default();
    text.trim().to_string()
}

/// The portal units' runtime directories that exist right now.
fn runtime_directories() -> Vec<String> {
    fs::read_dir("/run")
        .unwrap()
        .map(|entry| entry.unwrap().file_name().into_string().unwrap())
        .filter(|name| name.starts_with("gatepath-portal"))
        .collect()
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
    let fixture = Fixture::new(PROBE);
    let (user, home) = (&fixture.user, &fixture.home);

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
                &["-u", user, "--", "mkdir", "-p", make.to_str().unwrap()],
            );
        }
        let _ = fs::remove_dir_all(OUT);
        let before = snapshot(home);

        let exit = fixture
            .spawn("http://192.0.2.1/")
            .recv_timeout(EXIT_TIMEOUT)
            .expect("unit exit");

        // Without these, a unit that never ran would pass the check below.
        assert!(exit.is_clean(), "present={present}: {exit:?}");
        assert_eq!(report("ran-as"), *user, "present={present}");
        // The invariant.
        assert_eq!(snapshot(home), before, "present={present}: home changed");
        // What the runner does need to write.
        assert_eq!(report("data"), "ok", "WebKit data directory");
        assert_eq!(report("cache"), format!("700 {user}"), "cache");
        assert_eq!(report("runtime"), "ok", "XDG_RUNTIME_DIR");
        assert_eq!(runtime_directories(), [""; 0], "cache outlived the unit");
    }
}

#[test]
#[ignore = "requires root, systemd as PID 1 and a throwaway account; see module docs"]
fn a_portal_unit_keeps_its_cache_when_an_overlapping_one_stops() {
    let fixture = Fixture::new(OVERLAP_PROBE);

    let survivor = fixture.spawn("http://192.0.2.1/survivor");
    let deadline = Instant::now() + EXIT_TIMEOUT;
    while report("survivor-up") != "ok" {
        assert!(Instant::now() < deadline, "the first unit never started");
        thread::sleep(Duration::from_millis(50));
    }

    let other = fixture.spawn("http://192.0.2.1/other");
    let exit = other.recv_timeout(EXIT_TIMEOUT).expect("second unit exit");
    assert!(exit.is_clean(), "{exit:?}");
    assert_eq!(report("other"), "ok", "second unit's cache");
    let left = runtime_directories();

    // Release the first unit before asserting, so a failure cannot strand it.
    fs::write(Path::new(OUT).join("go"), "").unwrap();
    let exit = survivor
        .recv_timeout(EXIT_TIMEOUT)
        .expect("first unit exit");

    assert_eq!(left.len(), 1, "only the first unit's directory: {left:?}");
    assert_eq!(report("survivor-kept"), "early", "existing cache was lost");
    assert_eq!(report("survivor"), "ok", "cache is no longer writable");
    assert!(exit.is_clean(), "{exit:?}");
    assert_eq!(runtime_directories(), [""; 0], "cache outlived the unit");
}
