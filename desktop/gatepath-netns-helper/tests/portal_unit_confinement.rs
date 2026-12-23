//! Runs the real [`LinuxSpawner`] against a real systemd and checks, from
//! outside the unit, what the portal process managed to write, which URL it was
//! given, and that the URL stays out of the journal.
//!
//! `#[ignore]`d: it needs root, systemd as PID 1, and accounts it may litter.
//! No Wi-Fi hardware is needed, so a disposable systemd container is enough. CI
//! runs it on the throwaway VM of `desktop.yml`'s `portal-confinement` job.
//!
//! ```bash
//! GATEPATH_CONFINEMENT_TEST_USERS=tester,srvtester \
//!   cargo test --test portal_unit_confinement -- --ignored --nocapture
//! ```
//!
//! It needs two accounts, one with its home in `/home` and one with it
//! elsewhere (such as `/srv`): each catches the loss of a property that the
//! other does not. Both need lingering (`loginctl enable-linger`, then
//! `systemctl start user@<uid>` to wait until it has taken effect).
//!
//! **Use throwaway accounts and a throwaway machine.** The probe tries to create
//! files in and rename parts of those homes; if the confinement is broken, it
//! succeeds.

use std::fs;
use std::os::unix::fs::PermissionsExt as _;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Mutex, MutexGuard, PoisonError, mpsc};
use std::thread;
use std::time::{Duration, Instant};

use gatepath_netns_helper::spawn::{LinuxSpawner, SpawnExit, SpawnRequest, Spawner as _};

const USERS_VAR: &str = "GATEPATH_CONFINEMENT_TEST_USERS";
const NETNS: &str = "gatepath-conftest";
const OUT: &str = "/tmp/gatepath-conftest-out";
const EXIT_TIMEOUT: Duration = Duration::from_secs(60);
/// The cache tmpfs' size cap, and its mount point on the host.
const CACHE_CAP: u64 = 64 << 20;
const CACHE_DIR: &str = "/run/gatepath-portal-cache";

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
head -c 100M /dev/zero > "$XDG_CACHE_HOME/fill"
stat -c %s "$XDG_CACHE_HOME/fill" > "$out/cache-filled"
mkdir /run/gatepath-conftest-run && echo planted > "$out/run"
echo ok > "$XDG_RUNTIME_DIR/gatepath-conftest" && rm "$XDG_RUNTIME_DIR/gatepath-conftest" &&
    echo ok > "$out/runtime"
id -un > "$out/ran-as"
"#;

/// Writes to its cache and reports as the last segment of the portal URL. The
/// one called `survivor` first waits until the test has seen the other exit, or
/// gives up after two minutes so that a failed test cannot strand its unit.
const OVERLAP_PROBE: &str = r#"#!/bin/sh
out="/tmp/gatepath-conftest-out"
name="${1##*/}"
mkdir -p "$out"
if [ "$name" = survivor ]; then
    echo early > "$XDG_CACHE_HOME/early" && echo ok > "$out/survivor-up"
    tries=0
    while [ ! -e "$out/go" ] && [ "$tries" -lt 1200 ]; do
        sleep 0.1
        tries=$((tries + 1))
    done
    cat "$XDG_CACHE_HOME/early" > "$out/survivor-kept"
fi
ls "$XDG_CACHE_HOME" > "$out/$name-saw"
echo ok > "$XDG_CACHE_HOME/late" && echo ok > "$out/$name"
"#;

/// Reports the URL it was given.
const URL_PROBE: &str = r#"#!/bin/sh
mkdir -p /tmp/gatepath-conftest-out
printf '%s' "$1" > /tmp/gatepath-conftest-out/url
"#;

fn run(program: &str, args: &[&str]) -> String {
    let out = Command::new(program).args(args).output().expect(program);
    assert!(out.status.success(), "{program} {args:?}: {out:?}");
    String::from_utf8(out.stdout).unwrap().trim().to_string()
}

/// The accounts to test with, checked to cover both kinds of home.
fn users() -> Vec<String> {
    let value = std::env::var(USERS_VAR).unwrap_or_else(|_| panic!("set {USERS_VAR}"));
    let users: Vec<String> = value.split(',').map(str::to_string).collect();
    let in_home = |user: &String| home_of(user).starts_with("/home");
    assert!(
        users.iter().any(in_home) && !users.iter().all(in_home),
        "{USERS_VAR} needs an account in /home and one elsewhere, got {value:?}"
    );
    users
}

fn home_of(user: &str) -> PathBuf {
    let passwd = run("getent", &["passwd", user]);
    PathBuf::from(passwd.split(':').nth(5).unwrap())
}

/// The namespace, account and runner a test needs. Deletes the namespace and
/// files however the test ends.
struct Fixture {
    uid: u32,
    home: PathBuf,
    work: PathBuf,
    _serial: MutexGuard<'static, ()>,
}

impl Fixture {
    fn new(user: &str, probe: &str) -> Self {
        let serial = SERIAL.lock().unwrap_or_else(PoisonError::into_inner);
        let uid: u32 = run("id", &["-u", user]).parse().unwrap();
        assert_ne!(uid, 0, "root is not what production drops to");
        let home = home_of(user);
        assert!(
            Path::new(&format!("/run/user/{uid}")).is_dir(),
            "{user} needs a login session (loginctl enable-linger)"
        );

        let fixture = Self {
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

/// What the host sees in the cache's mount point.
fn host_cache() -> Vec<PathBuf> {
    fs::read_dir(CACHE_DIR)
        .unwrap()
        .map(|entry| entry.unwrap().path())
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
#[ignore = "requires root, systemd as PID 1 and throwaway accounts; see module docs"]
fn portal_unit_cannot_write_app_config_or_state() {
    for user in users() {
        for present in [false, true] {
            check_confinement(&user, present);
        }
    }
}

/// One launch as `user`, with the app's directories present or missing.
fn check_confinement(user: &str, present: bool) {
    let fixture = Fixture::new(user, PROBE);
    let home = &fixture.home;
    let case = format!("{user} ({}), present={present}", home.display());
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
    let before = snapshot(home);

    let exit = fixture
        .spawn("http://192.0.2.1/")
        .recv_timeout(EXIT_TIMEOUT)
        .expect("unit exit");

    // Without these, a unit that never ran would pass the check below.
    assert!(exit.is_clean(), "{case}: {exit:?}");
    assert_eq!(report("ran-as"), user, "{case}");
    // The invariant.
    assert_eq!(snapshot(home), before, "{case}: home changed");
    // What the runner does need to write.
    assert_eq!(report("data"), "ok", "{case}: WebKit data directory");
    assert_eq!(report("cache"), format!("700 {user}"), "{case}: cache");
    assert_eq!(report("runtime"), "ok", "{case}: XDG_RUNTIME_DIR");
    // The cache is capped, and none of it lands on the host's /run.
    let filled: u64 = report("cache-filled").parse().expect("cache fill size");
    assert!(
        filled > CACHE_CAP / 2 && filled <= CACHE_CAP,
        "{case}: the cache took {filled} bytes"
    );
    assert_eq!(report("run"), "", "{case}: /run is writable");
    let host = host_cache();
    assert!(host.is_empty(), "{case}: on the host's /run: {host:?}");
}

/// The portal chooses this URL, so anything systemd fills in reaches the portal.
#[test]
#[ignore = "requires root, systemd as PID 1 and throwaway accounts; see module docs"]
fn portal_url_reaches_the_runner_unchanged() {
    let fixture = Fixture::new(&users()[0], URL_PROBE);
    let url = "http://192.0.2.1/${USER}/$HOME/$$/$${HOME}/%h/%25?u=${HOME}&n=${NOPE}&p=$5$";

    let exit = fixture
        .spawn(url)
        .recv_timeout(EXIT_TIMEOUT)
        .expect("unit exit");

    assert!(exit.is_clean(), "{exit:?}");
    assert_eq!(report("url"), url);
}

/// Portal URLs often carry a session token or the client's MAC address.
#[test]
#[ignore = "requires root, systemd as PID 1 and throwaway accounts; see module docs"]
fn portal_url_stays_out_of_the_journal() {
    let fixture = Fixture::new(&users()[0], URL_PROBE);
    let since = format!("@{}", run("date", &["+%s"]));
    let token = format!("conftest-token-{}", std::process::id());
    let url = format!("http://192.0.2.1/?token={token}");

    let exit = fixture
        .spawn(&url)
        .recv_timeout(EXIT_TIMEOUT)
        .expect("unit exit");

    assert!(exit.is_clean(), "{exit:?}");
    assert_eq!(report("url"), url);
    run("journalctl", &["--sync"]);
    let journal = run(
        "journalctl",
        &["--no-pager", "-o", "cat", "--since", &since],
    );
    assert!(!journal.contains(&token), "the URL is in the journal");
    // Without this, a journal that recorded nothing would pass.
    assert!(
        journal.contains("Gatepath portal sign-in"),
        "the unit's start was not logged"
    );
}

#[test]
#[ignore = "requires root, systemd as PID 1 and throwaway accounts; see module docs"]
fn overlapping_portal_units_do_not_share_a_cache() {
    let fixture = Fixture::new(&users()[0], OVERLAP_PROBE);

    let survivor = fixture.spawn("http://192.0.2.1/survivor");
    let deadline = Instant::now() + EXIT_TIMEOUT;
    while report("survivor-up") != "ok" {
        assert!(Instant::now() < deadline, "the first unit never started");
        thread::sleep(Duration::from_millis(50));
    }

    let other = fixture
        .spawn("http://192.0.2.1/other")
        .recv_timeout(EXIT_TIMEOUT);
    // Release the first unit before asserting, so a failure does not leave it
    // waiting.
    fs::write(Path::new(OUT).join("go"), "").unwrap();
    let survivor = survivor.recv_timeout(EXIT_TIMEOUT);

    let other = other.expect("second unit exit");
    assert!(other.is_clean(), "{other:?}");
    assert_eq!(report("other"), "ok", "second unit's cache");
    assert_eq!(report("other-saw"), "", "it saw the first unit's cache");
    let survivor = survivor.expect("first unit exit");
    assert!(survivor.is_clean(), "{survivor:?}");
    assert_eq!(report("survivor-kept"), "early", "existing cache was lost");
    assert_eq!(report("survivor"), "ok", "cache is no longer writable");
}
