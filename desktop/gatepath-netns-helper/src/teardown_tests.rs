//! Teardown tests with the REAL backstop timer and the REAL name watcher.
//!
//! The unit tests in `service.rs` fire callbacks through fakes, which hold no
//! lock while the callback runs. The production timer and watcher once did, and
//! the helper hung with the Wi-Fi card still in its namespace while every fake
//! passed. So each step here runs under a deadline, and a hang is a failure.
//!
//! The tests on a private bus need `dbus-daemon`, so they are `#[ignore]`d:
//!
//! ```bash
//! cargo test --lib teardown_tests -- --include-ignored
//! ```

use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, mpsc};
use std::thread;
use std::time::{Duration, Instant};

use zbus::blocking::{Connection, connection::Builder, fdo::DBusProxy};

use crate::audit_log::{AuditAction, AuditDecision, AuditEntry, AuditWriter, FakeAuditWriter};
use crate::auth::{ACTION_TEARDOWN_CAPTIVE, AuthError, Authorizer};
use crate::backstop::{
    BackstopCallback, BackstopGuard, BackstopTimer, FakeBackstop, StdThreadBackstop,
};
use crate::caller_uid::FakeCallerUidLookup;
use crate::connectivity::FakeNetnsConnectivity;
use crate::mac::MacAddr;
use crate::name_watch::{
    DisconnectCallback, FakeNameWatcher, LinuxNameWatcher, NameWatcher, WatchError, WatchGuard,
};
use crate::netns::{FakeNetnsOps, NetnsError, NetnsOps};
use crate::network_manager::FakeCaptiveCheck;
use crate::service::{BackstopConfig, Deps, GatepathHelperService};
use crate::spawn::{FakeSpawner, SpawnExit};
use crate::throttle::Throttle;
use crate::{
    LaunchPortalRequest, LaunchPortalResponse, RefusalReason, SetupCaptiveRequest,
    SetupCaptiveResponse, TeardownCaptiveResponse,
};

/// Far longer than any step takes; a step that reaches it has hung.
const DEADLINE: Duration = Duration::from_secs(5);
const SHORT: Duration = Duration::from_millis(50);
const OWNER: &str = ":1.42";

/// Run `f` on its own thread and fail if it does not return in time.
fn within<T: Send + 'static>(what: &str, f: impl FnOnce() -> T + Send + 'static) -> T {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let _ = tx.send(f());
    });
    rx.recv_timeout(DEADLINE)
        .unwrap_or_else(|e| panic!("{what} did not finish: {e}"))
}

fn eventually(what: &str, mut ready: impl FnMut() -> bool) {
    let start = Instant::now();
    while !ready() {
        assert!(start.elapsed() < DEADLINE, "{what} never happened");
        thread::sleep(Duration::from_millis(5));
    }
}

/// Fake kernel ops, shared with the test, whose destroy can fail or be slow.
#[derive(Clone, Default)]
struct Ops(Arc<OpsState>);

#[derive(Default)]
struct OpsState {
    fake: FakeNetnsOps,
    destroys: AtomicUsize,
    fail_destroy: AtomicBool,
    slow_destroy: AtomicBool,
}

impl NetnsOps for Ops {
    fn create_netns(&self, name: &str) -> Result<PathBuf, NetnsError> {
        self.0.fake.create_netns(name)
    }
    fn move_interface(&self, interface: &str, netns: &str) -> Result<(), NetnsError> {
        self.0.fake.move_interface(interface, netns)
    }
    fn destroy_netns(&self, name: &str) -> Result<(), NetnsError> {
        self.0.destroys.fetch_add(1, Ordering::SeqCst);
        if self.0.slow_destroy.load(Ordering::SeqCst) {
            thread::sleep(Duration::from_millis(200));
        }
        if self.0.fail_destroy.load(Ordering::SeqCst) {
            return Err(NetnsError::TeardownFailed {
                name: name.into(),
                stderr: "fake forced".into(),
            });
        }
        self.0.fake.destroy_netns(name)
    }
    fn interface_mac(&self, interface: &str) -> Result<MacAddr, NetnsError> {
        self.0.fake.interface_mac(interface)
    }
}

/// Allows everything, but a teardown check waits for the test to answer it,
/// like an administrator prompt nobody has touched yet.
#[derive(Default)]
struct Prompt {
    teardown_answer: Mutex<Option<mpsc::Receiver<bool>>>,
}

impl Authorizer for Prompt {
    fn check(&self, action: &str, sender: &str) -> Result<(), AuthError> {
        if action != ACTION_TEARDOWN_CAPTIVE {
            return Ok(());
        }
        match self.teardown_answer.lock().unwrap().take() {
            Some(answer) if !answer.recv().unwrap_or(false) => Err(AuthError::Denied {
                action: action.into(),
                sender: sender.into(),
            }),
            _ => Ok(()),
        }
    }
}

struct SharedAudit(Arc<FakeAuditWriter>);
impl AuditWriter for SharedAudit {
    fn append(&self, entry: &AuditEntry) {
        self.0.append(entry);
    }
}

type Svc<W> = GatepathHelperService<Ops, Prompt, FakeCaptiveCheck, W>;

struct Fixture<W: NameWatcher> {
    svc: Arc<Svc<W>>,
    ops: Ops,
    audit: Arc<FakeAuditWriter>,
    spawner: Arc<FakeSpawner>,
}

impl<W: NameWatcher> Fixture<W> {
    fn new(watcher: W, timer: Box<dyn BackstopTimer>, prompt: Prompt, owner: &str) -> Self {
        let ops = Ops::default();
        let audit = Arc::new(FakeAuditWriter::new());
        let spawner = Arc::new(FakeSpawner::new());
        let captive_check = FakeCaptiveCheck::new();
        captive_check.say_captive("wlan0");
        let uids = FakeCallerUidLookup::new();
        uids.set_uid(owner, 1000);
        let svc = Arc::new(GatepathHelperService::new(Deps {
            ops: ops.clone(),
            auth: prompt,
            captive_check,
            throttle: Throttle::new(1000, Duration::from_secs(60)),
            watcher,
            spawner: Box::new(Arc::clone(&spawner)),
            caller_uid_lookup: Box::new(uids),
            connectivity: Box::new(FakeNetnsConnectivity::new()),
            backstop: BackstopConfig {
                timer,
                duration: SHORT,
            },
            audit: Box::new(SharedAudit(Arc::clone(&audit))),
        }));
        Self {
            svc,
            ops,
            audit,
            spawner,
        }
    }

    fn setup(&self, owner: &str) -> SetupCaptiveResponse {
        let (svc, owner) = (Arc::clone(&self.svc), owner.to_string());
        let request = SetupCaptiveRequest {
            interface_name: "wlan0".into(),
        };
        within("setup", move || svc.setup_captive(&request, &owner))
    }

    fn must_set_up(&self, owner: &str) {
        let response = self.setup(owner);
        assert!(
            matches!(response, SetupCaptiveResponse::Success { .. }),
            "{response:?}"
        );
    }

    fn teardown(&self, owner: &str) -> TeardownCaptiveResponse {
        let (svc, owner) = (Arc::clone(&self.svc), owner.to_string());
        within("teardown", move || svc.teardown_captive(&owner))
    }

    fn launch(&self, owner: &str) -> u32 {
        let request = LaunchPortalRequest {
            portal_url: "http://captive.example/".into(),
            wayland_display: String::new(),
            x_display: String::new(),
            x_authority: String::new(),
        };
        match self.svc.launch_portal_subprocess(&request, owner) {
            LaunchPortalResponse::Success { pid } => pid,
            LaunchPortalResponse::Refused { reason } => panic!("launch refused: {reason:?}"),
        }
    }

    fn window_exits(&self, pid: u32) {
        self.spawner.fire_exit(SpawnExit {
            pid,
            exit_code: Some(0),
            signal: None,
        });
    }

    /// Without locking the service: a hung one could not answer.
    fn wifi_is_back(&self) -> bool {
        self.ops.0.fake.netns().is_empty()
    }

    fn destroys(&self) -> usize {
        self.ops.0.destroys.load(Ordering::SeqCst)
    }

    fn auto_teardowns(&self) -> Vec<(String, AuditDecision)> {
        self.audit
            .entries()
            .into_iter()
            .filter(|e| e.action == AuditAction::AutoTeardown)
            .map(|e| (e.sender, e.decision))
            .collect()
    }
}

fn real_timer(prompt: Prompt) -> Fixture<Arc<FakeNameWatcher>> {
    Fixture::new(
        Arc::new(FakeNameWatcher::new()),
        Box::new(StdThreadBackstop::new()),
        prompt,
        OWNER,
    )
}

#[test]
fn the_real_backstop_gives_the_wifi_back_and_the_helper_still_answers() {
    let f = real_timer(Prompt::default());
    f.must_set_up(OWNER);
    f.window_exits(f.launch(OWNER));
    eventually("the backstop teardown", || !f.auto_teardowns().is_empty());
    assert!(f.wifi_is_back());
    assert_eq!(
        f.auto_teardowns(),
        [("<backstop>".to_string(), AuditDecision::Success)]
    );
    assert_eq!(f.teardown(OWNER), TeardownCaptiveResponse::NotActive);
    f.must_set_up(OWNER);
}

#[test]
fn a_prompt_answered_after_the_backstop_neither_hangs_nor_blocks_it() {
    for answer in [true, false] {
        let (tx, rx) = mpsc::channel();
        let f = real_timer(Prompt {
            teardown_answer: Mutex::new(Some(rx)),
        });
        f.must_set_up(OWNER);
        f.window_exits(f.launch(OWNER));
        let svc = Arc::clone(&f.svc);
        let (done_tx, done) = mpsc::channel();
        thread::spawn(move || done_tx.send(svc.teardown_captive(OWNER)));

        eventually("the backstop teardown", || !f.auto_teardowns().is_empty());
        assert!(f.wifi_is_back());
        tx.send(answer).unwrap();
        let expected = if answer {
            TeardownCaptiveResponse::NotActive
        } else {
            TeardownCaptiveResponse::Unauthorised
        };
        assert_eq!(done.recv_timeout(DEADLINE), Ok(expected));
        f.must_set_up(OWNER);
    }
}

#[test]
fn a_prompt_answered_late_does_not_end_the_next_session() {
    let (tx, rx) = mpsc::channel();
    let f = real_timer(Prompt {
        teardown_answer: Mutex::new(Some(rx)),
    });
    f.must_set_up(OWNER);
    f.window_exits(f.launch(OWNER));
    let svc = Arc::clone(&f.svc);
    let (done_tx, done) = mpsc::channel();
    thread::spawn(move || done_tx.send(svc.teardown_captive(OWNER)));
    eventually("the backstop teardown", || !f.auto_teardowns().is_empty());

    f.must_set_up(OWNER);
    tx.send(true).unwrap();
    assert_eq!(
        done.recv_timeout(DEADLINE),
        Ok(TeardownCaptiveResponse::NotActive)
    );
    assert!(!f.wifi_is_back(), "the new session must stay up");
}

/// Keeps every callback for the test to run whenever it likes, even after its
/// guard is gone, like a watch thread that had already taken it.
#[derive(Default)]
struct LateWatcher {
    callbacks: Mutex<Vec<DisconnectCallback>>,
    refuse_next: AtomicBool,
}

impl NameWatcher for LateWatcher {
    fn watch(&self, _: &str, callback: DisconnectCallback) -> Result<WatchGuard, WatchError> {
        self.callbacks.lock().unwrap().push(callback);
        if self.refuse_next.swap(false, Ordering::SeqCst) {
            return Err(WatchError::AlreadyGone);
        }
        Ok(WatchGuard::new(Box::new(|| {})))
    }
}

#[test]
fn a_late_disconnect_does_not_end_the_next_session() {
    // The first setup either ran and ended, or was refused by the watch.
    for refused in [false, true] {
        let watcher = Arc::new(LateWatcher::default());
        let f = Fixture::new(
            Arc::clone(&watcher),
            Box::new(StdThreadBackstop::new()),
            Prompt::default(),
            OWNER,
        );
        watcher.refuse_next.store(refused, Ordering::SeqCst);
        if refused {
            assert!(matches!(
                f.setup(OWNER),
                SetupCaptiveResponse::Refused { .. }
            ));
        } else {
            f.must_set_up(OWNER);
            assert_eq!(f.teardown(OWNER), TeardownCaptiveResponse::Success);
        }
        f.must_set_up(OWNER);
        let late = watcher.callbacks.lock().unwrap().remove(0);
        within("the late disconnect", late);
        assert!(!f.wifi_is_back(), "refused: {refused}");
        assert!(f.auto_teardowns().is_empty());
    }
}

#[test]
fn overlapping_teardowns_destroy_the_namespace_once() {
    let watcher = Arc::new(FakeNameWatcher::new());
    let f = Fixture::new(
        Arc::clone(&watcher),
        Box::new(StdThreadBackstop::new()),
        Prompt::default(),
        OWNER,
    );
    f.must_set_up(OWNER);
    f.ops.0.slow_destroy.store(true, Ordering::SeqCst);
    let gone = thread::spawn(move || watcher.fire_disconnect(OWNER));
    eventually("the first teardown", || f.destroys() == 1);
    assert_eq!(f.teardown(OWNER), TeardownCaptiveResponse::NotActive);
    gone.join().unwrap();
    assert_eq!(f.destroys(), 1);
    assert_eq!(f.auto_teardowns().len(), 1);
}

#[test]
fn a_failed_teardown_keeps_the_watch_as_a_fallback() {
    let watcher = Arc::new(FakeNameWatcher::new());
    let f = Fixture::new(
        Arc::clone(&watcher),
        Box::new(StdThreadBackstop::new()),
        Prompt::default(),
        OWNER,
    );
    f.must_set_up(OWNER);
    f.ops.0.fail_destroy.store(true, Ordering::SeqCst);
    assert_eq!(f.teardown(OWNER), TeardownCaptiveResponse::KernelError);
    assert!(!f.wifi_is_back());

    f.ops.0.fail_destroy.store(false, Ordering::SeqCst);
    assert!(watcher.is_watching(OWNER));
    within("the disconnect teardown", move || {
        watcher.fire_disconnect(OWNER);
    });
    assert!(f.wifi_is_back());
}

/// Like [`LateWatcher`], for the backstop timer.
#[derive(Clone, Default)]
struct LateTimer(Arc<Mutex<Vec<BackstopCallback>>>);

impl BackstopTimer for LateTimer {
    fn schedule(&self, _: Duration, callback: BackstopCallback) -> BackstopGuard {
        self.0.lock().unwrap().push(callback);
        BackstopGuard::new(Box::new(|| {}))
    }
}

#[test]
fn a_late_backstop_does_not_end_the_next_session() {
    let timer = LateTimer::default();
    let f = Fixture::new(
        Arc::new(FakeNameWatcher::new()),
        Box::new(timer.clone()),
        Prompt::default(),
        OWNER,
    );
    f.must_set_up(OWNER);
    f.window_exits(f.launch(OWNER));
    assert_eq!(f.teardown(OWNER), TeardownCaptiveResponse::Success);
    f.must_set_up(OWNER);
    let late = timer.0.lock().unwrap().remove(0);
    within("the late backstop", late);
    assert!(!f.wifi_is_back(), "the new session must stay up");
    assert!(f.auto_teardowns().is_empty());
}

#[test]
fn a_restart_retries_a_setup_that_could_not_be_undone() {
    let watcher = Arc::new(LateWatcher::default());
    watcher.refuse_next.store(true, Ordering::SeqCst);
    let f = Fixture::new(
        watcher,
        Box::new(StdThreadBackstop::new()),
        Prompt::default(),
        OWNER,
    );
    f.ops.0.fail_destroy.store(true, Ordering::SeqCst);
    assert!(matches!(
        f.setup(OWNER),
        SetupCaptiveResponse::Refused { .. }
    ));
    assert!(!f.wifi_is_back());
    f.ops.0.fail_destroy.store(false, Ordering::SeqCst);
    let svc = Arc::clone(&f.svc);
    within("the shutdown teardown", move || svc.shutdown_teardown());
    assert!(f.wifi_is_back());
}

#[test]
fn a_failed_backstop_can_be_retried_by_the_app_or_by_a_restart() {
    for restart in [false, true] {
        let f = real_timer(Prompt::default());
        f.must_set_up(OWNER);
        f.ops.0.fail_destroy.store(true, Ordering::SeqCst);
        f.window_exits(f.launch(OWNER));
        eventually("the failed backstop", || !f.auto_teardowns().is_empty());
        assert!(!f.wifi_is_back());

        f.ops.0.fail_destroy.store(false, Ordering::SeqCst);
        if restart {
            let svc = Arc::clone(&f.svc);
            within("the shutdown teardown", move || svc.shutdown_teardown());
        } else {
            assert_eq!(f.teardown(OWNER), TeardownCaptiveResponse::Success);
        }
        assert!(f.wifi_is_back(), "restart: {restart}");
    }
}

#[test]
fn a_late_window_exit_does_not_arm_the_backstop_for_the_next_session() {
    let backstop = Arc::new(FakeBackstop::new());
    let f = Fixture::new(
        Arc::new(FakeNameWatcher::new()),
        Box::new(Arc::clone(&backstop)),
        Prompt::default(),
        OWNER,
    );
    f.must_set_up(OWNER);
    let pid = f.launch(OWNER);
    assert_eq!(f.teardown(OWNER), TeardownCaptiveResponse::Success);
    f.must_set_up(OWNER);
    f.window_exits(pid);
    assert_eq!(backstop.schedule_count(), 0);
    assert!(!f.wifi_is_back(), "the new session must stay up");
}

// ── On a private bus ─────────────────────────────────────────────────────

/// A throwaway `dbus-daemon`, killed and reaped on drop.
struct Bus {
    address: String,
    daemon: Child,
}

impl Bus {
    fn start() -> Self {
        let mut daemon = Command::new("dbus-daemon")
            .args(["--session", "--nofork", "--print-address"])
            .stdout(Stdio::piped())
            .spawn()
            .expect("spawn dbus-daemon (is it installed?)");
        let mut address = String::new();
        BufReader::new(daemon.stdout.take().expect("piped stdout"))
            .read_line(&mut address)
            .expect("read the bus address");
        Self {
            address: address.trim().to_string(),
            daemon,
        }
    }

    fn connect(&self) -> Connection {
        Builder::address(self.address.as_str())
            .expect("bus address")
            .build()
            .expect("connect to the private bus")
    }
}

impl Drop for Bus {
    fn drop(&mut self) {
        let _ = self.daemon.kill();
        let _ = self.daemon.wait();
    }
}

fn unique_name(conn: &Connection) -> String {
    conn.unique_name().expect("unique name").to_string()
}

fn on_bus(bus: &Bus, owner: &str) -> Fixture<LinuxNameWatcher> {
    Fixture::new(
        LinuxNameWatcher::new(bus.connect()),
        Box::new(StdThreadBackstop::new()),
        Prompt::default(),
        owner,
    )
}

#[test]
#[ignore = "needs dbus-daemon"]
fn an_app_that_leaves_the_bus_gives_the_wifi_back() {
    let bus = Bus::start();
    let app = bus.connect();
    let owner = unique_name(&app);
    let f = on_bus(&bus, &owner);
    f.must_set_up(&owner);
    app.close().expect("close the app's connection");
    eventually("the disconnect teardown", || !f.auto_teardowns().is_empty());
    assert!(f.wifi_is_back());
    assert_eq!(
        f.auto_teardowns(),
        [(owner.clone(), AuditDecision::Success)]
    );
    assert_eq!(f.teardown(&owner), TeardownCaptiveResponse::NotActive);
}

#[test]
#[ignore = "needs dbus-daemon"]
fn an_app_that_left_during_setup_gets_no_session() {
    let bus = Bus::start();
    let app = bus.connect();
    let owner = unique_name(&app);
    app.close().expect("close the app's connection");
    let probe = bus.connect();
    let dbus = DBusProxy::new(&probe).expect("bus proxy");
    eventually("the app leaving the bus", || {
        !dbus
            .name_has_owner(owner.as_str().try_into().expect("bus name"))
            .expect("NameHasOwner")
    });

    let f = on_bus(&bus, &owner);
    assert_eq!(
        f.setup(&owner),
        SetupCaptiveResponse::Refused {
            reason: RefusalReason::KernelError
        }
    );
    assert!(f.wifi_is_back());
    assert_eq!(f.teardown(&owner), TeardownCaptiveResponse::NotActive);
}

#[test]
#[ignore = "needs dbus-daemon"]
fn an_explicit_teardown_cancels_the_real_watch() {
    let bus = Bus::start();
    let app = bus.connect();
    let owner = unique_name(&app);
    let f = on_bus(&bus, &owner);
    f.must_set_up(&owner);
    assert_eq!(f.teardown(&owner), TeardownCaptiveResponse::Success);
    app.close().expect("close the app's connection");
    thread::sleep(SHORT * 4);
    assert!(f.auto_teardowns().is_empty());
    assert_eq!(f.destroys(), 1);
}
